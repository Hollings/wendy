"""The turn engine is usable without a Discord client or Discord credentials."""
import asyncio
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

from wendy import task_auth
from wendy.conversation import ConversationEngine, launch_turn
from wendy.model_stream import ClaudeCliError
from wendy.state import StateManager
from wendy.turns import GenerationJob, TurnOutcome, TurnPhase, TurnStore, current_turn


def test_engine_and_default_model_import_without_discord():
    # A fresh interpreter avoids passing because another test cached the gateway.
    subprocess.run(
        [sys.executable, "-c", """
import sys
sys.modules["discord"] = None
from wendy.conversation import ConversationEngine
from wendy.cli import run_cli
from wendy.provider_fallback import run_with_fallback
assert "wendy.discord_client" not in sys.modules
"""],
        cwd=Path(__file__).resolve().parents[1], check=True,
    )


async def test_default_runner_forwards_host_prompt_and_turn_options(tmp_path, monkeypatch):
    from wendy import cli, state

    database = StateManager(tmp_path / "test.db")
    monkeypatch.setattr(state, "state", database)
    monkeypatch.setenv("WENDY_CHATGPT_FALLBACK", "0")
    model, provider = AsyncMock(), AsyncMock()
    monkeypatch.setattr(cli, "run_cli", model)
    engine = ConversationEngine(
        TurnStore(database), build_prompt=lambda *_: "installation rules",
        model_options=lambda *_: {"nudge_override": "read this inbox"},
    )
    outcome = await engine.run(7, {"name": "room"}, GenerationJob(), on_provider=provider)
    assert outcome == TurnOutcome.SUCCEEDED
    provider.assert_awaited_once_with("claude")
    model.assert_awaited_once_with(
        channel_id=7, channel_config={"name": "room"}, system_prompt="installation rules",
        nudge_override="read this inbox", model_override=None,
    )


async def test_separate_hosts_with_the_same_channel_have_independent_turns(tmp_path):
    first, second = (StateManager(tmp_path / name) for name in ("one.db", "two.db"))
    started, release = asyncio.Event(), asyncio.Event()
    owner, other = GenerationJob(), GenerationJob()
    first.update_last_seen(7, 100)

    async def interrupted(**kwargs):
        first.update_last_seen(7, 101)
        started.set()
        await release.wait()
        raise ClaudeCliError("interrupted model")

    async def success(**kwargs):
        assert kwargs["system_prompt"] == "two / local"
        assert current_turn.get() == other.turn_id
        assert second.get_last_seen(7) is None
        second.update_last_seen(7, 222)

    one = ConversationEngine(TurnStore(first), build_prompt=lambda *_: "one", run_model=interrupted)
    two = ConversationEngine(
        TurnStore(second), build_prompt=lambda _, cfg: f"two / {cfg['name']}", run_model=success,
    )
    active = {}
    launch_turn(active, 7, owner, one.run(7, {}, owner))
    assert active[7] is owner
    try:
        await asyncio.wait_for(started.wait(), 2)
        outcome = await asyncio.wait_for(two.run(7, {"name": "local"}, other), 2)
        assert outcome == TurnOutcome.SUCCEEDED and owner.phase == TurnPhase.RUNNING
    finally:
        release.set()
        await owner.task
    assert owner.outcome == TurnOutcome.FAILED
    assert first.get_last_seen(7) == 100 and second.get_last_seen(7) == 222
    assert first._get_conn().execute("SELECT turn_id FROM conversation_turns").fetchone()[0] == owner.turn_id
    assert second._get_conn().execute("SELECT turn_id FROM conversation_turns").fetchone()[0] == other.turn_id


async def test_retry_exhaustion_restores_cursor_and_revokes_each_attempt(tmp_path, monkeypatch):
    monkeypatch.delenv("WENDY_MODEL_OVERRIDE", raising=False)
    delay, on_error, provider = AsyncMock(), Mock(), AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", delay)
    state = StateManager(tmp_path / "turns.db")
    state.update_last_seen(7, 10)
    tokens, attempts = [], []

    async def unavailable(**kwargs):
        assert state.get_last_seen(7) == 10
        assert all(task_auth.lookup(token) is None for token in tokens)
        await kwargs["on_provider"]("local")
        attempts.append((current_turn.get(), kwargs["model_override"]))
        tokens.append(task_auth.issue(role="controller", channel_id=7))
        state.update_last_seen(7, 20)
        raise ClaudeCliError("unavailable", overloaded=True)

    engine = ConversationEngine(TurnStore(state), build_prompt=lambda *_: "test", run_model=unavailable)
    job = GenerationJob()
    try:
        result = await engine.run(7, {"model": "haiku"}, job, on_provider=provider, on_error=on_error)
        assert result == TurnOutcome.UNAVAILABLE and job.phase == TurnPhase.FINISHED
        assert current_turn.get() is None and state.get_last_seen(7) == 10
        assert len({turn_id for turn_id, _ in attempts}) == 3
        assert [model for _, model in attempts] == [None, "haiku", "haiku"]
        assert all(task_auth.lookup(token) is None for token in tokens)
        assert delay.await_args_list == [call(10), call(60)]
        assert provider.await_args_list == [call("local")] * 3
        on_error.assert_called_once()
        assert engine.store.recover() == 0
    finally:
        for token in tokens:
            task_auth.revoke(token)
