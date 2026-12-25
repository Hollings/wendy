"""Shared model subprocess events, error classification and diagnostic logs."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any

from . import task_auth
from .config import MAX_STREAM_LOG_LINES
from .paths import STREAM_LOG_FILE, WENDY_BASE

_LOG = logging.getLogger(__name__)

_LIMIT = re.compile(
    r"you['’]?ve hit your (?:(?:session|weekly|usage|plan|5[-‐‑ ]hour|7[-‐‑ ]day) )?limit\b"
    r"|usage limit (?:reached|exceeded)|usage_limit_exceeded", re.I,
)


def rejected_quota_reset(events: list[dict], result: dict) -> float | None:
    """Use the latest quota decision for a failed Claude request, never a warning or a bare 429."""
    if result.get("api_error_status") != 429 and result.get("api_error_type") != "rate_limit_error":
        return None
    for event in reversed(events):
        if event is result:
            continue
        if event.get("type") == "result":
            break
        if event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info")
        if not isinstance(info, dict) or info.get("status") != "rejected":
            return None
        if info.get("rateLimitType") not in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
            return None
        reset = info.get("resetsAt")
        now = time.time()
        if isinstance(reset, (int, float)) and now < reset <= now + 8 * 86400:
            return reset
        break
    return None


def usage_limited(error: Exception) -> bool:
    if isinstance(error, ClaudeCliError) and error.quota_reset_at is not None:
        return True
    return bool(_LIMIT.search(str(error)))


class ClaudeCliError(Exception):
    """Base exception for Claude CLI errors.

    ``overloaded`` marks a transient server-side API failure (529 overloaded
    or any other 5xx). The client uses it to decide whether the turn is
    worth retrying -- first with the in-turn model fallback ladder, then via
    the outage recovery timer once that ladder gives up.
    """

    def __init__(self, message: str, *, overloaded: bool = False, quota_reset_at: float | None = None) -> None:
        super().__init__(message)
        self.overloaded = overloaded
        self.quota_reset_at = quota_reset_at


_TRANSIENT_API_FAILURE_RE = re.compile(
    r"overloaded"
    r"|api error:? *5\d\d"
    r"|internal server error"
    r"|service unavailable"
    r"|bad gateway"
    r"|gateway time-?out",
    re.IGNORECASE,
)


def is_transient_api_failure(detail: str | None) -> bool:
    """True if a CLI failure message describes a retryable server-side API error.

    Live example: a turn died on ``API Error: 500 Internal server error``
    minutes before the 529s started; it was treated as a hard failure and the
    channel went silent until the next human message.
    """
    return bool(detail) and bool(_TRANSIENT_API_FAILURE_RE.search(detail))


def append_to_stream_log(event: dict, channel_id: int | None) -> None:
    """Append a single event to the rolling stream log file."""
    try:
        STREAM_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        enriched = {
            "ts": int(time.time() * 1000),
            "channel_id": str(channel_id) if channel_id else None,
            "event": event,
        }
        with STREAM_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(enriched) + "\n")
    except Exception as e:
        _LOG.error("Failed to append to stream log: %s", e)


def trim_stream_log() -> None:
    """Trim stream log to MAX_STREAM_LOG_LINES."""
    try:
        if not STREAM_LOG_FILE.exists():
            return
        with STREAM_LOG_FILE.open("rb") as stream:
            lines = deque(stream, maxlen=MAX_STREAM_LOG_LINES + 1)
        if len(lines) > MAX_STREAM_LOG_LINES:
            lines.popleft()
            with STREAM_LOG_FILE.open("wb") as stream:
                stream.writelines(lines)
    except Exception as e:
        _LOG.error("Failed to trim stream log: %s", e)


def save_debug_log(events: list[dict], channel_id: int | None) -> None:
    """Save CLI events to debug log file (keeps last 20)."""
    try:
        debug_dir = WENDY_BASE / "debug_logs"
        debug_dir.mkdir(parents=True, exist_ok=True)

        timestamp = int(time.time() * 1000)
        channel_str = str(channel_id) if channel_id else "unknown"
        log_path = debug_dir / f"{channel_str}_{timestamp}.json"

        log_path.write_text(json.dumps({
            "timestamp": timestamp,
            "channel_id": channel_id,
            "events": events,
        }, indent=2))

        logs = sorted(debug_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for old_log in logs[:-20]:
            old_log.unlink()
    except Exception as e:
        _LOG.error("Failed to save debug log: %s", e)


def _jsonl_line_is_overloaded(line: str) -> bool:
    """Return True if a session-JSONL line is an actual API overloaded error.

    Substring matching alone is not enough: conversation content can contain
    the literal string ``overloaded_error`` (a pasted error log, Wendy reading
    her own source), which used to kill healthy sessions. Only trust entries
    the CLI marks as API errors, or non-conversation record types.
    """
    if "overloaded_error" not in line:
        return False
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return False
    if entry.get("isApiErrorMessage"):
        return True
    return entry.get("type") not in ("user", "assistant", "summary")


def _stream_event_is_overloaded(event: dict) -> bool:
    """Return True if a stream-json event is an actual overloaded API error
    (not conversation content quoting the string)."""
    if event.get("isApiErrorMessage"):
        return True
    etype = event.get("type")
    if etype == "result":
        return bool(event.get("is_error"))
    return etype not in ("user", "assistant")


async def _watch_session_for_overloaded(
    session_jsonl: Path,
    proc: asyncio.subprocess.Process,
    poll_interval: float = 3.0,
) -> bool:
    """Poll the session JSONL for overloaded_error entries.

    The CLI swallows 529 overloaded errors internally and retries for
    ~4 minutes without emitting anything on stdout.  This watcher reads
    the tail of the session file every *poll_interval* seconds.  When it
    spots an overloaded API error entry, it kills the subprocess so the
    caller can retry with a different model.

    Returns True only when an overloaded error was detected (and the
    process killed); False when the loop exits because the CLI ended on
    its own.  The caller must use this return value, not task-completion
    state, to decide whether an overload happened.
    """
    # Record the file size at start so we only scan new bytes.
    try:
        initial_size = session_jsonl.stat().st_size
    except OSError:
        initial_size = 0

    partial = ""
    while proc.returncode is None:
        await asyncio.sleep(poll_interval)
        try:
            current_size = session_jsonl.stat().st_size
        except OSError:
            continue
        if current_size <= initial_size:
            continue
        # Read only the new tail.
        try:
            with open(session_jsonl, encoding="utf-8", errors="replace") as f:
                f.seek(initial_size)
                new_data = f.read()
        except OSError:
            continue
        initial_size = current_size
        # Parse complete lines only; carry any trailing partial line over to
        # the next poll so a mid-write read can't corrupt the JSON parse.
        lines = (partial + new_data).split("\n")
        partial = lines.pop()
        if any(_jsonl_line_is_overloaded(line) for line in lines):
            _LOG.warning("Session JSONL contains overloaded API error, killing CLI")
            _kill_process(proc)
            return True
    return False


async def _stream_cli_output(
    proc: asyncio.subprocess.Process,
    channel_id: int,
    idle_timeout: int,
    max_runtime: int,
    session_jsonl: Path | None = None,
    controller_token: str | None = None,
    stop_on_result: bool = False,
) -> tuple[list[dict], dict[str, Any]]:
    """Read stream-json events from the CLI subprocess stdout.

    Uses an **idle timeout** rather than a wall-clock cap: the timer resets
    every time a line of output arrives.  A separate *max_runtime* acts as
    an absolute safety net for runaway sessions.

    If *session_jsonl* is provided, a background watcher polls the file
    for ``overloaded_error`` entries and kills the process immediately
    so we don't wait for the CLI's ~4 min internal retry loop.

    Returns:
        (events, usage) where *usage* comes from the ``result`` event.
    """
    # Start the overloaded watcher if we have a session file path.
    watcher_task: asyncio.Task | None = None
    if session_jsonl is not None:
        watcher_task = asyncio.create_task(
            _watch_session_for_overloaded(session_jsonl, proc)
        )

    events: list[dict] = []
    usage: dict[str, Any] = {}
    start = time.monotonic()
    overloaded_detected = False

    try:
        while True:
            elapsed = time.monotonic() - start
            remaining = max_runtime - elapsed
            if remaining <= 0:
                _LOG.error("CLI hit max runtime of %ds", max_runtime)
                raise TimeoutError(f"hit max runtime ({max_runtime}s)")

            try:
                raw = await asyncio.wait_for(
                    proc.stdout.readline(),
                    timeout=min(idle_timeout, remaining),
                )
            except TimeoutError:
                elapsed = time.monotonic() - start
                if elapsed >= max_runtime - 1:
                    msg = f"hit max runtime ({max_runtime}s)"
                else:
                    msg = f"idle for {idle_timeout}s (total runtime {elapsed:.0f}s)"
                _LOG.error("CLI %s", msg)
                raise TimeoutError(msg) from None

            if not raw:  # EOF -- process closed stdout
                break

            decoded = raw.decode("utf-8").strip()
            if not decoded:
                continue
            try:
                event = json.loads(decoded)
                events.append(event)
                if len(events) == 1:
                    _LOG.info('CLI first event: channel=%d elapsed_ms=%.1f', channel_id,
                              (time.monotonic() - start) * 1000)
                if event.get('type') == 'system' and event.get('subtype') == 'init' and event.get('model'):
                    # --model may be a bare alias (e.g. "opus"); record what it resolved to.
                    _LOG.info('CLI init: channel=%d model=%s', channel_id, event['model'])
                if event.get('type') == 'system' and event.get('session_id') and controller_token:
                    scope = task_auth.lookup(controller_token)
                    if scope:
                        scope['session_id'] = event['session_id']
                append_to_stream_log(event, channel_id)
                if event.get("type") == "result":
                    usage = event.get("usage", {})
                    if stop_on_result:
                        break
                # Also check stdout in case the CLI does emit it here.
                if "overloaded_error" in decoded and _stream_event_is_overloaded(event):
                    _LOG.warning("Detected overloaded_error in stream output")
                    overloaded_detected = True
                    _kill_process(proc)
                    break
            except json.JSONDecodeError:
                continue
    finally:
        if watcher_task is not None:
            watcher_task.cancel()
            # The watcher's return value is the ONLY reliable overload signal:
            # it also finishes uncancelled (returning False) when the CLI
            # exits on its own and the watcher's poll notices before we tear
            # it down -- inferring from done()/cancelled() state misreported
            # those successful turns as overloaded.
            try:
                if await watcher_task:
                    overloaded_detected = True
            except asyncio.CancelledError:
                pass
            except Exception:
                # A watcher crash must not fail an otherwise-good turn.
                _LOG.warning("Overloaded watcher crashed", exc_info=True)

    if overloaded_detected:
        raise ClaudeCliError("API returned overloaded_error", overloaded=True)

    return events, usage


def _kill_process(proc: asyncio.subprocess.Process | None) -> None:
    """Kill *proc* if it is still running, swallowing errors."""
    if proc is None:
        return
    if proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass
