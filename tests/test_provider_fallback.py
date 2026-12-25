"""Quota routing, persisted return time, and cross-provider context handoffs."""
import asyncio
import datetime as dt
import time
from unittest.mock import AsyncMock

import pytest

from wendy import provider_fallback as fallback
from wendy.cli import ClaudeCliError
from wendy.state import StateManager


@pytest.mark.asyncio
async def test_old_success_does_not_clear_newer_quota_failure(state, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    async def old_request(**kwargs):
        started.set()
        await release.wait()
    monkeypatch.setattr(fallback, 'run_chatgpt', AsyncMock())
    old = asyncio.create_task(fallback.run_with_fallback(old_request, channel_id=42,
                                                       channel_config={}, system_prompt='p'))
    await started.wait()
    await fallback.run_with_fallback(AsyncMock(side_effect=ClaudeCliError("You've hit your limit")),
                                     channel_id=43, channel_config={}, system_prompt='p')
    release.set()
    await old
    assert fallback.blocked(state)
    assert fallback.snapshot(state)['quota_revision'] == 1

@pytest.fixture
def state(tmp_path, monkeypatch):
    sm = StateManager(tmp_path / "state.db")
    sm.create_session(42, "claude-original", "chat")
    monkeypatch.setenv("WENDY_CHATGPT_FALLBACK", "1")
    import wendy.state
    monkeypatch.setattr(wendy.state, "state", sm)
    return sm


@pytest.mark.asyncio
async def test_astra_trial_survives_restart_and_expires_into_claude_handoff(state, monkeypatch):
    astra, claude, color = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(fallback, "run_chatgpt", astra)
    until = int(time.time()) + 86400
    state.memory_set(fallback._TRIAL_KEY, until)
    reopened = StateManager(state.db_path)
    assert fallback.astra_trial_active(reopened, until - 1)
    assert not fallback.astra_trial_active(reopened, until)
    kwargs = dict(channel_config={"name": "chat"}, system_prompt="p")
    for cid in (42, 43):
        await fallback.run_with_fallback(claude, channel_id=cid, on_provider=color, **kwargs)
        astra.assert_awaited_with(channel_id=cid, trial=True, **kwargs)
    claude.assert_not_awaited()
    color.assert_awaited_with("chatgpt")
    assert not fallback.blocked(state)
    state.memory_set(fallback._KEY, {"channels": {"42": {"claude_session": "claude-original", "after": 10}}})
    state.insert_message(message_id=11, channel_id=42, guild_id=1, author_id=2, author_nickname="friend",
                         content="Astra handoff", is_bot=False, timestamp=1000)
    state.memory_set(fallback._TRIAL_KEY, int(time.time()) - 1)
    await fallback.run_with_fallback(claude, channel_id=42, on_provider=color, **kwargs)
    assert "Astra handoff" in claude.call_args.kwargs["nudge_override"]
    color.assert_awaited_with("claude")
    assert state.get_session(42).session_id == "claude-original"


@pytest.mark.asyncio
async def test_trial_respects_isolation_and_preserves_real_quota_state(state, monkeypatch):
    astra, claude = AsyncMock(), AsyncMock()
    monkeypatch.setattr(fallback, "run_chatgpt", astra)
    state.memory_set(fallback._TRIAL_KEY, time.time() + 3600)
    args = dict(channel_id=42, channel_config={}, system_prompt="p")
    await fallback.run_with_fallback(claude, **args, enrichment=True)
    await fallback.run_with_fallback(claude, **{**args, "channel_config": {"_isolated": True}})
    await fallback.run_with_fallback(claude, **args, model_override="sonnet")
    assert claude.await_count == 3
    astra.assert_not_awaited()
    state.memory_set(fallback._KEY, {"blocked_until": time.time() + 7200})
    await fallback.run_with_fallback(claude, **args)
    astra.assert_awaited_with(trial=True, **args)
    state.memory_set(fallback._TRIAL_KEY, 0)
    await fallback.run_with_fallback(claude, **args)
    astra.assert_awaited_with(**args)
    assert fallback.blocked(state)


@pytest.mark.asyncio
async def test_trial_only_hands_off_failures_before_tools(state, monkeypatch):
    state.memory_set(fallback._TRIAL_KEY, time.time() + 3600)
    astra = AsyncMock(side_effect=[fallback._BeforeToolsError("unavailable"), ClaudeCliError("after tool")])
    monkeypatch.setattr(fallback, "run_chatgpt", astra)
    claude = AsyncMock()
    args = dict(channel_id=42, channel_config={}, system_prompt="p")
    await fallback.run_with_fallback(claude, **args)
    with pytest.raises(ClaudeCliError, match="after tool"):
        await fallback.run_with_fallback(claude, **args)
    claude.assert_awaited_once()

@pytest.mark.parametrize("text,expected", [
    ("CLI turn failed: You've hit your session limit · resets 2:10am (UTC)", True),
    ("CLI turn failed: You've hit your 5-hour limit · resets 6:40pm (UTC)", True),
    ("You’ve hit your 5-hour limit", True), ("You've hit your 7-day limit", True),
    ("You've hit your rate limit", False), ("Approaching your 5-hour limit", False),
    ("You've hit your weekly limit", True), ("You've hit your limit", True),
    ("API Error: 429 rate_limit_error", False), ("OAuth token has expired", False),
    ("503 Service unavailable", False), ("Failed to read file", False),
])
def test_only_usage_exhaustion_triggers_fallback(text, expected):
    assert fallback.usage_limited(ClaudeCliError(text)) is expected

def test_reset_after_midnight_and_timezone():
    now = dt.datetime(2026, 10, 14, 22, 30, tzinfo=dt.UTC).timestamp()
    expected = dt.datetime(2026, 10, 15, 2, 11, tzinfo=dt.UTC).timestamp()
    assert fallback.reset_time(ClaudeCliError("resets 2:10am (UTC)"), now) == expected
    assert fallback.reset_time(ClaudeCliError("resets 7:10pm (America/Los_Angeles)"), now) == expected
    assert fallback.reset_time(ClaudeCliError("unknown"), now) == now + 900

@pytest.mark.asyncio
async def test_limit_routes_then_skips_claude_until_reset_and_restores_context(state, monkeypatch):
    luna = AsyncMock()
    monkeypatch.setattr(fallback, "run_chatgpt", luna)
    claude = AsyncMock(side_effect=ClaudeCliError("You've hit your session limit · resets 2:10am (UTC)"))
    args = dict(channel_id=42, channel_config={"name":"chat"}, system_prompt="personality")
    await fallback.run_with_fallback(claude, **args)
    assert claude.await_count == 1 and luna.await_count == 1
    assert fallback.blocked(state)
    # The provider selection survives a database-manager restart.
    reopened = StateManager(state.db_path)
    assert fallback.blocked(reopened)
    await fallback.run_with_fallback(claude, **args)
    assert claude.await_count == 1 and luna.await_count == 2
    assert state.get_session(42).session_id == "claude-original"
    data = fallback.snapshot(state)
    data["blocked_until"] = 0
    data["channels"] = {"42":{"claude_session":"claude-original","after":100}}
    state.memory_set(fallback._KEY, data)
    state.insert_message(message_id=101, channel_id=42, guild_id=1, author_id=2, author_nickname="friend",
                         content="Luna and I agreed to use SQLite.", is_bot=False, timestamp=1000)
    claude.side_effect = None
    await fallback.run_with_fallback(claude, **args)
    assert "agreed to use SQLite" in claude.call_args.kwargs["nudge_override"]
    assert fallback.snapshot(state)["channels"] == {}
    assert not fallback.blocked(state)

@pytest.mark.asyncio
@pytest.mark.parametrize("message",["OAuth expired","API Error: 503","API Error: 429"])
async def test_other_errors_do_not_switch_provider(state, monkeypatch, message):
    luna = AsyncMock()
    monkeypatch.setattr(fallback, "run_chatgpt", luna)
    with pytest.raises(ClaudeCliError):
        await fallback.run_with_fallback(AsyncMock(side_effect=ClaudeCliError(message)),
                                         channel_id=42, channel_config={}, system_prompt="p")
    luna.assert_not_awaited()
    assert not fallback.blocked(state)

@pytest.mark.asyncio
async def test_fallback_failure_keeps_cooldown_and_pending_bridge(state, monkeypatch):
    monkeypatch.setattr(fallback, "run_chatgpt", AsyncMock(side_effect=ClaudeCliError("ChatGPT unavailable")))
    with pytest.raises(ClaudeCliError, match="ChatGPT unavailable"):
        await fallback.run_with_fallback(AsyncMock(side_effect=ClaudeCliError("You've hit your session limit")),
                                         channel_id=42, channel_config={}, system_prompt="p")
    assert fallback.blocked(state)

@pytest.mark.asyncio
async def test_new_claude_session_does_not_receive_old_fallback_bridge(state):
    state.memory_set(fallback._KEY, {"channels":{"42":{"claude_session":"old-session","after":0}}})
    claude = AsyncMock()
    await fallback.run_with_fallback(claude, channel_id=42, channel_config={}, system_prompt="p")
    assert "nudge_override" not in claude.call_args.kwargs

def test_context_is_scoped_bounded_and_filters_commands(state):
    for mid, channel, text in [(101,42,"!! image"),(102,42,"!spawn"),(103,42,"-ignore"),
                               (104,43,"private other channel"),(105,42,"recent correction")]:
        state.insert_message(message_id=mid,channel_id=channel,guild_id=1,author_id=2,author_nickname="friend",
                             content=text,is_bot=False,timestamp=1000)
    text = fallback.recent_context(state,42,after=100)
    assert "!! image" in text and "recent correction" in text
    assert "!spawn" not in text and "-ignore" not in text and "private other" not in text

@pytest.mark.asyncio
async def test_fallback_cannot_launch_claude_workers(state, monkeypatch):
    from types import SimpleNamespace

    from wendy import api_server, task_auth
    runner = SimpleNamespace(command=AsyncMock(return_value={"tasks":[]}))
    app = api_server.create_app(task_runner=runner)
    token=task_auth.issue(role="controller",channel_id=42,provider="chatgpt-fallback")
    try:
        for command in ["start","resume","retry","model"]:
            request=SimpleNamespace(app=app, headers={"Authorization":"Bearer "+token},
                                    json=AsyncMock(return_value={"command":command}))
            assert (await api_server.handle_tasks(request)).status == 409
        runner.command.assert_not_awaited()
        request=SimpleNamespace(app=app, headers={"Authorization":"Bearer "+token},
                                json=AsyncMock(return_value={"command":"list"}))
        assert (await api_server.handle_tasks(request)).status == 200
    finally:
        task_auth.revoke(token)

@pytest.mark.asyncio
async def test_queued_claude_workers_wait_for_reset(state):
    import time
    from types import SimpleNamespace

    from wendy.tasks import TaskRunner
    state.memory_set(fallback._KEY,{"blocked_until":time.time()+3600})
    # No other runner state may be read or work launched while its quota is blocked.
    await TaskRunner._schedule(SimpleNamespace(store=SimpleNamespace(state=state)))


@pytest.mark.asyncio
async def test_disabled_fallback_never_intercepts_errors(state, monkeypatch):
    monkeypatch.setenv("WENDY_CHATGPT_FALLBACK","0")
    with pytest.raises(ClaudeCliError):
        await fallback.run_with_fallback(AsyncMock(side_effect=ClaudeCliError("You've hit your limit")),
                                         channel_id=42,channel_config={},system_prompt="p")



@pytest.mark.asyncio
async def test_provider_color_on_quota_and_recovery(state, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from wendy.discord_client import WendyBot

    monkeypatch.setenv("WENDY_CHATGPT_ROLE_ID", "123")
    monkeypatch.setenv("WENDY_CLAUDE_ROLE_ID", "456")
    yellow = SimpleNamespace(id=456, managed=False, permissions=SimpleNamespace(value=0))
    role = SimpleNamespace(id=123, managed=False, permissions=SimpleNamespace(value=0))
    member = SimpleNamespace(get_role=Mock(side_effect={456: yellow}.get), add_roles=AsyncMock(), remove_roles=AsyncMock())
    channel = SimpleNamespace(guild=SimpleNamespace(me=member, get_role=Mock(side_effect={123: role, 456: yellow}.get)))
    bot = SimpleNamespace(_provider_role_lock=asyncio.Lock(), _provider_roles={})
    def update(provider):
        return WendyBot._sync_provider_color(bot, channel, provider)

    monkeypatch.setattr(fallback, "run_chatgpt", AsyncMock())
    claude = AsyncMock(side_effect=ClaudeCliError("You've hit your session limit"))
    await fallback.run_with_fallback(claude, channel_id=42, on_provider=update)
    await fallback.run_with_fallback(claude, channel_id=42, on_provider=update)
    member.add_roles.assert_awaited_once()
    assert member.remove_roles.await_args.args == (yellow,)
    state.memory_set(fallback._KEY, {})
    await fallback.run_with_fallback(AsyncMock(), channel_id=42, on_provider=update)
    assert member.remove_roles.await_args.args == (role,)
    assert member.add_roles.await_args.args == (yellow,)
    member.add_roles.side_effect = TimeoutError()
    await update("chatgpt")
    assert not bot._provider_roles


def test_bridge_keeps_image_and_reply_context_without_ignored_text(state, monkeypatch):
    from wendy import paths
    monkeypatch.setattr(paths, 'find_attachments_for_message', lambda mid, _: ['/local/image.png'])
    state.insert_message(101, 42, 1, 2, 'friend', False, 'question', 1)
    state.insert_message(102, 42, 1, 2, 'friend', False, '', 2, '["https://example.org/img"]', 101)
    state.insert_message(103, 42, 1, 2, 'friend', False, '-ignore this', 3)
    state.insert_message(104, 42, 1, 2, 'friend', False, 'reply', 4, reply_to_id=103)
    for mid in range(105, 230):
        state.insert_message(mid, 42, 1, 2, 'friend', False, '-ignore this', 5)
    context = fallback.recent_context(state, 42, folder="chat")
    assert '[attachment only]' in context and '/local/image.png' in context
    assert 'replying to friend #101: question' in context and '-ignore this' not in context
    state.begin_attachment_download(42, 102)
    assert 'image.png' not in fallback.recent_context(state, 42)
