"""Shared runtime scheduling and recovery tests, using a deterministic clock."""
from __future__ import annotations

import types
from functools import partial

import pytest

from wendy import runtime
from wendy.cli import is_transient_api_failure
from wendy.conversation import launch_turn
from wendy.profiles import Profile
from wendy.recovery import OutageRecovery
from wendy.runtime import Runtime
from wendy.turns import GenerationJob

# ---------------------------------------------------------------------------
# Generation start / WENDY interrupt orchestration
# ---------------------------------------------------------------------------

class _Timer:
    def __init__(self, loop, delay, cb, args):
        self.loop, self.delay, self.cb, self.args = loop, delay, cb, args

    def cancel(self):
        self.loop.timers.remove(self)

    def fire(self):
        self.loop.timers.remove(self)
        self.cb(*self.args)


class _FakeLoop:
    def __init__(self):
        self.created = []
        self.timers: list[_Timer] = []

    def create_task(self, coro):
        self.created.append(coro)
        return types.SimpleNamespace(done=lambda: False, cancel=lambda: None)

    def call_later(self, delay, cb, *args):
        timer = _Timer(self, delay, cb, args)
        self.timers.append(timer)
        return timer


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    loop = _FakeLoop()
    monkeypatch.setattr(runtime, "launch_turn", partial(launch_turn, loop=loop))
    monkeypatch.setattr(runtime, "OutageRecovery", lambda _: OutageRecovery(lambda: loop, base_delay=120, max_delay=1800))
    return loop


def _fake_bot(clock, pending=True):
    bot = Runtime(None, {42: {"model": "sonnet"}}, lambda cid: object(), Profile(lambda *_: "test"))
    bot.synthetics = []
    bot._respond = lambda cid, job: ("gen", cid, job)
    bot.synthetic = lambda *args: bot.synthetics.append(args)
    bot.pending = lambda cid: pending
    bot.on_outage = lambda cid, delay: clock.created.append(("notice", cid, delay))
    return bot


def test_start_generation_leaves_model_override_to_run_cli(clock):
    """The channel's configured model must not travel as ``model_override``.

    ``resolve_model`` only honours WENDY_MODEL_OVERRIDE when model_override is
    None, so passing the channel model here exempted every channel with an
    explicit model: with the override set to opus, coding (model=sonnet) kept
    running Sonnet while chat (no model) switched. This happened live."""
    bot = _fake_bot(clock)
    bot.trigger(42)
    job = bot.active_jobs[42]
    assert job.task is not None
    assert clock.created == [("gen", 42, job)]


def test_start_generation_skips_when_paused(clock):
    bot = _fake_bot(clock)
    bot.paused = True
    bot.trigger(42)
    assert clock.created == [] and bot.active_jobs == {}


def test_interrupt_swaps_job_before_cancel_and_restarts_without_override(clock):
    """WENDY: the active-job entry is replaced *before* cancel() so the old
    task's finally sees a foreign job and won't restart itself; a synthetic
    system message is queued; the fresh turn carries no model override."""
    bot = _fake_bot(clock)
    seen_at_cancel = []
    old_job = GenerationJob()
    old_job.task = types.SimpleNamespace(
        done=lambda: False,
        cancel=lambda: seen_at_cancel.append(bot.active_jobs[42]),
    )
    bot.active_jobs[42] = old_job
    bot.interrupt(42, "delta")

    new_job = bot.active_jobs[42]
    assert new_job is not old_job
    assert seen_at_cancel == [new_job]
    assert bot.synthetics == [
        (42, "System", "[delta interrupted you. Whatever you were doing may not be finished.]"),
    ]
    assert clock.created == [("gen", 42, new_job)]
    assert new_job.task is not None


def test_finalize_ignores_a_job_that_was_interrupted(clock):
    """The cancelled task's finally must not touch the replacement job."""
    bot = _fake_bot(clock)
    old_job, new_job = GenerationJob(), GenerationJob()
    old_job.new_message_pending = True  # would normally trigger a restart
    bot.active_jobs[42] = new_job
    bot._finish(42, old_job)
    assert bot.active_jobs[42] is new_job
    assert clock.created == []


# ---------------------------------------------------------------------------
# Outage recovery: retry the queue after the Claude API errors out
# ---------------------------------------------------------------------------

def test_transient_api_failure_classification():
    """500s and other 5xx must retry like 529s. Live: a turn died on a 500
    minutes before the 529s started and was treated as a hard failure."""
    assert is_transient_api_failure("API Error: 529 Overloaded. This is a server-side issue")
    assert is_transient_api_failure("API Error: 500 Internal server error. This is a server-side issue")
    assert is_transient_api_failure("API Error: 503 Service Unavailable")
    assert is_transient_api_failure("CLI succeeded but API returned overloaded_error")
    assert not is_transient_api_failure("API Error: 401 Unauthorized")
    assert not is_transient_api_failure("API Error: 400 invalid_request_error")
    assert not is_transient_api_failure("OAuth token expired")
    assert not is_transient_api_failure("")
    assert not is_transient_api_failure(None)


def test_finalize_schedules_recovery_when_ladder_gave_up(clock):
    """An unavailable turn arms a backoff timer, drops the active job, posts the
    outage notice once, and does NOT start an immediate turn even though
    messages arrived mid-turn (the API is down; it would fail again)."""
    bot = _fake_bot(clock, pending=True)
    job = GenerationJob()
    job.outcome = runtime.TurnOutcome.UNAVAILABLE
    job.new_message_pending = True
    bot.active_jobs[42] = job

    bot._finish(42, job)

    assert 42 not in bot.active_jobs
    assert bot.recovery.pending(42)
    assert bot.recovery.attempts(42) == 1
    assert [t.delay for t in clock.timers] == [120]
    assert clock.created == [("notice", 42, 120)]


def test_recovery_notice_only_on_first_attempt_of_an_outage(clock):
    bot = _fake_bot(clock, pending=True)
    for _ in range(3):
        job = GenerationJob()
        job.outcome = runtime.TurnOutcome.UNAVAILABLE
        bot.active_jobs[42] = job
        bot._finish(42, job)
    notices = [c for c in clock.created if c[0] == "notice"]
    assert notices == [("notice", 42, 120)]
    assert bot.recovery.attempts(42) == 3
    assert [t.delay for t in clock.timers] == [480]  # 120 -> 240 -> 480, one armed


def test_recovery_skipped_when_queue_is_empty(clock):
    bot = _fake_bot(clock, pending=False)
    job = GenerationJob()
    job.outcome = runtime.TurnOutcome.UNAVAILABLE
    bot.active_jobs[42] = job
    bot._finish(42, job)
    assert not bot.recovery.pending(42)
    assert clock.created == []


def test_recovery_fire_starts_a_fresh_turn_and_keeps_backoff(clock):
    bot = _fake_bot(clock, pending=True)
    bot.recovery.schedule(42, bot._retry)

    clock.timers[0].fire()

    job = bot.active_jobs[42]
    assert clock.created == [("gen", 42, job)]
    assert not bot.recovery.pending(42)
    # Attempts persist until a turn succeeds, so another failure backs off further.
    assert bot.recovery.attempts(42) == 1
    assert bot.recovery.delay_for(42) == 240


def test_recovery_fire_stands_down_when_a_turn_is_already_running(clock):
    bot = _fake_bot(clock, pending=True)
    running = GenerationJob()
    running.task = types.SimpleNamespace(done=lambda: False, cancel=lambda: None)
    bot.active_jobs[42] = running
    bot.recovery.schedule(42, bot._retry)

    clock.timers[0].fire()

    assert bot.active_jobs[42] is running
    assert clock.created == []


def test_recovery_fire_resets_when_queue_drained_or_paused(clock):
    bot = _fake_bot(clock, pending=False)
    bot.recovery.schedule(42, bot._retry)
    clock.timers[0].fire()
    assert bot.recovery.attempts(42) == 0 and clock.created == []

    bot = _fake_bot(clock, pending=True)
    bot.paused = True
    bot.recovery.schedule(42, bot._retry)
    clock.timers[0].fire()
    assert clock.created == []


def test_new_turn_cancels_pending_recovery_but_keeps_attempts(clock):
    """A human message during the backoff starts a turn that reads the queue,
    so the timer is redundant. The counter survives: if that turn fails too,
    the next retry keeps backing off instead of restarting at the base delay."""
    bot = _fake_bot(clock, pending=True)
    bot.recovery.schedule(42, bot._retry)
    bot.recovery.schedule(42, bot._retry)
    assert bot.recovery.pending(42)

    bot.trigger(42)

    assert not bot.recovery.pending(42)
    assert clock.timers == []
    assert bot.recovery.attempts(42) == 2
    assert 42 in bot.active_jobs
