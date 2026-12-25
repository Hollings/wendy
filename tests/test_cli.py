"""Tests for wendy.cli."""
from __future__ import annotations

from wendy.cli import (
    build_cli_command,
    extract_forked_session_id,
    get_permissions_for_channel,
)
from wendy.prompt import build_nudge_prompt

# =========================================================================
# Permissions
# =========================================================================


def test_get_permissions_full_mode():
    config = {"mode": "full", "_folder": "coding", "name": "coding"}
    allowed, disallowed = get_permissions_for_channel(config)
    assert "Read" in allowed
    assert "WebSearch" in allowed
    assert "Bash" in allowed
    assert "/data/wendy/channels/coding/" in allowed
    assert "/app/" in disallowed


def test_get_permissions_chat_mode():
    config = {"mode": "chat", "_folder": "chat", "name": "chat"}
    allowed, disallowed = get_permissions_for_channel(config)
    assert "Read" in allowed
    assert "/data/wendy/channels/chat/" in allowed


def test_get_permissions_uses_folder():
    config = {"mode": "full", "_folder": "custom_folder", "name": "original"}
    allowed, _ = get_permissions_for_channel(config)
    assert "custom_folder" in allowed
    assert "original" not in allowed


# =========================================================================
# CLI command building
# =========================================================================


def test_build_cli_command_new_session():
    cmd = build_cli_command(
        cli_path="/usr/bin/claude",
        session_id="abc-123",
        is_new_session=True,
        system_prompt="test prompt",
        channel_config={"mode": "full", "_folder": "coding"},
        model="claude-sonnet-4-5-20250929",
    )
    assert "/usr/bin/claude" in cmd
    assert "-p" in cmd
    assert "--session-id" in cmd
    assert "abc-123" in cmd
    assert "--model" in cmd
    assert "claude-sonnet-4-5-20250929" in cmd
    assert "--append-system-prompt" in cmd
    assert "--resume" not in cmd


def test_build_cli_command_resume():
    cmd = build_cli_command(
        cli_path="/usr/bin/claude",
        session_id="abc-123",
        is_new_session=False,
        system_prompt="test prompt",
        channel_config={"mode": "full", "_folder": "coding"},
        model="claude-sonnet-4-5-20250929",
    )
    assert "--resume" in cmd
    assert "abc-123" in cmd
    assert "--session-id" not in cmd


def test_build_cli_command_fork():
    cmd = build_cli_command(
        cli_path="/usr/bin/claude",
        session_id="abc-123",
        is_new_session=True,
        system_prompt="test prompt",
        channel_config={"mode": "full", "_folder": "coding"},
        model="claude-sonnet-4-5-20250929",
        fork_mode=True,
    )
    assert "--resume" in cmd
    assert "--fork-session" in cmd
    assert "--session-id" not in cmd


def test_build_cli_command_requests_summarized_thinking():
    """Headless CLI runs leave thinking.display at the API default, which is
    "omitted" on 5-generation models -- thinking blocks then arrive empty and
    the brain feed has no thoughts to render. The flag must always be present.
    """
    cmd = build_cli_command(
        cli_path="/usr/bin/claude",
        session_id="abc-123",
        is_new_session=True,
        system_prompt="test prompt",
        channel_config={"mode": "full", "_folder": "coding"},
        model="claude-sonnet-5",
    )
    assert cmd[cmd.index("--thinking-display") + 1] == "summarized"


def test_build_cli_command_no_system_prompt():
    cmd = build_cli_command(
        cli_path="/usr/bin/claude",
        session_id="abc-123",
        is_new_session=True,
        system_prompt="",
        channel_config={"mode": "full", "_folder": "coding"},
        model="claude-sonnet-4-5-20250929",
    )
    assert "--append-system-prompt" not in cmd


# =========================================================================
# Nudge prompt
# =========================================================================


def test_build_nudge_prompt_normal():
    prompt = build_nudge_prompt()
    assert "msgs" in prompt
    assert "thread" not in prompt.lower()


def test_build_nudge_prompt_thread():
    prompt = build_nudge_prompt(is_thread=True, thread_name="cool-thread")
    assert "msgs" in prompt
    assert "cool-thread" in prompt
    assert "thread" in prompt.lower()


# =========================================================================
# Forked session ID extraction
# =========================================================================


def test_extract_forked_session_id_from_result():
    events = [
        {"type": "system", "session_id": "sys-id"},
        {"type": "assistant", "message": "hello"},
        {"type": "result", "session_id": "result-id"},
    ]
    assert extract_forked_session_id(events, "coding") == "result-id"


def test_extract_forked_session_id_from_system():
    events = [
        {"type": "system", "session_id": "sys-id"},
        {"type": "assistant", "message": "hello"},
    ]
    assert extract_forked_session_id(events, "coding") == "sys-id"


def test_extract_forked_session_id_none():
    events = [
        {"type": "assistant", "message": "hello"},
    ]
    assert extract_forked_session_id(events, "coding") is None


# =========================================================================
# Overloaded-error detection precision
# =========================================================================


def test_jsonl_overloaded_ignores_conversation_content():
    """Conversation content quoting the literal string must not kill the CLI."""
    import json as _json

    from wendy.model_stream import _jsonl_line_is_overloaded

    user = _json.dumps({"type": "user", "message": {"content": "my log says overloaded_error"}})
    assert not _jsonl_line_is_overloaded(user)
    assistant = _json.dumps({"type": "assistant", "message": {"content": "overloaded_error is matched in cli.py"}})
    assert not _jsonl_line_is_overloaded(assistant)


def test_jsonl_overloaded_detects_api_error_entries():
    import json as _json

    from wendy.model_stream import _jsonl_line_is_overloaded

    api_err = _json.dumps({
        "type": "assistant", "isApiErrorMessage": True,
        "message": {"content": "API Error: 529 overloaded_error"},
    })
    assert _jsonl_line_is_overloaded(api_err)
    # Unknown non-conversation record types containing the string still count.
    other = _json.dumps({"type": "system", "detail": "overloaded_error"})
    assert _jsonl_line_is_overloaded(other)


def test_jsonl_overloaded_partial_or_plain_lines():
    from wendy.model_stream import _jsonl_line_is_overloaded

    assert not _jsonl_line_is_overloaded('{"type": "assistant", "overloaded_error')  # torn mid-write
    assert not _jsonl_line_is_overloaded("nothing to see here")


def test_stream_event_overloaded_precision():
    from wendy.model_stream import _stream_event_is_overloaded

    assert not _stream_event_is_overloaded({"type": "assistant", "message": {}})
    assert not _stream_event_is_overloaded({"type": "user"})
    assert not _stream_event_is_overloaded({"type": "result", "is_error": False})
    assert _stream_event_is_overloaded({"type": "result", "is_error": True})
    assert _stream_event_is_overloaded({"type": "assistant", "isApiErrorMessage": True})


# =========================================================================
# CLI subprocess environment
# =========================================================================


def test_build_cli_env_strips_sensitive_but_keeps_auth(monkeypatch):
    """SENSITIVE_ENV_VARS are stripped from the CLI env, but the CLI auth
    token is explicitly re-added -- this exact path has silently broken
    production auth before."""
    from wendy.cli import _build_cli_env

    monkeypatch.setenv("DISCORD_TOKEN", "super-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "also-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token-value")
    monkeypatch.setenv("SOME_HARMLESS_VAR", "keep-me")

    env = _build_cli_env("general", 123, beads_enabled=False)

    assert "DISCORD_TOKEN" not in env
    assert "GEMINI_API_KEY" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token-value"
    assert env["SOME_HARMLESS_VAR"] == "keep-me"
    assert env["WENDY_CHANNEL_ID"] == "123"
    assert "WENDY_ENRICHMENT" not in env


def test_build_cli_env_beads_and_enrichment(monkeypatch):
    from wendy.cli import _build_cli_env

    env = _build_cli_env("coding", 456, beads_enabled=True, enrichment=True)
    assert env["BEADS_DIR"].endswith(".beads")
    assert env["WENDY_ENRICHMENT"] == "1"


# =========================================================================
# Stream output / overloaded watcher
# =========================================================================


class _FakeProc:
    """Minimal stand-in for asyncio.subprocess.Process in stream tests."""

    def __init__(self, stdout, returncode=None):
        self.stdout = stdout
        self.returncode = returncode
        self.killed = False

    def kill(self):
        self.killed = True
        self.returncode = -9


async def test_stream_watcher_natural_exit_is_not_overloaded(tmp_path, monkeypatch):
    """A watcher that finishes because the CLI exited on its own must NOT be
    read as an overloaded error. Before the fix, done()-and-not-cancelled()
    was treated as detection, so any turn where the process exited before the
    watcher was cancelled raised a false ClaudeCliError -- rolling back and
    re-running a perfectly successful turn."""
    import asyncio

    from wendy import model_stream

    # Keep the stream log out of /data on dev machines.
    monkeypatch.setattr(model_stream, "append_to_stream_log", lambda event, channel_id: None)

    session_jsonl = tmp_path / "session.jsonl"
    session_jsonl.write_text('{"type": "assistant", "message": {}}\n')

    reader = asyncio.StreamReader()
    reader.feed_data(b'{"type": "result", "usage": {"output_tokens": 7}}\n')

    # returncode already set: the process exited, so the watcher's
    # `while proc.returncode is None` loop ends immediately and the task
    # completes uncancelled -- the exact shape of the false positive.
    proc = _FakeProc(reader, returncode=0)

    async def feed_eof_later():
        # Yield so the watcher task runs to completion while the stream loop
        # is blocked waiting for more stdout (as it is between real events).
        await asyncio.sleep(0.05)
        reader.feed_eof()

    eof_task = asyncio.ensure_future(feed_eof_later())
    events, usage = await model_stream._stream_cli_output(
        proc, channel_id=1, idle_timeout=5, max_runtime=30,
        session_jsonl=session_jsonl,
    )
    await eof_task

    assert usage == {"output_tokens": 7}
    assert [e["type"] for e in events] == ["result"]
    assert not proc.killed


async def test_stream_watcher_real_overload_still_raises(tmp_path, monkeypatch):
    """The watcher's true-positive path still surfaces as ClaudeCliError."""
    import asyncio
    import json

    import pytest

    from wendy import model_stream

    monkeypatch.setattr(model_stream, "append_to_stream_log", lambda event, channel_id: None)

    session_jsonl = tmp_path / "session.jsonl"
    session_jsonl.write_text("")

    reader = asyncio.StreamReader()
    proc = _FakeProc(reader, returncode=None)

    async def grow_session_then_wait():
        # Give the stream loop time to start, then append an overloaded entry.
        await asyncio.sleep(0.05)
        with open(session_jsonl, "a") as f:
            f.write(json.dumps({
                "type": "system",
                "isApiErrorMessage": True,
                "message": {"content": "API Error: 529 overloaded_error"},
            }) + "\n")

    # Speed the watcher's poll up for the test.
    orig_watch = model_stream._watch_session_for_overloaded

    def fast_watch(session, p, poll_interval=3.0):
        return orig_watch(session, p, poll_interval=0.05)

    monkeypatch.setattr(model_stream, "_watch_session_for_overloaded", fast_watch)

    async def run_stream():
        return await model_stream._stream_cli_output(
            proc, channel_id=1, idle_timeout=5, max_runtime=30,
            session_jsonl=session_jsonl,
        )

    async def close_stdout_on_kill():
        # When the watcher kills the proc, unblock the readline with EOF.
        while not proc.killed:
            await asyncio.sleep(0.01)
        reader.feed_eof()

    writer = asyncio.ensure_future(grow_session_then_wait())
    closer = asyncio.ensure_future(close_stdout_on_kill())
    with pytest.raises(model_stream.ClaudeCliError) as excinfo:
        await run_stream()
    await writer
    await closer

    assert excinfo.value.overloaded
    assert proc.killed
