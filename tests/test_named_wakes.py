from wendy.state import StateManager
from wendy.turns import SYNTHETIC, TurnOutcome, TurnStore


def test_named_wakes_restart_and_failure(tmp_path):
    db = tmp_path / "state.sqlite"
    first = StateManager(db)
    first.set_wake(1, "drama", "check", 100, 60)
    first.set_wake(1, "default", "old", 102, None)
    first.set_wake(1, "default", "new", 110, None)
    first.set_wake(2, "drama", "other", 105, None)
    assert first.cancel_wake(2, "drama")
    sm = StateManager(db)
    ready = sm.queue_due_wakes(240)
    assert len(ready) == 2
    assert [r["due_at"] for r in sm.list_wakes(1)] == [280]
    assert sm.queue_due_wakes(241) == set()
    notices = sm.get_unseen_notifications_for_wendy()
    assert {n.payload["message"] for n in notices} == {"check", "new"}
    n = next(n for n in notices if n.title == "drama")
    assert sm.queue_due_wakes(281) == {n.id}
    store = TurnStore(sm)
    for outcome in (TurnOutcome.FAILED, TurnOutcome.SUCCEEDED):
        store.begin(1, outcome.value)
        assert sm.materialize_task_notification(n.id, 1, "check", author="Self-Wake")
        sm.mark_synthetics_delivered([SYNTHETIC + n.id])
        store.finish(outcome.value, outcome)
        if outcome == TurnOutcome.FAILED:
            failed = next(item for item in sm.get_unseen_notifications_for_wendy() if item.id == n.id)
            assert failed.payload["failed"]
            sm.mark_wake_failure_reported(n.id)
    assert n.id not in {item.id for item in sm.get_unseen_notifications_for_wendy()}
    assert sm.cancel_wake(1, "drama")


async def _exercise_commands(sm, monkeypatch):
    import asyncio
    import os
    import sys
    from pathlib import Path

    from aiohttp.test_utils import TestClient, TestServer

    from wendy import api_server, task_auth

    monkeypatch.setattr(api_server, 'state_manager', sm)
    token = task_auth.issue(role='controller', channel_id=7)
    worker = task_auth.issue(role='worker', task_key='test:wake')
    try:
        async with TestClient(TestServer(api_server.create_app(tools=frozenset({api_server.Tool.WAKES})))) as api:
            async def wake(*args, credential=token):
                env = {**os.environ, 'WENDY_API_TOKEN': credential, 'WENDY_CHANNEL_ID': '7',
                       'NO_PROXY': 'localhost,127.0.0.1', 'WENDY_PROXY_PORT': str(api.port)}
                p = await asyncio.create_subprocess_exec(
                    sys.executable, str(Path(__file__).resolve().parents[1] / 'bin/wake'), *args,
                    env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await p.communicate()
                return p.returncode, (out + err).decode()
            assert (await wake('--name', 'drama', 'every', '12h', 'check drama'))[0] == 0
            assert (await wake('10s', 'check build'))[0] == 0
            code, schedules = await wake('list')
            assert code == 0 and 'every 43200s' in schedules and 'check build' in schedules
            assert (await wake('cancel', 'drama', credential=worker))[0] != 0
            assert 'Schedule cancelled.' in (await wake('cancel', 'drama'))[1]
            assert 'drama' not in (await wake('list'))[1]
    finally:
        task_auth.revoke(token)
        task_auth.revoke(worker)


def test_wake_cli_through_controller(tmp_path, monkeypatch):
    import asyncio
    asyncio.run(_exercise_commands(StateManager(tmp_path / "cli.sqlite"), monkeypatch))
