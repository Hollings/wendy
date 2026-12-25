"""Native Discord delivery, validation and receipts."""
from __future__ import annotations

import logging
from pathlib import Path

import discord

from ..config import DISCORD_MAX_MESSAGE_LENGTH
from ..paths import WENDY_BASE
from . import Receipt

_LOG = logging.getLogger(__name__)


def _save_bot_message(state_manager, msg: discord.Message | None, channel_id: int) -> None:
    """Persist a bot-sent Discord message to SQLite for history and check_messages visibility."""
    if not msg:
        return
    try:
        state_manager.insert_message(
            message_id=msg.id,
            channel_id=channel_id,
            guild_id=msg.guild.id if msg.guild else None,
            author_id=msg.author.id,
            author_nickname=msg.author.display_name,
            is_bot=True,
            content=msg.content or "",
            timestamp=int(msg.created_at.timestamp()),
        )
    except Exception as e:
        _LOG.warning("Failed to save bot message %s: %s", msg.id, e)


def _validate_attachment_path(path_str: str) -> str | None:
    """Validate that *path_str* lives under an allowed directory and exists.

    Returns an error string on failure, or ``None`` when valid.

    Uses Path.resolve() so that symlinks are fully expanded before the
    allowed-parent check: a symlink pointing outside the allowed tree will
    resolve to its real target and be caught here.
    """
    att_path = Path(path_str).resolve()
    allowed_parents = [WENDY_BASE.resolve(), Path("/tmp").resolve()]
    if not any(att_path.is_relative_to(parent) for parent in allowed_parents):
        return f"Attachment must be in {WENDY_BASE}/ or /tmp/, got: {path_str}"
    if not att_path.exists():
        return f"Attachment file not found: {path_str}"
    if not att_path.is_file():
        return "Attachment must be a regular file"
    return None


def _build_discord_send_kwargs(
    body: dict,
    channel_id: int,
) -> tuple[dict, str | None]:
    """Build ``channel.send()`` keyword arguments from a request body.

    Handles content, attachment validation (single or multiple), and reply
    references.  Shared by both single-message and batch-action
    ``send_message`` paths.

    Returns ``(kwargs_dict, error_string)``.  *error_string* is ``None`` when
    the input is valid.
    """
    text = body.get("content") or body.get("message") or ""
    if not isinstance(text, str):
        return {}, "Message content must be text"
    if len(text) > DISCORD_MAX_MESSAGE_LENGTH:
        return {}, f"Message too long ({len(text)} chars). Discord limit is {DISCORD_MAX_MESSAGE_LENGTH}."

    att_paths: list[str] = []
    singular = body.get("file_path") or body.get("attachment")
    if singular:
        att_paths.append(singular)
    plural = body.get("attachments")
    if plural is not None:
        if not isinstance(plural, list):
            return {}, "attachments must be a list of paths"
        att_paths.extend(plural)
    if len(att_paths) > 10:
        return {}, "Discord accepts at most 10 attachments per message"
    for p in att_paths:
        if not isinstance(p, str) or not p or "\x00" in p:
            return {}, "Attachment paths must be nonempty strings"
        err = _validate_attachment_path(p)
        if err:
            return {}, err

    reply_to = body.get('reply_to')
    if reply_to:
        try:
            reply_to = int(reply_to)
        except (TypeError, ValueError):
            return {}, 'reply_to must be a Discord message ID'

    kwargs: dict = {"content": text or None}
    files = []
    try:
        for path in att_paths:
            files.append(discord.File(path))
    except OSError:
        for file in files:
            file.close()
        return {}, "Could not open attachment for reading"
    if len(files) == 1:
        kwargs["file"] = files[0]
    elif files:
        kwargs["files"] = files

    if reply_to:
        kwargs["reference"] = discord.MessageReference(
            message_id=int(reply_to), channel_id=channel_id,
        )

    return kwargs, None


class DiscordChannel:
    """Translate the delivery interface into discord.py calls."""

    def __init__(self, channel, channel_id: int, state):
        self.state = state
        self.channel = channel
        self.channel_id = channel_id

    def prepare_send(self, body: dict) -> dict:
        kwargs, error = _build_discord_send_kwargs(body, self.channel_id)
        if error:
            raise ValueError(error)
        return kwargs

    def prepare_reaction(self, message_id: int, emoji: str) -> dict:
        return {"message_id": message_id, "emoji": emoji}

    async def send(self, **kwargs) -> Receipt:
        msg = await self.channel.send(**kwargs)
        _save_bot_message(self.state, msg, self.channel_id)
        return Receipt(msg.id, msg.content or "", [
            {"filename": f.filename, "size": f.size, "url": f.url}
            for f in getattr(msg, "attachments", ())
        ])

    async def react(self, still_active, *, message_id, emoji) -> None:
        msg = await self.channel.fetch_message(message_id)
        if not still_active():
            raise RuntimeError("Turn ended")
        await msg.add_reaction(emoji)
