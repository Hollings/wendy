"""Private JSON-lines connection to a platform SDK. No inbound network port."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
from contextlib import asynccontextmanager

from ..installation import CONNECTORS


def child_env(platform: str) -> dict[str, str]:
    # In particular, never pass a model subscription credential into the SDK.
    spec = CONNECTORS[platform]
    keys = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "WENDY_INSTALLATION_FILE",
            spec.store, *spec.environment)
    return {key: os.environ[key] for key in keys if key in os.environ}


class Connector:
    def __init__(self, process):
        self.process = process
        self.sequence = itertools.count(1)
        self.pending = {}

    async def _write(self, **data):
        self.process.stdin.write((json.dumps(data) + "\n").encode())
        async with asyncio.timeout(10):
            await self.process.stdin.drain()

    async def request(self, op: str, **data):
        key = next(self.sequence)
        result = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(25):
                await self._write(id=key, op=op, **data)
                return await result
        finally:
            self.pending.pop(key, None)

    async def acknowledge(self, event: dict):
        # The event reader must stay free to dispatch responses to other requests.
        await self._write(id="ack", op="ack", channel=event["channel"], message_id=event["message_id"])

    async def events(self):
        try:
            while line := await self.process.stdout.readline():
                item = json.loads(line)
                if item.get("event") == "error":
                    raise RuntimeError(item["error"])
                if "event" in item:
                    yield item
                elif item.get("id") == "ack":
                    if not item.get("ok"):
                        raise RuntimeError("Connector rejected inbox acknowledgement")
                else:
                    # A reply after a send timeout is already recorded as uncertain.
                    result = self.pending.get(item.get("id"))
                    if result is not None and not result.done():
                        if item.get("ok"):
                            result.set_result(item)
                        else:
                            result.set_exception(RuntimeError("Connector operation failed"))
            raise RuntimeError("Connector disconnected")
        finally:
            for result in self.pending.values():
                if not result.done():
                    result.set_exception(RuntimeError("Connector disconnected"))


@asynccontextmanager
async def open_connector(platform: str):
    process = await asyncio.create_subprocess_exec(
        *CONNECTORS[platform].command, env=child_env(platform), limit=1024 * 1024,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        yield Connector(process)
    finally:
        process.stdin.close()
        try:
            async with asyncio.timeout(4):
                await process.wait()
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.communicate()
