"""Unified SQLite state manager.

ONE schema definition. No duplicates anywhere.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from .message_routing import ignores_conversation
from .models import Notification, SessionInfo
from .paths import DB_PATH as DEFAULT_DB_PATH
from .schema import initialize_schema

_LOG = logging.getLogger(__name__)

_env_db_path = os.getenv("WENDY_DB_PATH")
_DEFAULT_DB_PATH = Path(_env_db_path) if _env_db_path else DEFAULT_DB_PATH


class StateManager:
    """Thread-safe SQLite state manager with a single schema definition."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or _DEFAULT_DB_PATH
        self._local = threading.local()
        self._lock = threading.Lock()
        self._initialized = False

    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._local.conn = sqlite3.connect(
                self.db_path,
                check_same_thread=False,
                timeout=30.0,
            )
            self._local.conn.row_factory = sqlite3.Row
            self._local.conn.create_function("ignores_conversation", 1, ignores_conversation, deterministic=True)
            self._local.conn.execute("PRAGMA journal_mode=WAL")

        if not self._initialized:
            with self._lock:
                if not self._initialized:
                    initialize_schema(self._local.conn)
                    _LOG.info("Schema initialized at %s", self.db_path)
                    self._initialized = True

        return self._local.conn

    # =========================================================================
    # Session Management
    # =========================================================================

    def get_session(self, channel_id: int) -> SessionInfo | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM channel_sessions WHERE channel_id = ?",
            (channel_id,)
        ).fetchone()
        if not row:
            return None
        return SessionInfo(
            channel_id=row["channel_id"],
            session_id=row["session_id"],
            folder=row["folder"],
            created_at=row["created_at"],
            last_used_at=row["last_used_at"],
            message_count=row["message_count"],
            total_input_tokens=row["total_input_tokens"],
            total_output_tokens=row["total_output_tokens"],
            total_cache_read_tokens=row["total_cache_read_tokens"],
            total_cache_create_tokens=row["total_cache_create_tokens"],
        )

    def create_session(self, channel_id: int, session_id: str, folder: str) -> None:
        conn = self._get_conn()
        now = int(time.time())

        existing = conn.execute(
            "SELECT * FROM channel_sessions WHERE channel_id = ?",
            (channel_id,)
        ).fetchone()
        if existing:
            conn.execute(
                """
                INSERT OR IGNORE INTO session_history
                    (channel_id, session_id, folder, started_at, ended_at,
                     message_count, total_input_tokens, total_output_tokens)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (existing["channel_id"], existing["session_id"], existing["folder"],
                 existing["created_at"], now,
                 existing["message_count"], existing["total_input_tokens"],
                 existing["total_output_tokens"])
            )

        conn.execute(
            """
            INSERT OR REPLACE INTO channel_sessions
                (channel_id, session_id, folder, created_at, message_count,
                 total_input_tokens, total_output_tokens,
                 total_cache_read_tokens, total_cache_create_tokens)
            VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0)
            """,
            (channel_id, session_id, folder, now)
        )
        conn.commit()
        _LOG.info("Created session %s for channel %d (folder=%s)", session_id[:8], channel_id, folder)

    def update_session_stats(
        self,
        channel_id: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_create_tokens: int = 0,
    ) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE channel_sessions
            SET message_count = message_count + 1,
                total_input_tokens = total_input_tokens + ?,
                total_output_tokens = total_output_tokens + ?,
                total_cache_read_tokens = total_cache_read_tokens + ?,
                total_cache_create_tokens = total_cache_create_tokens + ?,
                last_used_at = ?
            WHERE channel_id = ?
            """,
            (input_tokens, output_tokens, cache_read_tokens, cache_create_tokens,
             int(time.time()), channel_id)
        )
        conn.commit()

    def get_session_stats(self, channel_id: int) -> dict | None:
        session = self.get_session(channel_id)
        if not session:
            return None
        return {
            "session_id": session.session_id,
            "folder": session.folder,
            "created_at": session.created_at,
            "last_used_at": session.last_used_at,
            "message_count": session.message_count,
            "total_input_tokens": session.total_input_tokens,
            "total_output_tokens": session.total_output_tokens,
            "total_cache_read_tokens": session.total_cache_read_tokens,
            "total_cache_create_tokens": session.total_cache_create_tokens,
        }

    # =========================================================================
    # Last Seen Message ID
    # =========================================================================

    def get_last_seen(self, channel_id: int) -> int | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT last_message_id FROM channel_last_seen WHERE channel_id = ?",
            (channel_id,)
        ).fetchone()
        return row["last_message_id"] if row else None

    def update_last_seen(self, channel_id: int, message_id: int) -> None:
        conn = self._get_conn()
        # A later text/bot message must not move the cursor past an image
        # whose download is still in progress.
        pending = self.attachment_delivery_limit(channel_id)
        if pending is not None:
            message_id = min(message_id, pending - 1)
        conn.execute(
            """
            INSERT OR REPLACE INTO channel_last_seen (channel_id, last_message_id, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            """,
            (channel_id, message_id)
        )
        conn.commit()

    def consume_inbox(self, channel_id: int, real_id: int | None, synthetic_ids: list[int]) -> None:
        """Commit one delivery atomically. A delayed ack cannot undo a newer read."""
        conn = self._get_conn()
        with conn:
            if real_id is not None:
                conn.execute("""
                    INSERT INTO channel_last_seen(channel_id, last_message_id, updated_at)
                    VALUES (?, min(?, COALESCE((SELECT min(message_id)-1
                        FROM pending_message_attachments WHERE channel_id=?), ?)), CURRENT_TIMESTAMP)
                    ON CONFLICT(channel_id) DO UPDATE SET
                        last_message_id=excluded.last_message_id, updated_at=excluded.updated_at
                    WHERE excluded.last_message_id > channel_last_seen.last_message_id
                """, (channel_id, real_id, channel_id, real_id))
            if synthetic_ids:
                conn.executemany("UPDATE message_history SET delivered=1 WHERE channel_id=? AND message_id=?",
                                 ((channel_id, mid) for mid in synthetic_ids))

    def reset_last_seen(self, channel_id: int) -> None:
        """Delete the last-seen watermark so the next check_messages returns recent history."""
        conn = self._get_conn()
        conn.execute("DELETE FROM channel_last_seen WHERE channel_id = ?", (channel_id,))
        conn.commit()

    # =========================================================================
    # Message History
    # =========================================================================

    def insert_message(
        self,
        message_id: int,
        channel_id: int,
        guild_id: int | None,
        author_id: int | None,
        author_nickname: str | None,
        is_bot: bool,
        content: str | None,
        timestamp: int | None,
        attachment_urls: str | None = None,
        reply_to_id: int | None = None,
        is_webhook: bool = False,
        refresh: bool = False,
    ) -> None:
        conn = self._get_conn()
        fields = ('content', 'attachment_urls', 'author_nickname', 'timestamp', 'reply_to_id', 'is_bot', 'is_webhook')
        conflict = (' ON CONFLICT(message_id) DO UPDATE SET ' + ','.join(f'{f}=excluded.{f}' for f in fields)
                    + ' WHERE ' + ' OR '.join(f'{f} IS NOT excluded.{f}' for f in fields)) if refresh else ''
        conn.execute(
            """
            INSERT OR IGNORE INTO message_history
                (message_id, channel_id, guild_id, author_id, author_nickname,
                 is_bot, is_webhook, content, timestamp, attachment_urls, reply_to_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """ + conflict,
            (message_id, channel_id, guild_id, author_id, author_nickname,
             int(is_bot), int(is_webhook), content, timestamp, attachment_urls, reply_to_id)
        )
        conn.commit()

    def has_archived_message(self, message_id: int) -> bool:
        return self._get_conn().execute(
            'SELECT 1 FROM message_history WHERE message_id=?', (message_id,),
        ).fetchone() is not None

    def update_message_content(self, message_id: int, content: str) -> None:
        """Update message content (for edits)."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE message_history SET content = ? WHERE message_id = ?",
            (content, message_id)
        )
        conn.commit()

    def memory_version(self) -> int:
        return self._get_conn().execute('SELECT COALESCE(MAX(seq),0) FROM memory_outbox').fetchone()[0]

    def memory_latest_id(self, channel_id: int) -> int:
        return self._get_conn().execute('''SELECT COALESCE(MAX(message_id),0) FROM message_history
            WHERE channel_id=? AND message_id<9000000000000000000''', (channel_id,)).fetchone()[0]

    def memory_acknowledge(self, seq: int) -> None:
        # Keep the high-water row; fresh exporters always scan canonical history.
        conn = self._get_conn()
        with conn:
            conn.execute('DELETE FROM memory_outbox WHERE seq<?', (seq,))

    def memory_audit_page(self, run_id: str, message_ids: list[int]) -> None:
        conn = self._get_conn()
        with conn:
            conn.executemany('INSERT OR IGNORE INTO memory_audit_seen VALUES (?,?)',
                             [(run_id, message_id) for message_id in message_ids])

    def memory_audit_complete(self, run_id: str, channel_id: int, cutoff: int, cursor: int) -> None:
        conn = self._get_conn()
        with conn:
            conn.execute('''DELETE FROM message_history WHERE channel_id=? AND message_id<=?
                AND message_id<9000000000000000000
                AND message_id NOT IN (SELECT message_id FROM memory_audit_seen WHERE run_id=?)''',
                (channel_id, cutoff, run_id))
            conn.execute('DELETE FROM memory_audit_seen WHERE run_id=?', (run_id,))
            conn.execute('INSERT OR REPLACE INTO memory_export_state VALUES (?,?)', ('audit:' + str(channel_id), 'null'))
            conn.execute('INSERT OR REPLACE INTO memory_export_state VALUES (?,?)', ('backfill:' + str(channel_id), json.dumps(cursor)))

    def update_message_attachments(self, message_id: int, attachment_urls: str | None) -> None:
        conn = self._get_conn()
        with conn:
            conn.execute('UPDATE message_history SET attachment_urls=? WHERE message_id=?', (attachment_urls, message_id))

    def memory_page(self, after: int = 0, limit: int = 200) -> list[dict]:
        return [dict(r) for r in self._get_conn().execute('''SELECT * FROM message_history
            WHERE message_id>? AND message_id<9000000000000000000 ORDER BY message_id LIMIT ?''', (after, limit))]

    def memory_changes(self, after: int, limit: int = 200) -> list[dict]:
        return [dict(r) for r in self._get_conn().execute('''SELECT o.seq,o.message_id AS changed_id,
            o.channel_id AS changed_channel,m.* FROM memory_outbox o
            LEFT JOIN message_history m ON m.message_id=o.message_id WHERE o.seq>? ORDER BY o.seq LIMIT ?''', (after, limit))]

    def memory_threads(self) -> list[dict]:
        return [dict(r) for r in self._get_conn().execute('SELECT * FROM thread_registry')]

    def memory_get(self, key: str, default=None):
        row = self._get_conn().execute('SELECT value FROM memory_export_state WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def memory_set(self, key: str, value) -> None:
        conn = self._get_conn()
        with conn:
            conn.execute('INSERT OR REPLACE INTO memory_export_state VALUES (?,?)', (key, json.dumps(value)))

    def get_recent_messages(
        self,
        channel_id: int,
        limit: int = 50,
        synthetic_id_threshold: int = 9_000_000_000_000_000_000,
    ) -> list[dict]:
        """Get recent real messages for a channel (for fragment keyword matching).

        Excludes synthetic messages (IDs >= *synthetic_id_threshold*) so that
        injected context never influences keyword matching or fragment selection.
        """
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT message_id, author_id, author_nickname as author, content, timestamp
            FROM message_history
            WHERE channel_id = ? AND message_id < ?
            ORDER BY message_id DESC
            LIMIT ?
            """,
            (channel_id, synthetic_id_threshold, limit)
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def delete_messages(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        conn = self._get_conn()
        placeholders = ",".join("?" * len(message_ids))
        conn.execute(
            f"DELETE FROM message_history WHERE message_id IN ({placeholders})",
            message_ids
        )
        conn.execute(f"DELETE FROM pending_message_attachments WHERE message_id IN ({placeholders})", message_ids)
        conn.commit()

    def begin_attachment_download(self, channel_id: int, message_id: int) -> None:
        conn = self._get_conn()
        conn.execute('INSERT OR IGNORE INTO pending_message_attachments VALUES (?, ?)', (message_id, channel_id))
        conn.commit()

    def finish_attachment_download(self, message_id: int) -> None:
        conn = self._get_conn()
        conn.execute('DELETE FROM pending_message_attachments WHERE message_id=?', (message_id,))
        conn.commit()

    def pending_attachment_downloads(self) -> list[dict]:
        return [dict(row) for row in self._get_conn().execute(
            'SELECT channel_id, message_id FROM pending_message_attachments ORDER BY message_id')]

    def attachment_delivery_limit(self, channel_id: int) -> int | None:
        return self._get_conn().execute(
            'SELECT MIN(message_id) FROM pending_message_attachments WHERE channel_id=?', (channel_id,)
        ).fetchone()[0]

    # -------------------------------------------------------------------------
    # Synthetic-message delivery lifecycle (crash-safe consumption)
    #
    # Synthetic messages (IDs >= synthetic threshold) are notifications, wakes,
    # interrupt/context notices, etc.  Rather than deleting them the instant the
    # CLI reads them, we mark them ``delivered`` and only delete them when the
    # turn completes successfully (``commit_delivered_synthetics``).  If the turn
    # fails, ``rollback_delivered_synthetics`` un-marks them so the next turn
    # re-reads them -- at-least-once delivery that survives a mid-turn crash.
    # -------------------------------------------------------------------------

    def mark_synthetics_delivered(self, message_ids: list[int]) -> None:
        """Mark the given synthetic messages as delivered (handed to the CLI)."""
        if not message_ids:
            return
        conn = self._get_conn()
        placeholders = ",".join("?" * len(message_ids))
        conn.execute(
            f"UPDATE message_history SET delivered = 1 WHERE message_id IN ({placeholders})",
            message_ids,
        )
        conn.commit()

    def commit_delivered_synthetics(
        self,
        channel_id: int,
        synthetic_id_threshold: int = 9_000_000_000_000_000_000,
    ) -> None:
        """Delete this channel's delivered synthetics after a successful turn."""
        conn = self._get_conn()
        conn.execute('''UPDATE notifications SET seen_by_wendy=1 WHERE source IN ('task_runner','wake_scheduler')
            AND id IN (SELECT message_id - ? FROM message_history
                       WHERE channel_id=? AND delivered=1 AND message_id>=?)''',
                     (synthetic_id_threshold, channel_id, synthetic_id_threshold))
        conn.execute(
            """
            DELETE FROM message_history
            WHERE channel_id = ? AND delivered = 1 AND message_id >= ?
            """,
            (channel_id, synthetic_id_threshold),
        )
        conn.commit()

    def rollback_delivered_synthetics(
        self,
        channel_id: int,
        synthetic_id_threshold: int = 9_000_000_000_000_000_000,
    ) -> None:
        """Un-mark this channel's delivered synthetics after a failed turn so the
        next turn re-reads them."""
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE message_history SET delivered = 0
            WHERE channel_id = ? AND delivered = 1 AND message_id >= ?
            """,
            (channel_id, synthetic_id_threshold),
        )
        conn.commit()

    def rollback_all_delivered_synthetics(
        self,
        synthetic_id_threshold: int = 9_000_000_000_000_000_000,
    ) -> int:
        """Un-mark every delivered synthetic across all channels. Startup only.

        A process crash mid-turn leaves synthetics delivered=1 with no turn
        left to commit (delete) or roll them back -- they would be silently
        dropped forever. At boot no turn is in flight, so anything still
        marked delivered is orphaned; restore it for re-delivery.
        Returns the number of rows restored.
        """
        conn = self._get_conn()
        cur = conn.execute(
            "UPDATE message_history SET delivered = 0 WHERE delivered = 1 AND message_id >= ?",
            (synthetic_id_threshold,),
        )
        conn.commit()
        return cur.rowcount

    def count_unread_real_messages(
        self,
        channel_id: int,
        bot_user_id: int,
        synthetic_id_threshold: int = 9_000_000_000_000_000_000,
    ) -> int:
        """Count real, non-bot messages newer than the seen cursor.

        Powers the state-driven Stop hook: reads queue STATE, not the transcript.
        Bot commands (``!``/``-`` prefixes) and synthetic messages are excluded.
        """
        conn = self._get_conn()
        last_seen = self.get_last_seen(channel_id)
        base = """
            SELECT COUNT(*) FROM message_history
            WHERE channel_id = ?
              AND message_id < ?
              AND author_id != ?
              AND NOT ignores_conversation(content)
              AND message_id < COALESCE((SELECT MIN(message_id) FROM pending_message_attachments WHERE channel_id=?), 9000000000000000000)
        """
        if last_seen is not None:
            row = conn.execute(
                base + " AND message_id > ?",
                (channel_id, synthetic_id_threshold, bot_user_id, channel_id, last_seen),
            ).fetchone()
        else:
            row = conn.execute(
                base,
                (channel_id, synthetic_id_threshold, bot_user_id, channel_id),
            ).fetchone()
        return int(row[0]) if row else 0

    # -------------------------------------------------------------------------
    # Message fetching (used by the internal API)
    # -------------------------------------------------------------------------

    _MESSAGE_QUERY_COLUMNS = """
        m.message_id, m.author_id, m.is_bot, m.author_nickname, m.content, m.timestamp,
        m.reply_to_id,
        m.attachment_urls,
        r.author_nickname as reply_author,
        r.content as reply_content
    """

    _MESSAGE_QUERY_BASE = f"""
        SELECT {_MESSAGE_QUERY_COLUMNS}
        FROM message_history m
        LEFT JOIN message_history r ON m.reply_to_id = r.message_id AND r.channel_id = m.channel_id
        WHERE m.channel_id = ?
        AND NOT ignores_conversation(m.content)
        AND (m.message_id >= 9000000000000000000 OR m.message_id < COALESCE(
            (SELECT MIN(p.message_id) FROM pending_message_attachments p WHERE p.channel_id=m.channel_id),
            9000000000000000000))
    """

    @staticmethod
    def _row_to_message_dict(
        row: sqlite3.Row,
        *,
        attachment_paths: list[str] | None = None,
    ) -> dict:
        """Convert a SQLite row from the message query into a JSON-safe dict.

        When *attachment_paths* is provided (non-empty), the paths are included
        under the ``attachments`` key.
        """
        msg: dict = {
            "message_id": row["message_id"],
            # String, not int: Discord snowflakes exceed JS's safe-integer range,
            # and bin/msgs compares author_id against an env var string.
            "author_id": str(row["author_id"]),
            "author": row["author_nickname"],
            "is_bot": bool(row["is_bot"]),
            "content": row["content"],
            "timestamp": row["timestamp"],
        }
        if attachment_paths:
            msg["attachments"] = attachment_paths
        elif row['attachment_urls']:
            # Failed downloads remain visibly attached, rather than silently
            # presenting the message as text-only.
            try:
                urls = json.loads(row['attachment_urls'])
            except (TypeError, ValueError):
                urls = []
            if urls:
                msg['attachment_urls'] = urls
                msg['attachment_note'] = 'Attachments were supplied but local downloads are unavailable. Do not assume no file was attached.'
        if row["reply_to_id"] and row["reply_author"]:
            msg["reply_to"] = {
                "message_id": row["reply_to_id"],
                "author": row["reply_author"],
                "content": row["reply_content"] or "",
            }
        return msg

    def search_history(self, channel_id: int, *, limit: int, context: int = 0,
                       author: str = "", search: str = "", since: int = 0,
                       message_id: int | None = None, files: bool = False):
        """Read real messages only. Context can cross filters, never conversation boundaries."""
        conn = self._get_conn()
        conn.create_function("casefold", 1, lambda value: (value or "").casefold(), deterministic=True)
        base = self._MESSAGE_QUERY_BASE + " AND m.message_id < 9000000000000000000"
        query = base
        params = [channel_id]
        if message_id is not None:
            query += " AND m.message_id=?"
            params.append(message_id)
        if author:
            query += " AND (casefold(m.author_nickname)=? OR CAST(m.author_id AS TEXT)=?)"
            params.extend((author.casefold(), author))
        if since:
            query += " AND m.timestamp>=?"
            params.append(since)
        if search:
            query += " AND instr(casefold(m.content),?)>0"
            params.append(search.casefold())
        if files:
            query += " AND m.attachment_urls IS NOT NULL AND m.attachment_urls NOT IN ('', '[]', 'null')"
        matches = conn.execute(query + " ORDER BY m.message_id DESC LIMIT ?", (*params, limit + 1)).fetchall()
        rows = {r["message_id"]: r for r in matches[:limit]}
        hits = set(rows)
        if context:
            for mid in hits:
                for clause in (" < ? ORDER BY m.message_id DESC", " > ? ORDER BY m.message_id ASC"):
                    neighbors = base + " AND m.message_id" + clause + " LIMIT ?"
                    for r in conn.execute(neighbors, (channel_id, mid, context)):
                        rows[r["message_id"]] = r
        return [rows[mid] for mid in sorted(rows)], hits, len(matches) > limit

    def fetch_messages(
        self,
        channel_id: int,
        *,
        since_id: int | None = None,
        limit: int = 10,
        synthetic_threshold: int = 9_000_000_000_000_000_000,
    ) -> list[sqlite3.Row]:
        """Fetch message rows from SQLite, optionally filtered by *since_id*.

        Real messages and synthetic messages (context injections, notifications)
        are fetched separately so that synthetics never crowd out real messages.
        Returns combined results in ``message_id DESC`` order (caller should
        reverse for chronological display).
        """
        conn = self._get_conn()

        # Fetch real messages (below synthetic threshold) with the limit.
        # Unread reads take the OLDEST messages first: the caller advances the
        # watermark to the max returned ID, so newest-first would silently skip
        # everything older in a burst larger than *limit*.
        if since_id is not None:
            real_query = (
                "SELECT * FROM ("
                + self._MESSAGE_QUERY_BASE
                + " AND m.message_id > ? AND m.message_id < ?"
                + " ORDER BY m.message_id ASC LIMIT ?"
                + ") ORDER BY message_id DESC"
            )
            real_params = (channel_id, since_id, synthetic_threshold, limit)
        else:
            real_query = self._MESSAGE_QUERY_BASE + " AND m.message_id < ? ORDER BY m.message_id DESC LIMIT ?"
            real_params = (channel_id, synthetic_threshold, limit)
        real_rows = conn.execute(real_query, real_params).fetchall()

        # Fetch pending synthetic messages. Exclude ones already delivered this
        # turn (delivered=1) so a second read within a turn doesn't repeat them;
        # they are deleted on turn commit or un-marked on turn rollback.
        synth_query = (
            self._MESSAGE_QUERY_BASE
            + " AND m.message_id >= ? AND m.delivered = 0 ORDER BY m.message_id ASC"
        )
        synth_params = (channel_id, synthetic_threshold)
        synth_rows = conn.execute(synth_query, synth_params).fetchall()

        # Combine: all results in message_id DESC order.
        combined = list(synth_rows)[::-1] + list(real_rows)
        return combined

    def check_for_new_messages(
        self,
        channel_id: int,
        bot_user_id: int,
        synthetic_id_threshold: int,
        max_limit: int,
    ) -> list[dict]:
        """Return new *real* messages since the last ``check_messages`` call.

        This powers the interrupt system: if the caller detects unseen messages
        it forces Claude to re-read before sending.

        Only non-bot messages are returned.  The ``last_seen`` watermark is
        **not** advanced here -- only ``handle_check_messages`` should advance
        it.  This prevents a race where the interrupt consumes the watermark
        before ``check_messages`` can return the same messages.
        """
        last_seen = self.get_last_seen(channel_id)
        if last_seen is None:
            return []

        # Exclude delivered synthetics: their IDs (>= 9e18) are always above
        # the real-message watermark, so without this every turn that started
        # from a synthetic wake (task completion, self-wake, context intro)
        # had its first send blocked by the message it had already read.
        query = (
            self._MESSAGE_QUERY_BASE
            + " AND m.message_id > ?"
            + " AND m.author_id != ?"
            + " AND m.delivered = 0"
            + " ORDER BY m.message_id DESC LIMIT ?"
        )
        rows = self._get_conn().execute(
            query, (channel_id, last_seen, bot_user_id, max_limit)
        ).fetchall()
        if not rows:
            return []

        return [self._row_to_message_dict(r) for r in reversed(rows)]

    def has_pending_messages(
        self,
        channel_id: int,
        bot_user_id: int,
        ignored: tuple[int, ...] = (),
    ) -> bool:
        """Return True if the channel has messages newer than last_seen.

        Counts both real and synthetic messages (webhooks, notifications)
        from non-bot authors.  Fails open (returns True) on any error so
        messages are never silently dropped.
        """
        try:
            conn = self._get_conn()
            last_seen = self.get_last_seen(channel_id)

            return bool(conn.execute("""
                SELECT EXISTS(SELECT 1 FROM message_history
                    WHERE channel_id=? AND message_id>? AND author_id!=? AND delivered=0
                    AND author_id NOT IN (SELECT value FROM json_each(?))
                    AND NOT ignores_conversation(content)
                    AND (message_id >= 9000000000000000000 OR message_id < COALESCE(
                        (SELECT MIN(message_id) FROM pending_message_attachments WHERE channel_id=?),
                        9000000000000000000)))
            """, (channel_id, last_seen or 0, bot_user_id, json.dumps(ignored), channel_id)).fetchone()[0])
        except Exception as e:
            _LOG.error("Error checking pending messages: %s", e)
            return True

    # =========================================================================
    # Notifications
    # =========================================================================

    def set_wake(self, channel_id, name, message, due_at, interval_seconds):
        conn = self._get_conn()
        with conn:
            conn.execute("INSERT OR REPLACE INTO scheduled_wakes VALUES (?,?,?,?,?)",
                         (channel_id, name, message, due_at, interval_seconds))

    def list_wakes(self, channel_id):
        return [dict(row) for row in self._get_conn().execute(
            "SELECT name,message,due_at,interval_seconds FROM scheduled_wakes WHERE channel_id=? ORDER BY due_at,name",
            (channel_id,))]

    def cancel_wake(self, channel_id, name):
        conn = self._get_conn()
        with conn:
            return conn.execute("DELETE FROM scheduled_wakes WHERE channel_id=? AND name=?",
                                (channel_id, name)).rowcount > 0

    def queue_due_wakes(self, now: int) -> set[int]:
        """Commit the occurrence and its next deadline together, coalescing overdue ticks."""
        conn = self._get_conn()
        ready = set()
        if not conn.execute("SELECT 1 FROM scheduled_wakes WHERE due_at<=? LIMIT 1", (now,)).fetchone():
            return ready
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute("SELECT * FROM scheduled_wakes WHERE due_at<=?", (now,)).fetchall():
                key = (row["channel_id"], row["name"])
                existing = conn.execute("""SELECT id FROM notifications WHERE seen_by_wendy=0
                    AND source='wake_scheduler' AND channel_id=? AND title=?
                    AND json_extract(payload,'$.message')=? LIMIT 1""", (*key, row["message"])).fetchone()
                if existing:
                    ready.add(existing["id"])
                else:
                    ready.add(conn.execute("""INSERT INTO notifications
                        (type,source,channel_id,title,payload,seen_by_proxy)
                        VALUES ('scheduled_wake','wake_scheduler',?,?,?,1)""",
                        (*key, json.dumps({"message": row["message"]}))).lastrowid)
                interval = row["interval_seconds"]
                if interval:
                    due = row["due_at"]
                    next_due = due + ((now - due) // interval + 1) * interval
                    conn.execute("UPDATE scheduled_wakes SET due_at=? WHERE channel_id=? AND name=?",
                                 (next_due, *key))
                else:
                    conn.execute("DELETE FROM scheduled_wakes WHERE channel_id=? AND name=?", key)
        return ready

    def mark_wake_failure_reported(self, notice_id):
        conn = self._get_conn()
        with conn:
            conn.execute("""UPDATE notifications SET payload=json_set(payload,'$.reported',1)
                WHERE id=? AND source='wake_scheduler'""", (notice_id,))

    def add_notification(
        self,
        type: str,
        source: str,
        title: str,
        channel_id: int | None = None,
        payload: dict | None = None,
    ) -> int:
        conn = self._get_conn()
        payload_str = json.dumps(payload) if payload else None
        cursor = conn.execute(
            """
            INSERT INTO notifications (type, source, channel_id, title, payload)
            VALUES (?, ?, ?, ?, ?)
            """,
            (type, source, channel_id, title, payload_str)
        )
        conn.commit()
        _LOG.info("Added notification: type=%s source=%s title=%s", type, source, title)
        return cursor.lastrowid

    def get_unseen_notifications_for_wendy(self) -> list[Notification]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM notifications WHERE seen_by_wendy = 0 ORDER BY id ASC"
        ).fetchall()
        return [self._row_to_notification(row) for row in rows]

    def get_unseen_notifications_for_proxy(self) -> list[Notification]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM notifications WHERE seen_by_proxy = 0 ORDER BY id ASC"
        ).fetchall()
        return [self._row_to_notification(row) for row in rows]

    def _row_to_notification(self, row: sqlite3.Row) -> Notification:
        return Notification(
            id=row["id"],
            type=row["type"],
            source=row["source"],
            channel_id=row["channel_id"],
            title=row["title"],
            payload=json.loads(row["payload"]) if row["payload"] else None,
            seen_by_wendy=bool(row["seen_by_wendy"]),
            seen_by_proxy=bool(row["seen_by_proxy"]),
            created_at=row["created_at"],
        )

    def mark_notifications_seen_by_wendy(self, notification_ids: list[int]) -> None:
        if not notification_ids:
            return
        conn = self._get_conn()
        placeholders = ",".join("?" * len(notification_ids))
        conn.execute(
            f"UPDATE notifications SET seen_by_wendy = 1 WHERE id IN ({placeholders})",
            notification_ids
        )
        conn.commit()

    def mark_notifications_seen_by_proxy(self, notification_ids: list[int]) -> None:
        if not notification_ids:
            return
        conn = self._get_conn()
        placeholders = ",".join("?" * len(notification_ids))
        conn.execute(
            f"UPDATE notifications SET seen_by_proxy = 1 WHERE id IN ({placeholders})",
            notification_ids
        )
        conn.commit()

    def cleanup_old_notifications(self, keep_count: int = 100) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            DELETE FROM notifications
            WHERE NOT (source IN ('task_runner','wake_scheduler') AND seen_by_wendy = 0) AND id NOT IN (
                SELECT id FROM notifications
                ORDER BY created_at DESC
                LIMIT ?
            )
            """,
            (keep_count,)
        )
        conn.commit()

    def materialize_task_notification(self, notification_id: int, channel_id: int, content: str, author: str = "Task System") -> bool:
        """Idempotent delivery; acknowledgment waits for a successful Wendy turn.

        Returns whether the message still needs to be consumed. Rollback of a
        failed turn makes it eligible for waking again, including after restart.
        """
        message_id = 9_000_000_000_000_000_000 + notification_id
        self.insert_message(message_id, channel_id, None, 0, author, False, content, int(time.time()))
        row = self._get_conn().execute('SELECT delivered FROM message_history WHERE message_id=?', (message_id,)).fetchone()
        return row is not None and not row['delivered']

    # =========================================================================
    # Thread Registry
    # =========================================================================

    def register_thread(self, thread_id: int, parent_channel_id: int, folder_name: str, thread_name: str | None = None) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO thread_registry (thread_id, parent_channel_id, folder_name, thread_name)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET thread_name = excluded.thread_name
            """,
            (thread_id, parent_channel_id, folder_name, thread_name)
        )
        conn.commit()

    def get_thread_folder(self, thread_id: int) -> str | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT folder_name FROM thread_registry WHERE thread_id = ?",
            (thread_id,)
        ).fetchone()
        return row["folder_name"] if row else None

    def get_thread_parent(self, thread_id: int) -> int | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT parent_channel_id FROM thread_registry WHERE thread_id = ?",
            (thread_id,)
        ).fetchone()
        return row["parent_channel_id"] if row else None

    # =========================================================================
    # Usage State
    # =========================================================================

    def get_usage_threshold(self, key: str) -> int:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT value FROM usage_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else 0

    def set_usage_threshold(self, key: str, value: int) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            INSERT OR REPLACE INTO usage_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            """,
            (key, value)
        )
        conn.commit()

    # =========================================================================
    # Session History
    # =========================================================================

    def get_session_history(self, channel_id: int, limit: int = 10) -> list[dict]:
        """Return recent archived sessions for a channel, newest first."""
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT * FROM session_history
            WHERE channel_id = ?
            ORDER BY started_at DESC
            LIMIT ?
            """,
            (channel_id, limit)
        ).fetchall()
        return [dict(row) for row in rows]

    def get_session_by_id(self, session_id_prefix: str) -> dict | None:
        """Look up a session by ID or prefix. Checks history then active sessions."""
        conn = self._get_conn()

        row = conn.execute(
            "SELECT * FROM session_history WHERE session_id = ?",
            (session_id_prefix,)
        ).fetchone()
        if row:
            return dict(row)

        row = conn.execute(
            "SELECT * FROM session_history WHERE session_id LIKE ?",
            (session_id_prefix + "%",)
        ).fetchone()
        if row:
            return dict(row)

        row = conn.execute(
            """
            SELECT channel_id, session_id, folder, created_at AS started_at
            FROM channel_sessions
            WHERE session_id LIKE ?
            """,
            (session_id_prefix + "%",)
        ).fetchone()
        if row:
            return dict(row)

        return None


# Global singleton
state = StateManager()
