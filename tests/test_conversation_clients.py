"""Multi-turn stream transport and lifecycle, without calling a real model."""
import asyncio
import os
import sys
import time
from unittest.mock import AsyncMock, Mock

import pytest

from wendy import cli, model_stream, prompt, provider_fallback, state, task_auth
from wendy.conversation_clients import ClientPool
from wendy.environment import configure
from wendy.state import StateManager


@pytest.fixture
async def runtime(tmp_path, monkeypatch):
    script = tmp_path / 'fake_claude.py'
    script.write_text('''import json,sys,os,time
for line in sys.stdin:
    item=json.loads(line)
    assert item['type']=='user' and item['message']['role']=='user'
    assert item['message']['content'].startswith('[Turn deadline:')
    if item['message']['content'].splitlines()[-1]=='crash': sys.exit(1)
    if item['message']['content'].splitlines()[-1]=='hang': time.sleep(120)
    print(json.dumps({'type':'system','subtype':'init','session_id':'saved-session'}),flush=True)
    print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':str(os.getpid())}),flush=True)
''')
    pool = ClientPool()
    saved = StateManager(tmp_path / 'state.db')
    monkeypatch.setattr(cli, 'clients', pool)
    monkeypatch.setattr(state, 'state', saved)
    monkeypatch.setattr(cli, 'CLI_SUBPROCESS_UID', None)
    monkeypatch.setattr(cli, 'WENDY_BASE', tmp_path)
    monkeypatch.setattr(cli, 'channel_dir', lambda _: tmp_path)
    monkeypatch.setattr(cli, 'session_dir', lambda _: tmp_path)
    monkeypatch.setattr(cli, 'find_cli_path', lambda: sys.executable)
    monkeypatch.setattr(cli, 'build_cli_command', lambda *args, **kwargs: [sys.executable, str(script)])
    monkeypatch.setattr(cli, '_resolve_session', lambda *args: ('saved-session', False, False))
    monkeypatch.setattr(cli, '_build_cli_env', lambda *args, **kwargs: dict(os.environ))
    monkeypatch.setattr(cli, 'setup_wendy_scripts', lambda: None)
    monkeypatch.setattr(cli, 'setup_channel_folder', lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, 'save_debug_log', lambda *args: None)
    monkeypatch.setattr(cli, 'trim_stream_log', lambda: None)
    monkeypatch.setattr(model_stream, 'append_to_stream_log', lambda *args: None)
    monkeypatch.setattr(prompt, 'get_journal_listing_for_nudge', lambda *args: '')
    monkeypatch.setattr(prompt, 'get_context_roster_for_nudge', lambda *args: '')
    monkeypatch.setenv('WENDY_PERSISTENT_CLIENTS', '1')
    monkeypatch.setenv('WENDY_CLIENT_IDLE_SECONDS', '600')
    async def turn(text='wake', channel=7):
        await asyncio.wait_for(cli.run_cli(channel, {'name': 'test'}, 'stable rules', nudge_override=text), 10)
    try:
        yield pool, saved, turn
    finally:
        await pool.close()


async def test_two_turns_reuse_process_and_suspend_idle_capability(runtime):
    pool, _, turn = runtime
    await turn()
    first = pool.clients[7]
    assert first.process.returncode is None
    assert task_auth.lookup(first.token) is None
    await turn('another wake')
    assert pool.clients[7] is first
    assert first.process.returncode is None
    assert not first.busy and task_auth.lookup(first.token) is None


async def test_crash_discards_client_without_resetting_session(runtime):
    pool, _, turn = runtime
    await turn()
    first = pool.clients[7]
    with pytest.raises(cli.ClaudeCliError, match='saved session retained'):
        await turn('crash')
    assert 7 not in pool.clients and task_auth.lookup(first.token) is None
    await turn()
    assert pool.clients[7].session_id == 'saved-session'
    assert pool.clients[7].process.pid != first.process.pid


async def test_cold_preference_and_idle_limit_release_only_idle_processes(runtime, monkeypatch):
    pool, saved, turn = runtime
    monkeypatch.setenv('WENDY_WARM_CLIENT_LIMIT', '1')
    await turn(channel=7)
    first = pool.clients[7]
    await turn(channel=8)
    assert 7 not in pool.clients and first.process.returncode is not None
    configure(saved, 8, 'client', 'cold')
    await turn(channel=8)
    assert not pool.clients


async def test_cancellation_releases_channel_for_next_turn(runtime):
    pool, _, turn = runtime
    task = asyncio.create_task(turn('hang'))
    for _ in range(100):
        if 7 in pool.clients:
            break
        await asyncio.sleep(0.01)
    first = pool.clients[7]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert first.process.returncode is not None and 7 not in pool.clients
    await turn()
    assert pool.clients[7].process.pid != first.process.pid


async def test_close_channel_prevents_stale_memory_after_external_turn(runtime):
    pool, _, turn = runtime
    await turn()
    first = pool.clients[7]
    await pool.close_channel(7)
    assert first.process.returncode is not None
    await turn()
    assert pool.clients[7].process.pid != first.process.pid


async def test_default_transport_keeps_capability_until_process_exit(runtime, monkeypatch, tmp_path):
    """An early background result must not end the real conversation turn."""
    pool, _, turn = runtime
    monkeypatch.delenv('WENDY_PERSISTENT_CLIENTS', raising=False)
    script = tmp_path / 'cold_claude.py'
    script.write_text('''import json,sys,time
sys.stdin.read()
print(json.dumps({'type':'result','subtype':'success','num_turns':0}),flush=True)
time.sleep(0.05)
print(json.dumps({'type':'assistant','message':{'content':'real turn'}}),flush=True)
print(json.dumps({'type':'result','subtype':'success','num_turns':1}),flush=True)
''')
    monkeypatch.setattr(cli, 'build_cli_command', lambda *args, **kwargs: [sys.executable, str(script)])
    original = cli._stream_cli_output
    tokens = []

    async def inspect(*args, **kwargs):
        token = kwargs['controller_token']
        tokens.append(token)
        assert task_auth.lookup(token)['role'] == 'controller'
        events, usage = await original(*args, **kwargs)
        assert task_auth.lookup(token)['role'] == 'controller'
        assert [event['type'] for event in events] == ['result', 'assistant', 'result']
        assert events[-1]['num_turns'] == 1
        return events, usage

    monkeypatch.setattr(cli, '_stream_cli_output', inspect)
    await turn()
    await turn()
    assert len(set(tokens)) == 2 and not pool.clients
    assert all(task_auth.lookup(token) is None for token in tokens)


@pytest.mark.parametrize('exit_code', [0, 1])
async def test_cold_session_quota_error_routes_to_chatgpt(runtime, monkeypatch, tmp_path, exit_code):
    _, saved, _ = runtime
    monkeypatch.setenv('WENDY_PERSISTENT_CLIENTS', '0')
    monkeypatch.setenv('WENDY_CHATGPT_FALLBACK', '1')
    script = tmp_path / 'limited_claude.py'
    script.write_text('''import json,sys
sys.stdin.read()
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,
                  'result': "You've hit your session limit \\u00b7 resets 7am (UTC)",
                  'api_error_status': 429}))
sys.exit(int(sys.argv[1]))
''')
    command = Mock(return_value=[sys.executable, str(script), str(exit_code), '--resume', 'saved-session'])
    monkeypatch.setattr(cli, 'build_cli_command', command)
    debug = Mock(return_value=None)
    monkeypatch.setattr(cli, 'get_recent_cli_error', debug)
    luna = AsyncMock()
    monkeypatch.setattr(provider_fallback, 'run_chatgpt', luna)

    await provider_fallback.run_with_fallback(cli.run_cli, channel_id=7, channel_config={'name': 'test'},
                                              system_prompt='stable rules', nudge_override='wake')

    command.assert_called_once()
    debug.assert_not_called()
    luna.assert_awaited_once()
    assert provider_fallback.blocked(saved)


@pytest.mark.parametrize("message", ["You've hit your 5-hour limit · resets 6:40pm (UTC)", "Quota exhausted"])
async def test_structured_quota_switches_on_same_turn(runtime, monkeypatch, message):
    _, saved, _ = runtime
    monkeypatch.setenv('WENDY_PERSISTENT_CLIENTS', '0')
    monkeypatch.setenv('WENDY_CHATGPT_FALLBACK', '1')
    reset = int(time.time()) + 3600
    events = [
        {'type': 'rate_limit_event', 'rate_limit_info': {
            'rateLimitType': 'five_hour', 'status': 'rejected', 'resetsAt': reset}},
        {'type': 'assistant', 'error': 'rate_limit'},
        {'type': 'result', 'subtype': 'success', 'is_error': True, 'api_error_status': 429,
         'api_error_type': 'rate_limit_error', 'result': message},
    ]
    monkeypatch.setattr(cli, '_stream_cli_output', AsyncMock(return_value=(events, {})))
    sol, color = AsyncMock(), AsyncMock()
    monkeypatch.setattr(provider_fallback, 'run_chatgpt', sol)
    await provider_fallback.run_with_fallback(cli.run_cli, channel_id=7, channel_config={'name': 'test'},
                                              system_prompt='stable rules', nudge_override='wake', on_provider=color)
    sol.assert_awaited_once()
    assert [call.args[0] for call in color.await_args_list] == ['claude', 'chatgpt']
    assert provider_fallback.snapshot(saved)['blocked_until'] == reset + 60


def test_only_current_rejected_subscription_windows_count():
    info = {'rateLimitType': 'five_hour', 'status': 'rejected', 'resetsAt': int(time.time()) + 3600}
    event = {'type': 'rate_limit_event', 'rate_limit_info': info}
    result = {'type': 'result', 'api_error_status': 429}
    for override in ({'status': 'allowed_warning'}, {'status': 'allowed'}, {'rateLimitType': 'other'},
                     {'resetsAt': 0}, {'resetsAt': 1900000000000}, {'resetsAt': None}):
        latest = {**event, 'rate_limit_info': {**info, **override}}
        assert model_stream.rejected_quota_reset([event, latest, result], result) is None
    assert model_stream.rejected_quota_reset([event, {'type': 'result'}, result], result) is None
    assert model_stream.rejected_quota_reset([event], {'api_error_status': 503}) is None


async def test_preference_error_does_not_strand_client_lock(runtime, monkeypatch):
    import wendy.environment
    pool, _, turn = runtime
    with monkeypatch.context() as patch:
        patch.setattr(wendy.environment, 'preferences', Mock(side_effect=OSError('temporary failure')))
        await turn()
    assert 7 not in pool.clients and not pool.locks[7].locked()
    await turn()
