"""Brain feed - real-time stream of Wendy's Claude Code session.

This module provides real-time streaming of Wendy's Claude Code session events
to connected dashboard clients via WebSocket. It watches the stream.jsonl file
for new events and broadcasts them to all authenticated clients.

Architecture:
    Claude CLI writes to stream.jsonl -> tail_stream() watches file
    -> broadcast() sends to WebSocket clients -> Dashboard displays

Features:
    - Efficient tail-reading of stream.jsonl from the end
    - Handles file truncation (when wendy-bot trims old events)
    - Tracks session stats (context usage, costs, active tasks)
    - Lists and reads subagent logs
    - Connection limit (MAX_CLIENTS) to prevent overload

Events:
    Events are JSON lines with structure: {"ts": "...", "event": {...}}
    Event types: assistant, user, result, tool_use, tool_result
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from fastapi import WebSocket
from watchfiles import Change, awatch

_LOG = logging.getLogger(__name__)

# =============================================================================
# Configuration Constants
# =============================================================================

STREAM_FILE: Path = Path("/data/wendy/stream.jsonl")
"""Path to the Claude Code stream.jsonl file."""

DB_PATH: Path = Path(os.getenv("WENDY_DB_PATH", "/data/wendy/shared/wendy.db"))
"""Path to the SQLite database with cached messages and session state."""

CLAUDE_DIR: Path = Path("/data/claude")
"""Base directory for Claude Code data (projects, sessions)."""

ORCHESTRATOR_LOGS_DIR: Path = Path("/data/wendy/orchestrator_logs")
"""Directory containing agent_{task_id}_{ts}.log files from beads agents."""

BEADS_SNAPSHOT: Path = Path("/data/wendy/shared/beads_snapshot.json")
"""Beads snapshot written by wendy's TaskRunner every poll cycle."""

MAX_HISTORY: int = 300
"""Number of recent events to send to newly connected clients.

Roughly 40% of the stream is system/thinking_tokens counters (the UI collapses
them into one live row per thought), and the dashboard folds whole turns into
one-line summaries -- so a deep replay renders compactly. A 50-event replay
originally showed very little
actual activity.
"""

MAX_CLIENTS: int = 100
"""Maximum concurrent WebSocket connections allowed."""

DEFAULT_CONTEXT_WINDOW: int = 200000
"""Fallback context window size in tokens (for percentage calculation)."""

CONTEXT_WINDOWS: dict[str, int] = {
    "claude-sonnet-5": 1_000_000,
}
"""Per-model context window sizes, matched by model-ID prefix."""


def context_window_for(model: str | None) -> int:
    """Return the context window for a model ID, defaulting to 200k."""
    if model:
        for prefix, window in CONTEXT_WINDOWS.items():
            if model.startswith(prefix):
                return window
    return DEFAULT_CONTEXT_WINDOW

# =============================================================================
# Module State
# =============================================================================

connected_clients: set[WebSocket] = set()
"""Set of currently connected WebSocket clients."""

_watcher_task: asyncio.Task | None = None
"""Background task running tail_stream()."""

_beads_watcher_task: asyncio.Task | None = None
"""Background task running tail_beads()."""

_latest_stats: dict = {
    "context_tokens": 0,
    "context_pct": 0,
    "session_cost": 0.0,
    "last_activity": None,
    "active_tasks": 0,
}
"""Latest statistics extracted from stream events."""

_active_task_ids: set[str] = set()
"""Set of tool_use IDs for currently active Task calls."""


# =============================================================================
# Event Reading Functions
# =============================================================================


def get_recent_events(n: int = MAX_HISTORY) -> list[str]:
    """Get the last N events from stream file efficiently.

    Reads the file backwards from the end to avoid loading the entire
    file into memory (stream.jsonl can be several MB).

    Args:
        n: Maximum number of events to return.

    Returns:
        List of JSON event strings, newest last.
    """
    if not STREAM_FILE.exists():
        return []

    try:
        # Read file in reverse to get last N lines efficiently
        with open(STREAM_FILE, "rb") as f:
            # Seek to end
            f.seek(0, 2)
            file_size = f.tell()

            if file_size == 0:
                return []

            # Read chunks from end until we have enough lines
            chunk_size = 8192
            lines: list[str] = []
            position = file_size

            while position > 0 and len(lines) <= n:
                read_size = min(chunk_size, position)
                position -= read_size
                f.seek(position)
                chunk = f.read(read_size).decode("utf-8", errors="replace")

                # Split and accumulate lines
                chunk_lines = chunk.split("\n")
                if lines:
                    # Merge with previous partial line
                    chunk_lines[-1] += lines[0]
                    lines = chunk_lines + lines[1:]
                else:
                    lines = chunk_lines

            # Return last N non-empty lines
            return [line.strip() for line in lines[-n:] if line.strip()]

    except Exception as e:
        _LOG.error("Failed to read recent events: %s", e)
        return []


def read_complete_lines(path: Path, pos: int) -> tuple[list[str], int]:
    """Read newline-terminated lines from *path* starting at byte offset *pos*.

    A trailing partial line (the writer hasn't flushed its newline yet) is
    left in the file: the returned offset points just past the last newline,
    so the next call picks the line up once it is complete. This prevents
    broadcasting truncated JSON fragments when we poll mid-write.

    Returns:
        (lines, new_pos) where lines are stripped, non-empty strings.
    """
    with open(path, "rb") as f:
        f.seek(pos)
        chunk = f.read()
    if not chunk:
        return [], pos
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return [], pos
    complete = chunk[: last_nl + 1]
    lines = [ln.decode("utf-8", errors="replace").strip() for ln in complete.split(b"\n")]
    return [ln for ln in lines if ln], pos + last_nl + 1


# =============================================================================
# WebSocket Broadcasting
# =============================================================================


async def broadcast(message: str) -> None:
    """Send a message to all connected WebSocket clients.

    Automatically removes dead connections that fail to receive.

    Args:
        message: JSON string to send to all clients.
    """
    if not connected_clients:
        return

    clients = list(connected_clients)
    tasks = [ws.send_text(message) for ws in clients]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    dead = {ws for ws, r in zip(clients, results) if isinstance(r, Exception)}

    if dead:
        connected_clients.difference_update(dead)
        _LOG.info("Removed %d dead connections, %d remaining", len(dead), len(connected_clients))


async def tail_stream() -> None:
    """Watch stream.jsonl and broadcast new events to all clients.

    Uses watchfiles to efficiently monitor the file for changes.
    Handles file truncation gracefully (when wendy-bot trims old events).
    Runs forever in a background task started by start_watcher().
    """
    _LOG.info("Starting brain feed watcher...")

    while True:
        try:
            # Wait for file to exist
            while not STREAM_FILE.exists():
                _LOG.debug("Waiting for stream file to exist...")
                await asyncio.sleep(5)

            pos = STREAM_FILE.stat().st_size
            _LOG.info("Stream file found, starting from position %d", pos)

            # force_polling=True: inotify events from writes in other
            # containers (wendy bot) don't propagate to wendy-web on shared
            # volumes, so fall back to stat-based polling.
            async for changes in awatch(STREAM_FILE, force_polling=True):
                deleted = False
                for change_type, _ in changes:
                    if change_type == Change.deleted:
                        _LOG.warning("Stream file deleted, waiting for recreation...")
                        deleted = True
                        break

                    try:
                        current_size = STREAM_FILE.stat().st_size

                        # Handle file truncation (wendy-bot trims to 5000 lines)
                        # Skip to current end and ignore this batch - the trim rewrites
                        # the whole file so we'd re-broadcast everything otherwise
                        if current_size < pos:
                            _LOG.info("File truncated, jumping to end (was %d, now %d)", pos, current_size)
                            pos = current_size
                            continue

                        if current_size <= pos:
                            continue

                        new_lines, pos = read_complete_lines(STREAM_FILE, pos)
                        for line in new_lines:
                            update_stats_from_event(line)
                            await broadcast(line)

                    except FileNotFoundError:
                        _LOG.warning("Stream file disappeared during read")
                        deleted = True
                        break
                if deleted:
                    # Restart the outer loop so we re-wait for the file and
                    # re-anchor pos instead of tailing a stale watch handle.
                    break

        except Exception as e:
            _LOG.exception("Watcher error: %s", e)
            await asyncio.sleep(5)


# =============================================================================
# Client Management
# =============================================================================


def add_client(ws: WebSocket) -> bool:
    """Add a WebSocket client connection.

    The socket must already be accepted: broadcast() sends to every
    registered client, and sending to an un-accepted socket raises, which
    would get the client silently evicted before it ever saw a live event.

    Args:
        ws: WebSocket connection to add.

    Returns:
        True if added successfully, False if at MAX_CLIENTS capacity.
    """
    if len(connected_clients) >= MAX_CLIENTS:
        return False
    connected_clients.add(ws)
    _LOG.info("Client connected, total: %d", len(connected_clients))
    return True


def remove_client(ws: WebSocket) -> None:
    """Remove a WebSocket client connection.

    Args:
        ws: WebSocket connection to remove.
    """
    connected_clients.discard(ws)
    _LOG.info("Client disconnected, total: %d", len(connected_clients))


def client_count() -> int:
    """Get the number of currently connected WebSocket clients.

    Returns:
        Number of active connections.
    """
    return len(connected_clients)


# =============================================================================
# Statistics Functions
# =============================================================================


def get_stats() -> dict:
    """Get current brain feed statistics.

    Combines real-time stats from stream events with data from
    session state and database.

    Returns:
        Dict with keys: viewers, context_tokens, context_pct, session_cost,
        last_activity, active_tasks, session_messages, cached_messages,
        session_id, total_input, total_output, cache_read.
    """
    stats = {
        "viewers": len(connected_clients),
        "context_tokens": _latest_stats["context_tokens"],
        "context_pct": _latest_stats["context_pct"],
        "session_cost": _latest_stats["session_cost"],
        "last_activity": _latest_stats["last_activity"],
        "active_tasks": _latest_stats["active_tasks"],
        "session_messages": 0,
        "cached_messages": 0,
    }

    # Get session state from SQLite
    try:
        if DB_PATH.exists():
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                # Get first channel's session stats
                row = conn.execute(
                    "SELECT * FROM channel_sessions ORDER BY last_used_at DESC LIMIT 1"
                ).fetchone()
                if row:
                    stats["session_messages"] = row["message_count"]
                    stats["session_id"] = row["session_id"][:8] if row["session_id"] else ""
                    stats["total_input"] = row["total_input_tokens"]
                    stats["total_output"] = row["total_output_tokens"]
                    stats["cache_read"] = row["total_cache_read_tokens"]
    except Exception as e:
        _LOG.debug("Failed to read session state: %s", e)

    # Get message history count
    try:
        if DB_PATH.exists():
            with sqlite3.connect(DB_PATH) as conn:
                count = conn.execute("SELECT COUNT(*) FROM message_history").fetchone()[0]
                stats["cached_messages"] = count  # Keep key for backwards compat
    except Exception as e:
        _LOG.debug("Failed to count message history: %s", e)

    return stats


def update_stats_from_event(event_json: str) -> None:
    """Update internal stats from a stream event.

    Parses the event JSON and updates _latest_stats with:
    - Context token usage (from assistant messages)
    - Session cost (from result events)
    - Active task count (increments on Task tool_use, decrements on tool_result)
    - Last activity timestamp

    Args:
        event_json: JSON string of the stream event.
    """
    global _latest_stats
    try:
        data = json.loads(event_json)
        event = data.get("event", {})
        ts = data.get("ts")

        if ts:
            _latest_stats["last_activity"] = ts

        # Track context usage from assistant messages
        if event.get("type") == "assistant":
            message = event.get("message", {})
            usage = message.get("usage", {})
            if usage:
                # Calculate context load from cache read tokens
                cache_read = usage.get("cache_read_input_tokens", 0)
                input_tokens = usage.get("input_tokens", 0)
                window = context_window_for(message.get("model"))
                _latest_stats["context_tokens"] = cache_read + input_tokens
                _latest_stats["context_pct"] = round(
                    (_latest_stats["context_tokens"] / window) * 100, 1
                )

        # Track costs from result events
        if event.get("type") == "result":
            cost = event.get("total_cost_usd", 0)
            if cost:
                _latest_stats["session_cost"] = round(cost, 4)

        # Track active Task tool calls by ID
        if event.get("type") == "assistant":
            content = event.get("message", {}).get("content", [])
            for block in content:
                if block.get("type") == "tool_use" and block.get("name") == "Task":
                    tool_id = block.get("id")
                    if tool_id:
                        _active_task_ids.add(tool_id)
                        _latest_stats["active_tasks"] = len(_active_task_ids)

        # Remove completed tasks on matching tool results
        if event.get("type") == "user":
            content = event.get("message", {}).get("content", [])
            for block in content:
                if block.get("type") == "tool_result":
                    tool_id = block.get("tool_use_id")
                    if tool_id:
                        _active_task_ids.discard(tool_id)
                        _latest_stats["active_tasks"] = len(_active_task_ids)

    except Exception as e:
        _LOG.debug("Failed to parse event for stats: %s", e)


# =============================================================================
# Subagent Functions
# =============================================================================


def get_subagents_dir() -> Path | None:
    """Get the subagents directory for the current Claude session.

    Looks up the session ID from SQLite channel_sessions and scans
    Claude project directories matching -data-wendy-channels-* for
    the matching session's subagents directory.

    Returns:
        Path to subagents directory, or None if not found.
    """
    try:
        if not DB_PATH.exists():
            return None
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT session_id FROM channel_sessions ORDER BY last_used_at DESC LIMIT 1"
        ).fetchone()
        conn.close()

        if not row or not row["session_id"]:
            return None

        session_id = row["session_id"]
        projects_dir = CLAUDE_DIR / "projects"
        if not projects_dir.exists():
            return None

        for project_dir in projects_dir.glob("-data-wendy-channels-*"):
            subagents_dir = project_dir / session_id / "subagents"
            if subagents_dir.exists():
                return subagents_dir

        return None
    except Exception as e:
        _LOG.debug("Failed to get subagents dir: %s", e)
        return None


def list_agents() -> list[dict]:
    """List all subagent files with metadata.

    Scans the subagents directory for agent-*.jsonl files and extracts
    metadata from each (slug, task description, size, modified time).

    Returns:
        List of agent dicts sorted by modified time (newest first).
        Each dict has: id, slug, task, size, modified, path.
    """
    subagents_dir = get_subagents_dir()
    if not subagents_dir:
        return []

    agents = []
    try:
        for f in subagents_dir.glob("agent-*.jsonl"):
            stat = f.stat()
            agent_id = f.stem.replace("agent-", "")

            # Read first line to get agent metadata and task description
            slug = None
            task = None
            try:
                with open(f) as fp:
                    first_line = fp.readline()
                    if first_line:
                        data = json.loads(first_line)
                        slug = data.get("slug", "")
                        # Extract task from the prompt message
                        msg = data.get("message", {})
                        content = msg.get("content", "")
                        if isinstance(content, str) and content:
                            # Get first line of prompt, truncated
                            task = content.split("\n")[0][:60]
            except (OSError, json.JSONDecodeError, KeyError):
                pass

            agents.append({
                "id": agent_id,
                "slug": slug,
                "task": task,
                "size": stat.st_size,
                "modified": int(stat.st_mtime * 1000),
                "path": str(f),
            })

        # Sort by modified time, newest first
        agents.sort(key=lambda x: x["modified"], reverse=True)
        return agents
    except Exception as e:
        _LOG.debug("Failed to list agents: %s", e)
        return []


def get_agent_events(agent_id: str, limit: int = 50) -> list[str]:
    """Get recent events from a specific subagent's log.

    Reads the last N lines from agent-{agent_id}.jsonl efficiently
    by reading backwards from the end.

    Args:
        agent_id: The agent ID (filename without agent- prefix and .jsonl).
        limit: Maximum number of events to return.

    Returns:
        List of JSON event strings, newest last.
    """
    subagents_dir = get_subagents_dir()
    if not subagents_dir:
        return []

    agent_file = subagents_dir / f"agent-{agent_id}.jsonl"
    if not agent_file.exists():
        return []

    try:
        # Read last N lines
        with open(agent_file, "rb") as f:
            f.seek(0, 2)
            file_size = f.tell()
            if file_size == 0:
                return []

            chunk_size = 8192
            lines: list[str] = []
            position = file_size

            while position > 0 and len(lines) <= limit:
                read_size = min(chunk_size, position)
                position -= read_size
                f.seek(position)
                chunk = f.read(read_size).decode("utf-8", errors="replace")
                chunk_lines = chunk.split("\n")
                if lines:
                    chunk_lines[-1] += lines[0]
                    lines = chunk_lines + lines[1:]
                else:
                    lines = chunk_lines

            return [line.strip() for line in lines[-limit:] if line.strip()]
    except Exception as e:
        _LOG.debug("Failed to read agent events: %s", e)
        return []


# =============================================================================
# Channel Map
# =============================================================================


def get_channels_map() -> dict:
    """Return {channel_id: display_name} from channel_sessions, preferring thread_name for threads.

    Used to label channel chips in the feed UI.
    """
    try:
        if not DB_PATH.exists():
            return {}
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                """
                SELECT cs.channel_id, COALESCE(tr.thread_name, cs.folder) AS display_name
                FROM channel_sessions cs
                LEFT JOIN thread_registry tr ON tr.thread_id = cs.channel_id
                WHERE cs.channel_id IS NOT NULL AND cs.folder IS NOT NULL
                """
            ).fetchall()
            return {str(row[0]): row[1] for row in rows}
    except Exception as e:
        _LOG.debug("Failed to get channels map: %s", e)
        return {}


# =============================================================================
# Beads Watcher
# =============================================================================


_last_good_beads: list[dict] = []
"""Last successfully parsed beads list, reused if a snapshot read fails."""


def _read_beads_list() -> list[dict]:
    """Read beads from the snapshot file written by wendy's TaskRunner.

    On a read/parse failure (e.g. we caught the file mid-write), returns the
    last good list instead of an empty one so a transient race never wipes
    the beads panel on every connected dashboard.
    """
    global _last_good_beads
    if not BEADS_SNAPSHOT.exists():
        return []
    try:
        raw = json.loads(BEADS_SNAPSHOT.read_text())
    except Exception as e:
        _LOG.debug("Failed to read beads snapshot: %s", e)
        return _last_good_beads

    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        return _last_good_beads
    beads = [
        {
            "id": d.get("id", "?"),
            "title": d.get("title", "Untitled"),
            "status": d.get("status", "open"),
            "created": d.get("created", d.get("created_at")),
            "updated": d.get("updated", d.get("updated_at", d.get("created"))),
            "phase": d.get("phase"),
            "model": d.get("model"),
            "remote": d.get("remote"),
            "_channel": d.get("_channel"),
            "close_reason": d.get("close_reason", ""),
            "priority": d.get("priority", 2),
            "labels": d.get("labels", []),
        }
        for d in raw
    ]
    order = {"in_progress": 0, "open": 1, "closed": 2, "tombstone": 3}
    beads.sort(key=lambda b: (order.get(b["status"], 4),))
    _last_good_beads = beads
    return beads


def _extract_task_id(filename: str) -> str | None:
    """Parse task_id from agent_{task_id}_{ts}.log filename."""
    name = filename.removesuffix(".log")
    if name.startswith("agent_") and "_" in name[6:]:
        return name[6:].rsplit("_", 1)[0]
    return None


def read_task_log(task_id: str, offset: int = 0, log_id: str = "") -> dict:
    """Bounded, rotation-aware task log reads; never consume partial JSON lines."""
    import re

    if not re.fullmatch(r"[a-zA-Z0-9_-]+", task_id):
        raise ValueError("Invalid task ID")
    empty = {"task_id": task_id, "log": "", "offset": 0, "log_id": "", "complete": False}
    try:
        files = [p for p in ORCHESTRATOR_LOGS_DIR.glob(f"agent_{task_id}_*.log")
                 if _extract_task_id(p.name) == task_id]
        if not files:
            return empty
        path = max(files, key=lambda p: (p.stat().st_mtime_ns, p.name))
        size = path.stat().st_size
        if (log_id and log_id != path.name) or offset < 0 or offset > size:
            offset = 0
        max_read = 256 * 1024
        truncated = offset == 0 and size > max_read
        with path.open("rb") as handle:
            if truncated:
                handle.seek(max(0, size - max_read))
                handle.readline()
                offset = handle.tell()
            else:
                handle.seek(offset)
            chunk = handle.read(max_read)
            end = chunk.rfind(b"\n") + 1
            if not end and len(chunk) == max_read:
                # Skip a single oversized record rather than pinning the cursor.
                while chunk and b"\n" not in chunk:
                    chunk = handle.read(max_read)
                newline = chunk.find(b"\n")
                offset = handle.tell() - len(chunk) + newline + 1 if newline >= 0 else handle.tell()
                chunk, end, truncated = b"", 0, True
            content = chunk[:end].decode("utf-8", errors="replace")
            handle.seek(max(0, size - 8192))
            tail = handle.read(8192).decode("utf-8", errors="replace")
        complete = any(marker in tail for marker in ("=== TASK COMPLETE ===", "=== TASK FAILED ==="))
        for line in tail.splitlines():
            try:
                event = json.loads(line)
                if isinstance(event, dict) and event.get("type") == "result":
                    complete = True
            except json.JSONDecodeError:
                pass
        return {"task_id": task_id, "log": content, "offset": offset + end,
                "log_id": path.name, "attempt_id": path.stem.rsplit("_", 1)[-1],
                "complete": complete, "truncated": truncated,
                "modified_at": int(path.stat().st_mtime * 1000)}
    except OSError:
        return empty


async def tail_beads() -> None:
    """Watch orchestrator logs and beads snapshot; broadcast live bead updates.

    Two broadcast types emitted:
    - {"type": "beads_list", "beads": [...]}  when beads_snapshot.json changes
    - {ts, bead_id, channel_id: null, event: {...}}  when an agent log grows
    """
    _LOG.info("Starting beads watcher...")
    log_positions: dict[str, int] = {}

    # Anchor logs that already exist at watcher start to their current end so
    # history isn't re-broadcast. Anything not seeded here is a new file --
    # its first change starts from position 0 regardless of change_type
    # (force_polling on Docker volumes often reports new files as `modified`,
    # not `added`, so change_type alone can't identify new files).
    if ORCHESTRATOR_LOGS_DIR.exists():
        for existing in ORCHESTRATOR_LOGS_DIR.glob("*.log"):
            try:
                log_positions[str(existing)] = existing.stat().st_size
            except OSError:
                pass

    while True:
        try:
            watch_dirs = []
            if ORCHESTRATOR_LOGS_DIR.exists():
                watch_dirs.append(ORCHESTRATOR_LOGS_DIR)
            if BEADS_SNAPSHOT.parent.exists():
                watch_dirs.append(BEADS_SNAPSHOT.parent)

            if not watch_dirs:
                await asyncio.sleep(10)
                continue

            async for changes in awatch(*watch_dirs, force_polling=True):
                for change_type, path_str in changes:
                    path = Path(path_str)

                    # beads snapshot changed -> broadcast updated beads list
                    if path == BEADS_SNAPSHOT:
                        beads = _read_beads_list()
                        await broadcast(json.dumps({"type": "beads_list", "beads": beads}))
                        continue

                    # Agent log file changed -> tail new lines
                    if path.parent == ORCHESTRATOR_LOGS_DIR and path.suffix == ".log":
                        if change_type == Change.deleted:
                            log_positions.pop(path_str, None)
                            continue
                        task_id = _extract_task_id(path.name)
                        if not task_id:
                            continue
                        try:
                            current_size = path.stat().st_size
                            # A file we haven't seen before is new: start from
                            # 0 so the agent's first events aren't skipped.
                            # Files present at watcher start were seeded above.
                            pos = log_positions.get(path_str, 0)
                            if current_size < pos:
                                pos = 0  # file was truncated/replaced
                            if current_size <= pos:
                                log_positions[path_str] = current_size
                                continue
                            new_lines, new_pos = read_complete_lines(path, pos)
                            log_positions[path_str] = new_pos
                            ts = int(time.time() * 1000)
                            broadcast_count = 0
                            for line in new_lines:
                                line = line.strip()
                                if not line:
                                    continue
                                # Try to parse as stream-json event
                                try:
                                    event_data = json.loads(line)
                                    if not isinstance(event_data, dict):
                                        continue
                                    # Wrap as a bead event envelope
                                    envelope = {
                                        "ts": event_data.get("ts", ts),
                                        "bead_id": task_id,
                                        "channel_id": None,
                                        "attempt_id": path.stem.rsplit("_", 1)[-1],
                                        "event": event_data.get("event", event_data),
                                    }
                                    await broadcast(json.dumps(envelope))
                                    broadcast_count += 1
                                except json.JSONDecodeError:
                                    pass  # skip non-JSON log lines
                            if broadcast_count:
                                _LOG.info(
                                    "bead %s: broadcast %d events to %d clients",
                                    task_id, broadcast_count, len(connected_clients),
                                )
                        except (FileNotFoundError, OSError) as e:
                            _LOG.warning("could not tail %s: %s", path, e)

        except Exception as e:
            _LOG.exception("Beads watcher error: %s", e)
            await asyncio.sleep(5)


# =============================================================================
# Watcher Control
# =============================================================================


def start_watcher() -> None:
    """Start the file watcher background tasks.

    Launches tail_stream() and tail_beads() if not already running.
    Called on FastAPI startup when auth is configured.
    """
    global _watcher_task, _beads_watcher_task
    if _watcher_task is None or _watcher_task.done():
        _watcher_task = asyncio.create_task(tail_stream())
        _LOG.info("Brain feed watcher started")
    if _beads_watcher_task is None or _beads_watcher_task.done():
        _beads_watcher_task = asyncio.create_task(tail_beads())
        _LOG.info("Brain beads watcher started")
