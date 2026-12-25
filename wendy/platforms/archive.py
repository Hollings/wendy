"""Map a single installation's opaque IDs into the existing numeric inbox.

Only actual messages get a local message ID. In particular, an unknown parent
must not reserve an ID below a watermark that might advance before it arrives.
"""
from __future__ import annotations

import json
import time

from ..message_routing import ignores_conversation
from ..state import StateManager
from . import Receipt
from .images import save_images

_SCHEMA = """
CREATE TABLE IF NOT EXISTS platform_ids (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    scope INTEGER NOT NULL,
    native TEXT NOT NULL,
    UNIQUE(kind, scope, native)
);
CREATE TABLE IF NOT EXISTS platform_folders (
    channel_id INTEGER PRIMARY KEY,
    folder TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS platform_account (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    native TEXT NOT NULL
);
"""


class Archive:
    def __init__(self, state: StateManager, instance, self_id: str):
        if not isinstance(self_id, str) or not self_id:
            raise ValueError("Connector supplied no account identity")
        self.state = state
        self.self_id = self_id
        self.channels = {}
        self.configs = {}
        conn = state._get_conn()
        conn.executescript(_SCHEMA)
        with conn:
            conn.execute("INSERT OR IGNORE INTO platform_account VALUES (1,?)", (self_id,))
            if conn.execute("SELECT native FROM platform_account").fetchone()[0] != self_id:
                raise ValueError("This database belongs to another bot account")
            self.bot_id = self._id("user", self_id)
            for channel in instance.channels:
                cid = self._id("channel", channel.id)
                conn.execute("INSERT OR IGNORE INTO platform_folders VALUES (?,?)", (cid, channel.name))
                saved = conn.execute("SELECT folder FROM platform_folders WHERE channel_id=?", (cid,)).fetchone()
                if not saved or saved[0] != channel.name:
                    raise ValueError("Cannot reassign an existing channel workspace")
                conn.execute("INSERT OR IGNORE INTO channel_last_seen(channel_id,last_message_id) VALUES (?,0)", (cid,))
                self.channels[channel.id] = cid
                self.configs[cid] = {"name": channel.name, "id": str(cid), "_isolated": True}

    def _lookup(self, kind, native, scope=0):
        row = self.state._get_conn().execute(
            "SELECT id FROM platform_ids WHERE kind=? AND scope=? AND native=?", (kind, scope, native)
        ).fetchone()
        return row[0] if row else None

    def _id(self, kind, native, scope=0) -> int:
        if not isinstance(native, str) or not native:
            raise ValueError("Connector supplied an invalid identifier")
        existing = self._lookup(kind, native, scope)
        if existing is not None:
            return existing
        return self.state._get_conn().execute(
            "INSERT INTO platform_ids(kind, scope, native) VALUES (?,?,?)", (kind, scope, native)
        ).lastrowid

    def target(self, cid: int, message_id) -> str:
        """Only archived messages from the authorized channel can be addressed."""
        if not str(message_id).isascii() or not str(message_id).isdigit() or len(str(message_id)) > 18:
            raise ValueError("Use a local message ID from msgs")
        row = self.state._get_conn().execute(
            """SELECT native FROM platform_ids JOIN message_history ON id=message_id AND channel_id=scope
               WHERE kind='message' AND scope=? AND id=?""", (cid, int(message_id))
        ).fetchone()
        if row is None:
            raise ValueError("Unknown message in this conversation")
        return row[0]

    def ingest(self, event: dict, images=None) -> int | None:
        """Commit before ACK. Replays, opt-outs and own messages never start a turn."""
        cid = self.channels.get(event.get("channel"))
        if cid is None:
            raise ValueError("Unexpected channel from connector")
        if event["author_id"] == self.self_id:
            return None
        text = event["text"] or ""
        for index, file in enumerate(event.get("attachments", ())):
            label = " ".join(file["name"].splitlines())
            availability = "" if images and index in images else ", metadata only"
            text += f"\n[Attachment: {label}, {file.get('content_type') or 'unknown type'}, {file.get('size', 0)} bytes{availability}]"
        with self.state._get_conn():
            mid = self._id("message", event["message_id"], cid)
            if self.state.has_archived_message(mid):
                return None
            local = save_images(self.configs[cid]["name"], mid, images) if images else []
            author = self._id("user", event["author_id"])
            self.state.insert_message(
                mid, cid, None, author, event["author"], False, text.strip() if not event["text"] else text,
                event["timestamp"], attachment_urls=json.dumps(local) if local else None,
                reply_to_id=self._lookup("message", event.get("reply_to"), cid),
            )
        return None if ignores_conversation(text) else cid

    def sent(self, cid: int, native: str, name: str, text: str, reply_to: str | None) -> Receipt:
        with self.state._get_conn():
            mid = self._id("message", native, cid)
            self.state.insert_message(
                mid, cid, None, self.bot_id, name, True, text, int(time.time()),
                reply_to_id=self._lookup("message", reply_to, cid),
            )
        return Receipt(mid, text)
