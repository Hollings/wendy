import asyncio
import base64
import json
import re
import runpy
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from wendy import discord_ssh, remote_enrollment, remote_workspaces, ssh_pairing, tailnet
from wendy.state import StateManager
from wendy.task_store import TaskStore
from wendy.tasks import TaskRunner

CHAT = dict(role='controller', queue='chat', channel_id=123)
KEY = base64.b64encode(remote_enrollment._PREFIX + bytes(range(32))).decode()
BODY = dict(command='connect', session='build', alias='pc', setup=1, platform='windows')
PROJECT = 's-0123456789'
ORIGINAL = 's-aaaaaaaaaa'


def test_manual_login_is_explicit():
    key = f'ssh-ed25519 {KEY} system@MUSIC-PC'
    with pytest.raises(ValueError, match='comments'):
        remote_enrollment.details(key)
    for text in [f'Alice@MUSIC-PC {key}', f'{key}\nAlice@music-pc', f'Alice@music-pc\n{key}']:
        assert remote_enrollment.details(text) == ('Alice', 'music-pc', 22, KEY)
    with pytest.raises(ValueError, match='Multiple'):
        remote_enrollment.details('user@example.org Alice@other ' + key)
    with pytest.raises(ValueError, match='exactly one'):
        remote_enrollment.details('Alice@music-pc ' + key + '\n' + key)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    state = StateManager(tmp_path / 'state.db')
    runner = TaskRunner(store=TaskStore(state), beads=Mock(), runtime=Mock())
    runner.available = True
    runner.channels = {'chat': 123}
    conn = runner.store.conn
    for sid, name in [(PROJECT, 'build'), (ORIGINAL, 'existing')]:
        conn.execute('''INSERT INTO project_sessions(id,queue,channel_id,name,workspace,created_at,model)
                        VALUES(?, 'chat', 123, ?, ?, ?, 'test')''', (sid, name, name, time.time()))
    conn.execute("INSERT INTO message_history(message_id,channel_id,author_id,content,timestamp) VALUES(1,123,77,'help',?)",
                 (time.time(),))
    conn.commit()
    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    monkeypatch.setattr(remote_workspaces, 'policy', lambda: dict(routes=[dict(queue='chat', channel_id='123',
                        name='tailnet', network='host-tailnet', scope='peers', owners=['77'])]))
    monkeypatch.setattr(tailnet, 'resolve_peer', AsyncMock(return_value=dict(id='abc', address='100.64.0.3')))
    monkeypatch.setattr(remote_workspaces, 'verify_login', AsyncMock())

    async def prepare_profile(path, sid, record):
        path.mkdir()
        (path / 'identity.pub').write_text(f'ssh-ed25519 {KEY} wendy-{sid}')
        (path / 'registration.json').write_text(json.dumps(record))

    monkeypatch.setattr(remote_enrollment, 'prepare_profile', prepare_profile)
    runner.ssh_pairing = ssh_pairing.Pairing(runner, AsyncMock(), Mock())
    return runner.ssh_pairing


async def invite(pair, **opts):
    response = await pair.runner.command(CHAT, dict(BODY, **opts))
    assert list(response) == ['instruction']
    dm = pair.deliver.call_args.kwargs['setup']
    token, = re.findall(r"'([a-f0-9]{64})'", dm)[-1:]
    assert token not in str(response) and token in pair.invites
    return token


async def stage(pair, **opts):
    token = await invite(pair, **opts)
    receipt, _ = (await pair.prepare(token, 'DevUser', 'MUSIC-PC', 'ssh-ed25519', KEY)).splitlines()
    return receipt


async def test_pairing_end_to_end(setup, tmp_path):
    pair = setup
    async with TestClient(TestServer(pair.application())) as client:
        for path in ('setup.sh', 'setup.ps1'):
            reply = await client.get('/' + path)
            assert await reply.read() == ssh_pairing.script(path)
        assert (await client.post('/api/tasks')).status == 404
        token = await invite(pair)
        data = f'{token}\nDevUser\nMUSIC-PC\nssh-ed25519\n{KEY}\n'
        r = await client.post('/prepare', data=data)
        receipt, public = (await r.text()).splitlines()
        assert public == f'ssh-ed25519 {KEY} wendy-{PROJECT}'
        assert 'ERROR' in await (await client.post('/prepare', data=data)).text()
        assert not remote_workspaces.available('chat', 123)
        assert 'ERROR' in await (await client.post('/finish', data=token)).text()
        for _ in range(2):
            assert 'OK' == await (await client.post('/finish', data=receipt)).text()
        rec = json.loads((tmp_path / ('profile-' + PROJECT) / 'registration.json').read_text())
        assert (rec['user'], rec['hostname'], rec['via']) == ('DevUser', 'music-pc', 'tailnet')
        remote_workspaces.verify_login.assert_awaited_once()
        assert remote_workspaces.available('chat', 123) == [dict(remote='pc', project=PROJECT)]
        pair.notify.assert_called_once()
        assert not list(tmp_path.glob('pair-*'))


async def test_new_login_needs_no_task(setup, tmp_path, monkeypatch):
    from wendy import controller_ssh, project_sessions
    monkeypatch.setattr('wendy.paths.channel_dir', lambda queue: tmp_path)
    conn = setup.runner.store.conn
    receipt = await stage(setup, session='home-pc')
    assert not project_sessions.find(conn, 'chat', 123, 'home-pc')
    assert await setup.finish(receipt) == 'OK'
    session = project_sessions.lookup(conn, 'chat', 123, 'home-pc')
    assert controller_ssh.resolve(setup.runner, CHAT, 'pc')['project'] == session['id']
    assert not conn.execute('SELECT * FROM agent_tasks').fetchall()
    assert not conn.execute('SELECT * FROM project_jobs').fetchall()


async def test_new_login_cannot_replace_a_later_project(setup, tmp_path, monkeypatch):
    monkeypatch.setattr('wendy.paths.channel_dir', lambda queue: tmp_path)
    receipt = await stage(setup, session='home-pc')
    setup.runner.store.conn.execute("UPDATE project_sessions SET name='home-pc' WHERE name='build'")
    with pytest.raises(ValueError, match='changed'):
        await setup.finish(receipt)
    assert not remote_workspaces.available('chat', 123)


async def test_public_setup_and_cli(setup, tmp_path):
    cli = runpy.run_path(str(Path(__file__).parents[1] / 'bin' / 'wtask'))
    args = vars(cli['parser']().parse_args(
        'connect build pc --setup 1 --platform unix --host build.example.org --port 2222'.split()))
    result = await setup.runner.command(CHAT, args)
    assert 'DM' in cli['format_response']('connect', result)
    token, = setup.invites
    code = setup.deliver.call_args.kwargs['setup']
    assert 'setup.sh' in code and 'build.example.org' not in code
    receipt, _ = (await setup.prepare(token, 'Build', 'local', 'ssh-ed25519', KEY)).splitlines()
    assert await setup.finish(receipt) == 'OK'
    rec = json.loads((tmp_path / ('profile-' + PROJECT) / 'registration.json').read_text())
    assert (rec['hostname'], rec['port'], rec['via']) == ('build.example.org', 2222, None)
    tailnet.resolve_peer.assert_not_called()


@pytest.mark.parametrize('username,via', [('DevUser', 'native'), ('devuser', 'tailnet')])
async def test_explicit_native_route_is_exact(setup, monkeypatch, username, via):
    policy = remote_workspaces.policy()
    policy['routes'].append(dict(queue='chat', channel_id='123', name='native', network='direct',
                                 automatic=True, owners=['77'], destinations=['DevUser@100.64.0.3:22']))
    monkeypatch.setattr(remote_workspaces, 'policy', lambda: policy)
    token = await invite(setup)
    result = await setup.prepare(token, username, '100.64.0.3', 'ssh-ed25519', KEY)
    receipt = result.splitlines()[0]
    assert setup.staged[receipt][1]['via'] == via
    if via == 'native':
        tailnet.resolve_peer.assert_not_called()
    policy['routes'].clear()
    with pytest.raises(ValueError, match='revoked'):
        await setup.finish(receipt)


@pytest.mark.parametrize('cause', ['expired', 'unreachable', 'removed', 'revoked', 'changed', 'occupied'])
async def test_failure_never_publishes_a_staged_key(setup, tmp_path, monkeypatch, cause):
    receipt = await stage(setup)
    conn = setup.runner.store.conn
    if cause == 'expired':
        setup.discard(receipt)
    if cause == 'unreachable':
        remote_workspaces.verify_login.side_effect = ValueError('unreachable')
    if cause == 'removed':
        conn.execute('DELETE FROM message_history')
    if cause == 'revoked':
        monkeypatch.setattr(remote_workspaces, 'policy', lambda: {})
    if cause == 'changed':
        tailnet.resolve_peer.return_value = dict(id='other', address='100.64.0.3')
    if cause == 'occupied':
        conn.execute("UPDATE project_sessions SET remote='something-else'")
    with pytest.raises(ValueError):
        await setup.finish(receipt)
    assert not list(tmp_path.glob('profile-*')) and not list(tmp_path.glob('pair-*'))
    setup.notify.assert_not_called()


async def test_only_eligible_owners_and_valid_fields(setup):
    for bad in [dict(setup=12), dict(host='foo\nProxyCommand'), dict(via='other'), dict(port=0),
                dict(platform='ps'), dict(reuse='other'), dict(message=1)]:
        with pytest.raises(ValueError):
            await setup.runner.command(CHAT, dict(BODY, **bad))
    setup.deliver.assert_not_called()
    with pytest.raises(ValueError):
        await setup.runner.command(dict(CHAT, channel_id=111), BODY)
    token = await invite(setup)
    with pytest.raises(ValueError):
        await setup.prepare(token, 'user\nProxyCommand', 'server', 'ssh-ed25519', KEY)
    assert not setup.staged
    with pytest.raises(ValueError):
        await invite(setup)
    setup.cooldowns.clear()
    setup.deliver.side_effect = ValueError('DM blocked')
    with pytest.raises(ValueError, match='DM blocked'):
        await invite(setup)
    assert not setup.invites


async def test_parallel_finish_one_probe(setup):
    receipt = await stage(setup)
    async def slow(*args):
        await asyncio.sleep(.02)
    remote_workspaces.verify_login.side_effect = slow
    results = await asyncio.gather(setup.finish(receipt), setup.finish(receipt), return_exceptions=True)
    assert results[0] == 'OK' and isinstance(results[1], ValueError)
    remote_workspaces.verify_login.assert_awaited_once()
    setup.notify.assert_called_once()


def event(owner):
    return SimpleNamespace(guild_id=None, user=SimpleNamespace(id=owner, bot=False),
                           response=AsyncMock(), edit_original_response=AsyncMock())


@pytest.fixture
async def private_delivery(setup, monkeypatch):
    owner = SimpleNamespace(bot=False, send=AsyncMock())
    channel = SimpleNamespace(guild=SimpleNamespace(get_member=lambda uid: owner),
                              permissions_for=lambda obj: SimpleNamespace(view_channel=True))
    bot = SimpleNamespace(runtime=SimpleNamespace(task_runner=setup.runner, synthetic=Mock(), trigger=Mock()),
                          get_channel=lambda cid: channel, whitelist_channels={123})
    monkeypatch.setenv('WENDY_PAIRING_SOCKET', 'unused')
    monkeypatch.setattr(ssh_pairing.Pairing, 'start', AsyncMock())
    await discord_ssh.install(bot)
    return bot, owner


@pytest.mark.parametrize('platform', ['windows', 'unix'])
async def test_mobile_setup_message_contains_only_command(setup, private_delivery, platform):
    _, owner = private_delivery
    response = await setup.runner.command(CHAT, dict(BODY, platform=platform))
    token, = setup.runner.ssh_pairing.invites
    instructions, command = owner.send.await_args_list
    assert 'next message' in instructions.args[0]
    assert 'directly for administration' in instructions.args[0]
    assert token not in instructions.args[0] and token not in str(response)
    assert command.args == (ssh_pairing.setup_command(platform, token),)
    assert command.kwargs['silent'] and command.kwargs['suppress_embeds']


async def test_second_dm_failure_invalidates_setup(setup, private_delivery):
    _, owner = private_delivery
    owner.send.side_effect = [Mock(), TimeoutError()]
    with pytest.raises(ValueError, match='timed out'):
        await setup.runner.command(CHAT, BODY)
    assert not setup.runner.ssh_pairing.invites


@pytest.mark.parametrize('choice', ['yes', 'no', 'expire', 'revoked'])
async def test_private_buttons(setup, tmp_path, private_delivery, choice):
    bot, owner = private_delivery
    source = tmp_path / ('profile-' + ORIGINAL)
    source.mkdir()
    record = dict(queue='chat', channel_id='123', owner='77', alias='original', via=None,
                  user='Build', hostname='build.example.org', port=22, host_key=KEY)
    (source / 'registration.json').write_text(json.dumps(record))
    response = await setup.runner.command(CHAT, dict(command='connect', session='build', alias='pc', reuse='existing'))
    owner.send.assert_awaited_once()
    assert 'approval' not in response and KEY not in str(response)
    assert 'Build@build.example.org' in owner.send.call_args.args[0]
    view = owner.send.call_args.kwargs['view']
    assert not await view.interaction_check(event(88))
    assert await view.interaction_check(event(77))
    dest = tmp_path / ('profile-' + PROJECT)
    if choice == 'expire':
        await view.on_timeout()
    else:
        if choice == 'revoked':
            (source / 'registration.json').unlink()
        await view.children[int(choice == 'no')].callback(event(77))
    assert dest.exists() == (choice == 'yes')
    assert not setup.runner._ssh_requests.pending
    if choice == 'yes':
        assert json.loads((dest / 'registration.json').read_text())['source'] == ORIGINAL
        assert not (dest / 'identity').exists()
        bot.runtime.trigger.assert_called_once_with(123)
    if choice in ('no', 'yes'):
        await view.children[0].callback(event(77))
        bot.runtime.trigger.assert_called_once()
