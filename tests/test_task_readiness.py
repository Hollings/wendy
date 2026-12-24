"""Controller restart behaviour and the command surface in the chat guide."""
import asyncio
import json
import runpy
import shlex
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from wendy import api_server, task_auth
from wendy.prompt import _get_beads_instructions
from wendy.state import StateManager
from wendy.task_store import TaskStore
from wendy.tasks import TaskRunner


@pytest.fixture
def runner(tmp_path):
    return TaskRunner(store=TaskStore(StateManager(tmp_path / 'test.db')), beads=AsyncMock(),
                      configs={123: {'name': 'coding', 'beads_enabled': True}})


@pytest.mark.asyncio
async def test_previous_lease_allows_reads_but_no_submissions(runner):
    runner.store.acquire_runner('previous', time.time())
    service = asyncio.create_task(runner.run())
    token = task_auth.issue(role='controller', queue='coding', channel_id=123)
    try:
        await asyncio.sleep(0)
        request = SimpleNamespace(app=api_server.create_app(task_runner=runner),
                                  headers={'Authorization': 'Bearer ' + token})
        assert json.loads((await api_server.handle_health(request)).text)['tasks'] == 'waiting'
        for command in ['sessions', 'models', 'list']:
            request.json = AsyncMock(return_value={'command': command})
            assert (await api_server.handle_tasks(request)).status == 200
        request.json = AsyncMock(return_value={'command': 'new', 'description': 'test'})
        result = await api_server.handle_tasks(request)
        assert result.status == 503 and 'previous task lease' in result.text
        runner.beads.json.assert_not_awaited()
        assert runner.store.list() == []
    finally:
        task_auth.revoke(token)
        service.cancel()
        await asyncio.gather(service, return_exceptions=True)
    assert runner.status == 'stopped'
    assert runner.store.runner_expiry() > time.time()


@pytest.mark.asyncio
async def test_normal_shutdown_releases_lease_immediately(runner, tmp_path, monkeypatch):
    monkeypatch.setattr('wendy.cli.setup_wendy_scripts', lambda: None)
    monkeypatch.setattr('wendy.cli.setup_channel_folder', lambda *a, **k: None)
    monkeypatch.setattr('wendy.tasks.beads_dir', lambda q: tmp_path)
    runner._snapshot = AsyncMock()
    runner.beads.json.return_value = []
    runner.beads.ready.return_value = []
    service = asyncio.create_task(runner.run())
    try:
        for _ in range(20):
            await asyncio.sleep(0)
            if runner.available:
                break
        assert runner.status == 'ready'
        assert not runner.store.acquire_runner('next', time.time())
    finally:
        service.cancel()
        await asyncio.gather(service, return_exceptions=True)
    assert runner.store.acquire_runner('next', time.time())


@pytest.mark.asyncio
async def test_failed_controller_reports_unavailable(runner, monkeypatch):
    monkeypatch.setenv('WENDY_TASK_MODEL_LIMITS', '[]')
    with pytest.raises(ValueError):
        await runner.run()
    assert runner.status == 'unavailable'


def test_guide_examples_parse_and_do_not_teach_retired_commands():
    from wendy import project_sessions
    guide = Path('config/docs/bd_usage.md').read_text(encoding='utf-8')
    prompt = _get_beads_instructions()
    assert len(prompt) < 1725
    assert 'wtask send' in prompt and 'wtask tell' in prompt and '--parallel' in prompt
    assert 'Trust verified' in prompt
    assert 'bd create' not in guide + prompt
    parser = runpy.run_path('bin/wtask')['parser']()
    examples = [line for line in guide.splitlines() if line.startswith('wtask ')]
    assert examples
    for line in examples:
        args = parser.parse_args(shlex.split(line)[1:])
        if getattr(args, 'model', None):
            assert args.model in project_sessions.MODELS
