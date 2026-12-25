"""Adapter for platforms that deliver ordered events through a subprocess."""
from __future__ import annotations

import asyncio
import logging
import os
import signal

from ..installation import CONNECTORS, Installation
from ..profiles import chat_profile
from ..runtime import Runtime
from ..state import state
from .archive import Archive
from .connector import Connector, open_connector
from .images import download_images

_LOG = logging.getLogger(__name__)


class RemoteChannel:
    def __init__(self, host: Host, native: str, cid: int):
        self.host = host
        self.native = native
        self.cid = cid

    def prepare_send(self, body: dict) -> dict:
        if any(body.get(key) for key in ("file_path", "attachment", "attachments")):
            raise ValueError("This connector does not support file uploads")
        text = body.get("content") or body.get("message")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Expected a text message")
        limit = CONNECTORS[self.host.instance.platform].max_bytes
        if len(text.encode()) > limit:
            raise ValueError(f"Message exceeds {limit} UTF-8 bytes")
        reply = body.get("reply_to")
        return {"content": text, "reply_to": self.host.archive.target(self.cid, reply) if reply is not None else None}

    def prepare_reaction(self, message_id: int, emoji: str) -> dict:
        return {"message_id": self.host.archive.target(self.cid, message_id), "emoji": emoji}

    async def send(self, *, content, reply_to):
        result = await self.host.connector.request("send", channel=self.native, text=content, reply_to=reply_to)
        return self.host.archive.sent(self.cid, result["message_id"], self.host.instance.bot_name, content, reply_to)

    async def react(self, still_active, **kwargs):
        if not still_active():
            raise RuntimeError("Turn ended")
        await self.host.connector.request("react", channel=self.native, **kwargs)


class Host:
    """Keep network I/O independent from long model turns and serialize per channel."""

    def __init__(self, instance: Installation, archive: Archive, connector: Connector, *, run_model=None):
        self.instance = instance
        self.archive = archive
        self.connector = connector
        outbound = {cid: RemoteChannel(self, channel, cid) for channel, cid in archive.channels.items()}
        self.runtime = Runtime(archive.state, archive.configs, outbound.get, chat_profile(instance),
                               run_model=run_model)
        self.runtime.bot_id = archive.bot_id
        self.runtime.suspend()

    async def handle(self, event: dict):
        kind = event["event"]
        if kind == "message":
            if event.get("channel") not in self.archive.channels:
                raise ValueError("Unexpected channel from connector")
            endpoint = CONNECTORS[self.instance.platform].image_endpoint
            images = await download_images(event, endpoint) if endpoint else {}
            cid = self.archive.ingest(event, images)
            await self.connector.acknowledge(event)
            if cid is not None:
                if event.get("caught_up"):
                    self.runtime.trigger(cid)
                else:
                    self.runtime.receive(cid, event["text"] or "", event["author"])
        elif kind == "catching_up":
            self.runtime.suspend()
        elif kind == "caught_up":
            self.runtime.resume()
        else:
            raise RuntimeError("Unexpected connector event")


async def serve(instance: Installation, connector: Connector):
    events = connector.events()
    async with asyncio.timeout(90):
        first = await anext(events)
    if first.get("event") != "ready":
        raise RuntimeError("Expected a connector identity before any messages")
    archive = Archive(state, instance, first["self_id"])
    host = Host(instance, archive, connector)
    host.runtime.identify(archive.bot_id)
    await host.runtime.start()
    _LOG.info("Connected %s with %d channels", instance.name, len(archive.configs))
    # Keep dispatching SDK send receipts while an image downloads. Process
    # incoming messages in order so a later ACK cannot skip a pending image.
    queue = asyncio.Queue(maxsize=512)

    async def pump():
        async for event in events:
            await queue.put(event)
        await queue.put(None)

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(pump())
            while (event := await queue.get()) is not None:
                await host.handle(event)
    finally:
        await events.aclose()
        await host.runtime.close()


async def run(instance: Installation):
    # Compose restarts the whole installation after a fatal connector failure.
    # Ordinary connection loss and replay belong to the connector.
    task = asyncio.current_task()
    if os.name == "posix":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        async with open_connector(instance.platform) as connector:
            await serve(instance, connector)
    except asyncio.CancelledError:
        _LOG.info("Installation stopped")
