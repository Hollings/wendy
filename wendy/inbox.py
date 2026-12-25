"""Conversation reads and acknowledgments shared by Discord tools and providers.

History and previews never consume messages. An ordinary read consumes one page.
Automatic delivery previews the page and acknowledges it after the hook publishes it.
"""
from __future__ import annotations

import logging
import re
import time

from . import config, paths
from .config import MAX_MESSAGE_LIMIT, SYNTHETIC_ID_THRESHOLD
from .state import StateManager

_LOG = logging.getLogger(__name__)


def present_message(state: StateManager, row, channel_name: str | None) -> dict:
    """Prefer local files, retaining URLs for missing downloads and old image-only rows."""
    attachments = None
    if row["attachment_urls"] or not row["content"]:
        attachments = paths.find_attachments_for_message(row["message_id"], channel_name)
    return state._row_to_message_dict(row, attachment_paths=attachments)


def acknowledge(state, channel_id: int, messages: list[dict]) -> None:
    """Consume exactly the delivered page, retaining rollback until turn success."""
    ids = [m["message_id"] for m in messages]
    newest = max((mid for mid in ids if mid < SYNTHETIC_ID_THRESHOLD), default=None)
    state.consume_inbox(channel_id, newest, [mid for mid in ids if mid >= SYNTHETIC_ID_THRESHOLD])


def read_page(state: StateManager, channel_id: int, channel_name: str | None, *,
              limit: int, count: int | None = None, all_messages: bool = False, peek: bool = False) -> dict:
    history = count is not None or all_messages
    since_id = None if history else state.get_last_seen(channel_id)
    rows = state.fetch_messages(channel_id, since_id=since_id, limit=count or limit)
    messages = [present_message(state, row, channel_name) for row in reversed(rows)]
    more_pending = 0
    if not history and not peek:
        acknowledge(state, channel_id, messages)
        if sum(m["message_id"] < SYNTHETIC_ID_THRESHOLD for m in messages) >= limit:
            try:
                more_pending = state.count_unread_real_messages(channel_id, config.WENDY_BOT_ID)
            except Exception:
                # The cursor already moved. Return this page even if counting failed.
                _LOG.warning("Unread count unavailable for %s", channel_id, exc_info=True)
                more_pending = 1
    return {"messages": messages, "more_pending": more_pending, "task_updates": []}


def history_page(state, channel_id: int, channel_name: str | None, params: dict, count: int | None) -> dict:
    context = int(params.get("context", 0))
    if not 0 <= context <= 5:
        raise ValueError("context must be 0 to 5 messages per side")
    limit = min(count or 20, MAX_MESSAGE_LIMIT // (1 + 2 * context))
    since = 0
    if "since" in params:
        duration = re.fullmatch(r"([1-9][0-9]{0,6})([smhdw])", params["since"].lower())
        if not duration:
            raise ValueError("Use a duration such as 30m, 2h, 7d or 4w")
        seconds = int(duration[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[duration[2]]
        since = int(time.time()) - seconds
    mid = int(params["id"]) if "id" in params else None
    if mid is not None and not 0 < mid < SYNTHETIC_ID_THRESHOLD:
        raise ValueError("Expected a message ID")
    rows, hits, more = state.search_history(
        channel_id, limit=limit, context=context, author=params.get("author", "").strip(),
        search=params.get("search", ""), since=since, message_id=mid, files=params.get("files") == "true")
    messages = []
    for row in rows:
        message = present_message(state, row, channel_name)
        if context:
            message["match"] = row["message_id"] in hits
        messages.append(message)
    return {"messages": messages, "more_matches": more, "more_pending": 0, "task_updates": []}


