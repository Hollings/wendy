"""Fault injection at inbox, ownership and Discord side-effect boundaries."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wendy import api_server, discord_client, task_auth
from wendy.cli import ClaudeCliError
from wendy.platforms import discord as delivery
from wendy.profiles import Profile
from wendy.runtime import Runtime
from wendy.state import StateManager
from wendy.turns import SYNTHETIC, GenerationJob, TurnOutcome, TurnPhase, TurnStore, current_turn


@pytest.fixture
def state(tmp_path, monkeypatch):
    sm = StateManager(tmp_path / 'turns.db')
    sm.update_last_seen(42, 100)
    monkeypatch.setattr(discord_client, 'state_manager', sm)
    monkeypatch.setattr(api_server, 'state_manager', sm)
    return sm


def add_message(state, mid, content='message'):
    state.insert_message(message_id=mid, channel_id=42, guild_id=1, author_id=7,
                         author_nickname='friend', is_bot=False, content=content, timestamp=1)


def test_crash_after_read_restores_real_and_synthetic_inbox(state):
    add_message(state, 101)
    add_message(state, SYNTHETIC + 1)
    TurnStore(state).begin(42, 'old')
    state.update_last_seen(42, 101)
    state.mark_synthetics_delivered([SYNTHETIC + 1])
    reopened = StateManager(state.db_path)
    assert TurnStore(reopened).recover() == 1
    assert reopened.get_last_seen(42) == 100
    assert reopened._get_conn().execute('SELECT delivered FROM message_history WHERE message_id=?',
                                        (SYNTHETIC + 1,)).fetchone()[0] == 0
    assert TurnStore(reopened).recover() == 0


def test_success_commit_is_atomic_and_not_recovered(state):
    add_message(state, SYNTHETIC + 1)
    store = TurnStore(state)
    store.begin(42, 'ok')
    state.mark_synthetics_delivered([SYNTHETIC + 1])
    state.update_last_seen(42, 102)
    assert store.finish('ok', TurnOutcome.SUCCEEDED)
    assert not store.finish('ok', TurnOutcome.INTERRUPTED)
    assert store.recover() == 0
    assert state.get_last_seen(42) == 102
    assert state._get_conn().execute('SELECT count(*) FROM message_history').fetchone()[0] == 0


def test_failed_first_turn_leaves_an_unread_watermark(state):
    state.reset_last_seen(42)
    store = TurnStore(state)
    store.begin(42, 'first')
    state.update_last_seen(42, 101)
    store.recover()
    assert state.get_last_seen(42) == 0


def test_only_one_durable_owner_and_stale_finish_cannot_rollback_successor(state):
    store = TurnStore(state)
    store.begin(42, 'one')
    with pytest.raises(sqlite3.IntegrityError):
        store.begin(42, 'two')
    store.finish('one', TurnOutcome.INTERRUPTED)
    store.begin(42, 'two')
    state.update_last_seen(42, 500)
    assert not store.finish('one', TurnOutcome.FAILED)
    assert state.get_last_seen(42) == 500


@pytest.mark.parametrize('confirmed', [False, True])
def test_crash_after_send_preserves_evidence_without_assuming_delivery(state, confirmed):
    store = TurnStore(state)
    store.begin(42, 'one')
    sid = store.intent('one', 42, 'Already answered')
    if confirmed:
        store.sent(sid, 200)
    TurnStore(StateManager(state.db_path)).recover()
    row = state._get_conn().execute('SELECT * FROM conversation_sends').fetchone()
    assert row['status'] == ('confirmed' if confirmed else 'unknown')
    evidence = state._get_conn().execute('SELECT content FROM message_history WHERE message_id>=?',
                                        (SYNTHETIC,)).fetchone()[0]
    assert row['status'] in evidence and 'Already answered' in evidence
    assert 'inspect recent channel history' in evidence


def test_commit_failure_rolls_back_all_parts(state):
    store = TurnStore(state)
    add_message(state, SYNTHETIC + 1)
    store.begin(42, 'one')
    state.mark_synthetics_delivered([SYNTHETIC + 1])
    state._get_conn().execute("""CREATE TRIGGER reject_finish BEFORE UPDATE ON conversation_turns
        BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.finish('one', TurnOutcome.SUCCEEDED)
    assert state._get_conn().execute('SELECT delivered FROM message_history').fetchone()[0] == 1
    assert state._get_conn().execute('SELECT phase FROM conversation_turns').fetchone()[0] == 'running'


def make_bot(monkeypatch, runner):
    bot = Runtime(discord_client.state_manager, {42: {}}, Mock(), Profile(lambda *_: 'test'), run_model=runner)
    monkeypatch.setattr(api_server, '_request_gateway', Mock(get=lambda: bot))
    return bot


@pytest.mark.asyncio
async def test_interrupt_waits_for_cleanup_before_replacement_reads(state, monkeypatch):
    started, release, cleaning = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []
    async def runner(*_, **__):
        if not started.is_set():
            state.update_last_seen(42, 200)
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
        else:
            seen.append(state.get_last_seen(42))
            state.update_last_seen(42, 300)
    bot = make_bot(monkeypatch, runner)
    old, new = GenerationJob(), GenerationJob()
    bot.active_jobs[42] = old
    old.task = asyncio.create_task(bot._respond(42, old))
    await started.wait()
    bot.active_jobs[42] = new
    old.task.cancel()
    await cleaning.wait()
    new.task = asyncio.create_task(bot._respond(42, new))
    await asyncio.sleep(0)
    assert seen == []
    release.set()
    await asyncio.gather(old.task, new.task, return_exceptions=True)
    assert seen == [100] and state.get_last_seen(42) == 300
    assert old.outcome == TurnOutcome.INTERRUPTED
    assert new.outcome == TurnOutcome.SUCCEEDED
    assert old.phase == new.phase == TurnPhase.FINISHED


@pytest.mark.asyncio
async def test_cancel_during_send_drain_waits_and_records_confirmation(state, monkeypatch):
    sending, release = asyncio.Event(), asyncio.Event()
    async def send(**kwargs):
        sending.set()
        await release.wait()
        return SimpleNamespace(id=200)
    channel = SimpleNamespace(id=42, send=send)
    send_task = None
    async def runner(*_, **__):
        nonlocal send_task
        state.update_last_seen(42, 150)
        send_task = asyncio.create_task(api_server._send_recorded(channel, 42, {'content': 'answer'}))
        await sending.wait()
    monkeypatch.setattr(delivery, '_save_bot_message', Mock())
    bot = make_bot(monkeypatch, runner)
    job = GenerationJob()
    bot.active_jobs[42] = job
    job.task = asyncio.create_task(bot._respond(42, job))
    await sending.wait()
    await asyncio.sleep(0)
    job.task.cancel()
    await asyncio.sleep(0)
    assert not job.task.done() and not send_task.done()
    release.set()
    await asyncio.gather(job.task, return_exceptions=True)
    assert state.get_last_seen(42) == 100
    assert state._get_conn().execute('SELECT status FROM conversation_sends').fetchone()[0] == 'confirmed'
    assert job.outcome == TurnOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_invalid_later_batch_action_sends_nothing(state, monkeypatch):
    channel = SimpleNamespace(send=AsyncMock())
    response = await api_server._execute_batch_actions([
        {'type': 'send_message', 'content': 'would have been sent'}, {'type': 'bad'}], delivery.DiscordChannel(channel, 42, state), 42)
    assert response.status == 400
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_batch_reports_confirmed_and_uncertain_actions(state, monkeypatch):
    store = TurnStore(state)
    job = GenerationJob()
    job.transition(TurnPhase.RUNNING)
    store.begin(42, job.turn_id)
    monkeypatch.setattr(api_server, '_request_gateway', Mock(get=lambda: SimpleNamespace(state=state, profile=Profile(Mock()), active_jobs={42: job})))
    monkeypatch.setattr(delivery, '_save_bot_message', Mock())
    channel = SimpleNamespace(send=AsyncMock(side_effect=[SimpleNamespace(id=200, content='first'), OSError('lost response')]))
    token = current_turn.set(job.turn_id)
    try:
        response = await api_server._execute_batch_actions([
            {'type': 'send_message', 'content': 'first'}, {'type': 'send_message', 'content': 'second'}], delivery.DiscordChannel(channel, 42, state), 42)
    finally:
        current_turn.reset(token)
    body = json.loads(response.body)
    assert response.status == 502 and body['results'][0]['message_id'] == 200
    assert body['uncertain_action'] == 1
    assert [r[0] for r in state._get_conn().execute('SELECT status FROM conversation_sends ORDER BY rowid')] == ['confirmed', 'unknown']


@pytest.mark.asyncio
async def test_stale_owner_cannot_send(state, monkeypatch):
    job = GenerationJob()
    monkeypatch.setattr(api_server, '_request_gateway', Mock(get=lambda: SimpleNamespace(state=state, profile=Profile(Mock()), active_jobs={42: job})))
    channel = SimpleNamespace(send=AsyncMock())
    context = current_turn.set('old-owner')
    try:
        with pytest.raises(RuntimeError, match='ended'):
            await api_server._send_recorded(channel, 42, {'content': 'stale'})
    finally:
        current_turn.reset(context)
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_capability_records_sends_and_fences_replaced_owner(state, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    job = GenerationJob()
    job.transition(TurnPhase.RUNNING)
    TurnStore(state).begin(42, job.turn_id)
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=200, content='reply', attachments=[])))
    bot = SimpleNamespace(state=state, profile=Profile(Mock()), active_jobs={42: job}, configs={42: {}}, get_outbound=lambda cid: delivery.DiscordChannel(channel, cid, state))
    monkeypatch.setattr(delivery, '_save_bot_message', Mock())
    monkeypatch.setattr(api_server, 'check_for_new_messages', lambda _: [])
    context = current_turn.set(job.turn_id)
    token = task_auth.issue(role='controller', channel_id=42)
    current_turn.reset(context)
    client = TestClient(TestServer(api_server.create_app(bot)), headers={'Authorization': 'Bearer ' + token})
    await client.start_server()
    try:
        response = await client.post('/api/send_message', json={'channel_id': 42, 'content': 'reply'})
        assert response.status == 200
        assert state._get_conn().execute('SELECT status FROM conversation_sends').fetchone()[0] == 'confirmed'
        bot.active_jobs[42] = GenerationJob()
        response = await client.post('/api/send_message', json={'channel_id': 42, 'content': 'stale'})
        assert response.status == 409
        response = await client.get('/api/check_messages/42')
        assert response.status == 409
        channel.send.assert_awaited_once()
    finally:
        await client.close()
        task_auth.revoke(token)


@pytest.mark.asyncio
async def test_failure_before_begin_does_not_touch_existing_cursor(state, monkeypatch):
    bot = make_bot(monkeypatch, AsyncMock())
    bot.engine.build_prompt = Mock(side_effect=ValueError('bad config'))
    job = GenerationJob()
    bot.active_jobs[42] = job
    await bot._respond(42, job)
    assert state.get_last_seen(42) == 100
    assert job.outcome == TurnOutcome.FAILED
    assert state._get_conn().execute('SELECT count(*) FROM conversation_turns').fetchone()[0] == 0


@pytest.mark.asyncio
async def test_cancel_during_retry_wait_does_not_leave_an_owner(state, monkeypatch):
    waiting = asyncio.Event()
    async def retry_delay(_):
        waiting.set()
        await asyncio.Future()
    bot = make_bot(monkeypatch, AsyncMock(side_effect=ClaudeCliError('overloaded', overloaded=True)))
    monkeypatch.setattr(discord_client.asyncio, 'sleep', retry_delay)
    job = GenerationJob()
    bot.active_jobs[42] = job
    job.task = asyncio.create_task(bot._respond(42, job))
    await waiting.wait()
    assert job.phase == TurnPhase.RETRYING
    job.task.cancel()
    await asyncio.gather(job.task, return_exceptions=True)
    assert job.phase == TurnPhase.FINISHED and job.outcome == TurnOutcome.INTERRUPTED
    assert TurnStore(state).recover() == 0
    assert state.get_last_seen(42) == 100


def test_capabilities_follow_turn_and_are_disabled_at_interrupt():
    context = current_turn.set('owner')
    try:
        token = task_auth.issue(role='controller', channel_id=42)
        assert task_auth.lookup(token)['turn_id'] == 'owner'
        task_auth.deactivate_turn('owner')
        assert task_auth.lookup(token) is None
    finally:
        task_auth.revoke(token)
        current_turn.reset(context)


@pytest.mark.asyncio
async def test_overload_attempts_finalize_once_and_success_clears_timeout(state, monkeypatch):
    runner = AsyncMock(side_effect=[ClaudeCliError('timed out overloaded', overloaded=True), None])
    bot = make_bot(monkeypatch, runner)
    original_finalize = bot._finish
    bot._finish = Mock(side_effect=original_finalize)
    monkeypatch.setattr(discord_client.asyncio, 'sleep', AsyncMock())
    job = GenerationJob()
    bot.active_jobs[42] = job
    await bot._respond(42, job)
    assert runner.await_count == 2
    bot._finish.assert_called_once()
    assert job.outcome == TurnOutcome.SUCCEEDED
    assert [r[0] for r in state._get_conn().execute('SELECT outcome FROM conversation_turns ORDER BY rowid')] == ['timed_out', 'succeeded']
