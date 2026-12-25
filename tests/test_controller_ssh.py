import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from wendy import api_server, controller_ssh, task_auth
from wendy import remote_workspaces as links
from wendy.state import StateManager
from wendy.task_store import TaskStore

CHAT = dict(role='controller', channel_id=123, queue='chat')
SID = 's-0123456789'
URL = '/api/controller/ssh'
CLI = str(Path(__file__).resolve().parents[1] / 'bin' / 'wssh')


@pytest.fixture
async def ssh(tmp_path, monkeypatch):
    store = TaskStore(StateManager(tmp_path / 'state.db'))
    runner = SimpleNamespace(available=True, store=store, channels={'chat':123, 'other':456})
    store.conn.execute('''INSERT INTO project_sessions(id,queue,channel_id,name,workspace,created_at,model)
        VALUES (?, 'chat', 123, 'build', 'build', 1, 'test')''', (SID,))
    store.conn.execute('''INSERT INTO project_sessions(id,queue,channel_id,name,workspace,created_at,model)
        VALUES ('s-1234567890', 'chat', 123, 'another', 'another', 1, 'test')''')
    store.conn.commit()
    grant = dict(remote='laptop', project=SID, network='direct', endpoint='profile-' + SID, enrolled=True)
    grants = [grant]
    private = tmp_path / 'private'
    private.mkdir()
    monkeypatch.setattr(links, 'private_root', lambda: private)
    monkeypatch.setattr(links, 'grants', lambda q, c: grants if (q, c) == ('chat', 123) else [])
    monkeypatch.setattr(os, 'chown', lambda *args: None, raising=False)
    execute = AsyncMock(return_value=(0, 'ok'))
    monkeypatch.setattr(controller_ssh, 'execute', execute)
    tokens = []

    def issue(**scope):
        token = task_auth.issue(**dict(CHAT, **scope))
        tokens.append(token)
        return token

    token = issue()
    async with TestClient(TestServer(api_server.create_app(task_runner=runner))) as client:
        async def call(*args, auth=token, data=b''):
            return await client.post(URL, data=json.dumps(args).encode() + b'\n' + data,
                                     headers={'Authorization':'Bearer ' + auth})

        async def cli(*args):
            env = dict(os.environ, WENDY_API_TOKEN=token, WENDY_PROXY_PORT=str(client.port))
            return await asyncio.to_thread(subprocess.run, [sys.executable, CLI, *args],
                                           env=env, capture_output=True, timeout=15)

        yield SimpleNamespace(private=private, call=call, grant=grant, grants=grants, execute=execute,
                              cli=cli, issue=issue, token=token)
    for issued in tokens:
        task_auth.revoke(issued)
    assert not list(private.iterdir())


async def test_controller_cli(ssh, tmp_path):
    listed = await ssh.cli('list')
    assert listed.returncode == 0 and listed.stdout.strip() == f'laptop  {SID}  build'.encode()
    assert b'profile-' not in listed.stdout
    data = bytes(range(256)) * 800
    source, dest = tmp_path / 'release.zip', tmp_path / 'copy.zip'
    source.write_bytes(data)

    async def connector(argv):
        assert str(tmp_path) not in str(argv)
        assert '--read-only' in argv and '1000:1000' in argv
        assert 'volume-subpath=profile-' + SID in str(argv)
        if '/usr/bin/ssh' in argv:
            assert argv[-2:] == ['wendy-remote', "echo 'ok'; exit 7"]
            return 7, 'nonzero'
        assert '/usr/bin/scp' in argv and '-s' in argv
        payload = next(ssh.private.iterdir()) / 'payload'
        remote = 'wendy-remote:package file.zip'
        local = '/run/wendy-link/payload'
        if argv[-1] == remote:
            assert argv[-2] == local and payload.read_bytes() == data
            assert argv[argv.index('--ulimit') - 1].endswith(',readonly')
        else:
            assert argv[-2:] == [remote, local]
            assert not payload.exists()
            payload.write_bytes(data)
        return 0, ''

    ssh.execute.side_effect = connector
    result = await ssh.cli('run', 'laptop', "echo 'ok'; exit 7")
    assert result.returncode == 7 and result.stderr.strip() == b'nonzero'
    upload = await ssh.cli('put', SID, source, 'package file.zip')
    assert upload.returncode == 0, upload.stderr
    download = await ssh.cli('get', 'laptop', 'package file.zip', dest)
    assert download.returncode == 0 and dest.read_bytes() == data, download.stderr
    assert (await ssh.cli('get', 'laptop', 'other.zip', dest)).returncode != 0
    assert ssh.execute.await_count == 3


async def test_only_original_active_controller(ssh):
    for token in ['invalid', ssh.issue(role='worker')]:
        assert (await ssh.call('list', '', '', auth=token)).status == 403
    other = ssh.issue(channel_id=456, queue='other')
    assert (await (await ssh.call('list', '', '', auth=other)).json())['targets'] == []
    assert (await ssh.call('run', SID, 'test', auth=other)).status == 400
    assert (await ssh.call('run', SID, 'test', auth=ssh.issue(channel_id=456))).status == 400
    task_auth.revoke(ssh.token)
    assert (await ssh.call('run', SID, 'test')).status == 403
    ssh.execute.assert_not_awaited()


@pytest.mark.parametrize('change', ['turn', 'registration', 'peer'])
async def test_recheck_after_peer_lookup(ssh, change, monkeypatch):
    async def verify(grant):
        if change == 'turn':
            task_auth.revoke(ssh.token)
        elif change == 'registration':
            ssh.grants.clear()
        else:
            raise ValueError('Tailscale peer identity changed.')

    monkeypatch.setattr(controller_ssh.tailnet, 'verify', verify)
    assert (await ssh.call('put', SID, 'build.zip', data=b'abc')).status in (400, 403)
    ssh.execute.assert_not_awaited()


async def test_no_raw_targets_options_globs_or_large_uploads(ssh, monkeypatch):
    monkeypatch.setattr(controller_ssh, 'MAX_FILE', 10)
    for args in [('run', 'user@laptop', 'cmd'), ('run', '-F /tmp/config', 'cmd'),
                 ('get', SID, '*'), ('get', SID, '\n'), ('run', SID, '\0'),
                 ('put', SID, 'x.zip'), ('other', SID, 'cmd')]:
        assert (await ssh.call(*args, data=b'a'*11)).status == 400
    ssh.grants.append(dict(remote='laptop', project='another', network='direct', endpoint='lab'))
    assert (await ssh.call('run', 'laptop', 'test')).status == 400
    ssh.execute.assert_not_awaited()
    assert (await ssh.call('run', SID, 'test')).status == 200


async def test_tailnet_route(ssh):
    ssh.grant.update(network='host-tailnet', via='jump')
    assert (await ssh.call('run', 'laptop', 'hostname')).status == 200
    argv, = ssh.execute.await_args.args
    assert argv[argv.index('--network') + 1] == 'host'
    assert '/app/deploy/remote/tailnet.conf' in argv
    assert '/routes/jump,dst=/route,readonly' in str(argv)


async def test_connector_caps_output_and_preserves_exit_status():
    code, output = await controller_ssh.execute(
        [sys.executable, '-c', "import sys; sys.stdout.write('x'*512000); sys.exit(7)"])
    assert code == 7
    assert output == 'x' * controller_ssh.MAX_OUTPUT + '\n[output truncated]'
