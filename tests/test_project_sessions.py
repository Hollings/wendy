import asyncio
import base64
import json
import runpy
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wendy import project_sessions as projects
from wendy import provider_fallback, remote_enrollment, remote_workspaces, tailnet
from wendy.notifications import _report
from wendy.state import StateManager
from wendy.task_store import TaskStore
from wendy.tasks import TaskRunner

CHAT = dict(role='controller', queue='coding', channel_id=123, session_id='chat')
THREAD = dict(CHAT, channel_id=124)


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setenv('WENDY_CHATGPT_FALLBACK', '1')
    monkeypatch.setenv('WENDY_TASK_MODEL_LIMITS', '{}')
    monkeypatch.setattr('wendy.tasks.channel_dir', lambda _: tmp_path)
    state = StateManager(tmp_path / 'state.db')
    bd = AsyncMock()
    ids = iter(range(1, 100))

    async def issues(queue, command, *args):
        return [] if command == 'list' else {'id': f'bd-{next(ids)}'}

    bd.json.side_effect = issues
    r = TaskRunner(store=TaskStore(state), beads=bd, runtime=AsyncMock())
    r.channels = {'coding': 123}
    r.available = True
    return r


async def new(r, description='Add remapping', **params):
    return await r.command(CHAT, dict(command='new', description=description, **params))


def launch(r, task):
    a = r.store.reserve(task['key'])
    r.store.begin_launch(a['id'])
    r.store.launched(task['key'], 12345, 'identity', 'mock.log')
    return dict(role='worker', task_key=task['key'], attempt_id=a['id'], project_driver=True)


async def finish(r, worker, *, interrupted=False, **extras):
    report = dict(outcome='succeeded', summary='Updated', verification=['Save tests (exit 0)'],
                  memory='Use V1 for old saves. PRIVATE')
    report.update(extras)
    await r.command(worker, dict(command='finish', report=report))
    r._finish_report(r.store.get(worker['task_key']), r.store.attempt(worker['attempt_id']), 0,
                     interrupted=interrupted)
    row = r.store.conn.execute("SELECT title,payload FROM notifications ORDER BY rowid DESC LIMIT 1").fetchone()
    return SimpleNamespace(title=row['title'], payload=json.loads(row['payload']))


@pytest.mark.asyncio
async def test_build_only_then_installed_and_accepted(runner):
    t = (await new(runner, name='build-test'))['task']
    worker = launch(runner, t)
    record = dict(command='record', task_id=t['bd_id'],stage='installed',version='fix5',
                  artifact='build/app.zip',sha256='A'*64,revision='abc123')
    with pytest.raises(ValueError):
        await runner.command(worker,record)
    with pytest.raises(ValueError,match='successful'):
        await runner.command(CHAT,record)
    notice = await finish(runner,worker,validation='build-only',summary='A'*2200)
    assert not notice.payload['verified'] and 'Runtime test pending' in _report(notice)
    initial = runner.store.attempt(worker['attempt_id'])['report']
    with pytest.raises(ValueError,match='Unknown task'):
        await runner.command(THREAD,record)
    with pytest.raises(ValueError,match='SHA256'):
        await runner.command(CHAT,dict(record,sha256='bad'))
    first = await runner.command(CHAT,record)
    assert await runner.command(CHAT,record)==first
    await runner.command(CHAT,dict(record,stage='accepted',note='Confirmed on device'))
    assert runner.store.attempt(worker['attempt_id'])['report']==initial
    info = await runner.command(CHAT,dict(command='show',task_id=t['bd_id']))
    assert [d['stage'] for d in info['deliverables']]==['accepted','installed']
    text = runpy.run_path('bin/wtask')['task_detail'](info,False)
    assert 'Accepted fix5' in text and 'Runtime test pending' in text and 'PRIVATE' not in text
    latest = await runner.command(CHAT,dict(command='latest',session='build-test'))
    assert latest['deliverable']['stage']=='accepted'
    next_job = await runner.command(CHAT,dict(command='send',session='build-test',description='Follow up'))
    context = projects.worker_history(runner.store.conn,next_job['task']['key'])
    assert context['history'][0]['deliverable']['sha256']=='a'*64


@pytest.mark.asyncio
async def test_shared_followup_suggests_scoped_session_and_safe_progress(runner,monkeypatch,tmp_path):
    from wendy import worker_runtime
    job = await new(runner, name='mygame-tools')
    await finish(runner,launch(runner,job['task']))
    result = await runner.command(CHAT,dict(command='start',title='My Game bug',description='rebuild'))
    assert 'mygame-tools' in result['suggestion'] and not result['session']
    t = result['task']
    worker = launch(runner,t)
    monkeypatch.setattr(worker_runtime,'WENDY_BASE',tmp_path)
    root = tmp_path/'orchestrator_logs'
    root.mkdir()
    path = root/f"agent_{t['bd_id']}_{worker['attempt_id']}.log"
    blocks = [dict(type='tool_use',name='Bash',id='test',input=dict(command='npm run build --token PRIVATE')),
              dict(type='tool_result',tool_use_id='test',content='PRIVATE')]
    path.write_text('bad line\n'+''.join(json.dumps(dict(type='assistant',message=dict(content=[b])))+'\n' for b in blocks)+'{')
    with runner.store.conn as conn:
        conn.execute('UPDATE agent_attempts SET log_path=? WHERE id=?',(str(path),worker['attempt_id']))
    info = await runner.command(CHAT,dict(command='show',task_id=t['bd_id']))
    assert info['activity']=='Bash · build (returned)' and info['activity_at']
    assert 'PRIVATE' not in info['activity']
    assert worker_runtime.task_activity(t,dict(id='x',log_path=str(path)))=={}
    with pytest.raises(ValueError,match='Unknown task'):
        await runner.command(THREAD,dict(command='show',task_id=t['bd_id']))
    notice = await finish(runner,worker,validation='build-only',remaining=['Smoke test'],summary='x'*2000)
    assert 'Smoke test' in _report(notice) and 'mygame-tools' in _report(notice)
    assert len(_report(notice))<1000


@pytest.mark.asyncio
async def test_resume_project_across_restart_and_report_trust(runner, monkeypatch):
    monkeypatch.setattr(runner.store.state, 'get_recent_messages', lambda *a, **kw: pytest.fail('chat copied'))
    job = await new(runner, name='ds-modding')
    t = job['task']
    assert t['context'] == '[]' and t['model'] == projects.ASTRA
    worker = launch(runner, t)
    queued = await runner.command(CHAT, dict(command='send', session='DS-Modding', description='Add profiles'))
    assert not runner.store.reserve(queued['task']['key'])
    artifact = Path(t['workspace']) / 'output.zip'
    artifact.parent.mkdir(parents=True)
    artifact.touch()
    notice = await finish(runner, worker, artifacts=[str(artifact)])
    assert notice.payload['verified']
    assert 'Trust this result' in _report(notice) and 'PRIVATE' not in _report(notice)
    assert 'output.zip' in _report(notice)
    store = TaskStore(StateManager(runner.store.state.db_path))
    data = projects.worker_history(store.conn, queued['task']['key'])
    assert 'PRIVATE' in data['history'][0]['decisions']
    assert store.reserve(queued['task']['key'])
    latest = await runner.command(CHAT, dict(command='latest', session=job['session']['id']))
    assert 'PRIVATE' not in str(latest)
    assert latest['result']['bd_id'] == t['bd_id'] and latest['active']
    with pytest.raises(ValueError, match='send'):
        await runner.command(CHAT, dict(command='retry', task_id=t['bd_id']))


@pytest.mark.asyncio
async def test_search_recent_pages_and_anonymous_followup(runner, monkeypatch):
    first = await new(runner, 'Migrate controller bindings')
    for n in range(10):
        await new(runner, f'Job {n}', name='ds-modding' if n == 3 else None)
    body = dict(command='sessions')
    page = await runner.command(CHAT, body)
    assert len(page['sessions']) == 8 and page['more']
    assert page['sessions'][0]['title'] == 'Job 9'
    second = await runner.command(CHAT, dict(body, page=2))
    assert len(second['sessions']) == 3 and not second['more']
    assert not {s['id'] for s in page['sessions']}.intersection(s['id'] for s in second['sessions'])
    await runner.command(CHAT, dict(command='send', session=first['session']['id'], description='Add a profile'))
    recent = (await runner.command(CHAT, body))['sessions']
    assert recent[0]['id'] == first['session']['id']
    assert (await runner.command(CHAT, dict(body, query='CONTROLLER')))['sessions'] == recent[:1]
    assert len((await runner.command(CHAT, dict(body, named=True)))['sessions']) == 1
    assert (await runner.command(CHAT, dict(body, query='DS modding')))['sessions'][0]['name'] == 'ds-modding'
    assert not (await runner.command(THREAD, body))['sessions']
    with pytest.raises(ValueError):
        await runner.command(CHAT, dict(body, page=0))
    monkeypatch.setattr(runner.store.state, 'get_recent_messages', lambda *a, **kw: [{'content': 'DS modding!'}])
    assert 'ds-modding' in projects.suggestions(runner.store, 'coding', 123)
    assert not projects.suggestions(runner.store, 'coding', 124)


@pytest.mark.asyncio
async def test_submit_once_and_isolate_sessions(runner):
    request_id = str(uuid.uuid4())
    first, repeat = await asyncio.gather(*(new(runner, name='one', request_id=request_id, directory='project')
                                           for _ in range(2)))
    assert first['task']['key'] == repeat['task']['key'] and repeat['reused']
    for kwargs in (dict(name='one'), dict(directory='project'), dict(directory='project/lib'),
                   dict(directory='../elsewhere'), dict(directory='.beads')):
        with pytest.raises(ValueError):
            await new(runner, **kwargs)
    with pytest.raises(ValueError):
        await runner.command(THREAD, dict(command='send', session='one', description='A'))
    with pytest.raises(ValueError):
        await runner.command(THREAD, dict(command='result', task_id=first['task']['bd_id']))
    with pytest.raises(ValueError):
        await runner.command(THREAD, dict(command='new', directory='project', description='A'))
    with pytest.raises(ValueError):
        await runner.command(launch(runner, first['task']), dict(command='sessions'))


@pytest.mark.asyncio
@pytest.mark.parametrize('model', ['astra', 'opus'])
async def test_checks_artifacts_and_corrections_are_required(runner, tmp_path, model):
    t = (await new(runner, model=model))['task']
    worker = launch(runner, t)
    for checks in ([], [''], [42], 'passed'):
        with pytest.raises(ValueError, match='successful check'):
            await finish(runner, worker, verification=checks, verified=True)
    with pytest.raises(ValueError, match='successful check'):
        await finish(runner, dict(worker, project_driver=False))
    for file in (tmp_path/'state.db', Path(t['workspace'])/'missing'):
        with pytest.raises(ValueError, match='[Aa]rtifact'):
            await finish(runner, worker, artifacts=[str(file)])
    message = await runner.command(CHAT, dict(command='tell', task_id=t['bd_id'], text='use v2'))
    with pytest.raises(ValueError, match='outstanding'):
        await finish(runner, worker)
    assert (await runner.command(worker, {'command': 'inbox'}))['messages'][0]['text'] == 'use v2'
    await runner.command(worker, dict(command='ack', message_id=message['message_id']))
    notice = await finish(runner, worker, summary='x'*2000, remaining=['Device check pending'])
    assert 'Device check pending' in _report(notice) and not notice.payload['verified']
    assert 'Trust this result' not in _report(notice)
    assert len(notice.payload['summary']) < 680


@pytest.mark.asyncio
async def test_question_recovery_and_interrupted_report(runner):
    t = (await new(runner, name='ds'))['task']
    worker = launch(runner, t)
    await finish(runner, worker, outcome='needs_input', summary='Which format?', verification=[])
    next_job = await runner.command(CHAT, dict(command='send', session='ds', description='Also do this'))
    assert next_job['waiting_on'] == {'bd_id': t['bd_id'], 'phase': 'needs_input'}
    assert not runner.store.reserve(next_job['task']['key'])
    await runner.command(CHAT, dict(command='resume', task_id=t['bd_id']))
    resumed = launch(runner, t)
    assert 'Which format?' in runner.store.attempt(resumed['attempt_id'])['checkpoint']
    notice = await finish(runner, resumed, interrupted=True)
    assert not notice.payload['verified']


@pytest.mark.asyncio
async def test_parallel_projects_overlap_while_each_project_stays_in_order(runner):
    alpha = (await new(runner, name='alpha', parallel=True))['task']
    beta = (await new(runner, name='beta', parallel=True))['task']
    follow = (await runner.command(CHAT, dict(command='send', session='alpha', description='Next',
                                              parallel=True)))['task']
    solo = (await new(runner, name='gamma'))['task']
    assert alpha['parallel'] and follow['parallel'] and not solo['parallel']
    worker = launch(runner, alpha)
    launch(runner, beta)
    # The same project never has two workers; that wait does not hold the channel.
    assert not runner.store.reserve(follow['key'])
    assert not runner.store.awaits_workspace(follow['key'])
    assert not runner.store.reserve(solo['key'])
    assert runner.store.awaits_workspace(solo['key'])
    await finish(runner, worker, outcome='failed', verification=[])
    second = launch(runner, follow)
    # Retrying the earlier request must wait for the later one now running in its project.
    await runner.command(CHAT, dict(command='retry', task_id=alpha['bd_id']))
    assert not runner.store.reserve(alpha['key'])
    await finish(runner, second)
    assert runner.store.reserve(alpha['key'])
    assert runner.store.get(beta['key'])['phase'] == 'running'


def test_parallel_flag_on_every_submit_command_and_in_listings():
    cli = runpy.run_path('bin/wtask')
    parser = cli['parser']()
    assert parser.parse_args(['new', 'game', '--parallel', 'Do work']).parallel
    assert parser.parse_args(['new', '--parallel', 'Do work']).name is None
    assert parser.parse_args(['send', 'game', '--parallel', 'More work']).parallel
    assert parser.parse_args(['start', 'Title', '-d', 'Work', '--parallel']).parallel
    for command in (['new', 'Do work'], ['send', 'game', 'More'], ['start', 'Title', '-d', 'Work']):
        assert parser.parse_args(command).parallel is False
    task = dict(phase='queued', bd_id='bd-1', model='haiku', title='Work', parallel=1)
    assert '[parallel]' in cli['task_line'](task)
    assert '[parallel]' not in cli['task_line'](dict(task, parallel=0))


@pytest.mark.asyncio
async def test_claude_block_does_not_block_astra(runner):
    t = (await new(runner))['task']
    runner.store.state.memory_set(provider_fallback._KEY, {'blocked_until': time.time()+600})
    runner.beads.ready.return_value = [{'id': t['bd_id']}]
    runner.runtime.launch.return_value = SimpleNamespace(process=SimpleNamespace(pid=12345), log_path='test.log')
    await runner._schedule()
    runner.runtime.launch.assert_awaited_once()
    assert runner.store.get(t['key'])['phase'] == 'running'


@pytest.mark.parametrize('name,model', projects.MODELS.items())
async def test_every_configured_model_is_a_project(runner, name, model, monkeypatch):
    monkeypatch.setenv('WENDY_MODEL_OVERRIDE', 'haiku')
    if not projects.is_chatgpt(model):
        monkeypatch.setenv('WENDY_CHATGPT_FALLBACK', '0')
    parser = runpy.run_path('bin/wtask')['parser']()
    request = parser.parse_args(['new', 'session', '--model', name, 'Compile'])
    created = await runner.command(CHAT, vars(request))
    assert created['task']['model'] == model
    assert created['task']['context'] == '[]'
    follow = await runner.command(CHAT, dict(command='send', session='session', description='Check it'))
    assert follow['task']['model'] == model
    assert follow['session']['workspace'] == created['session']['workspace']
    assert projects.for_task(runner.store.conn, follow['task']['key'])['requested_model'] == model


async def test_global_override_keeps_preferences_and_running_work(runner, tmp_path, monkeypatch):
    runner.channels['chat'] = 456
    other = dict(CHAT, queue='chat', channel_id=456)
    running = (await new(runner, name='first', model='sol'))['task']
    worker = launch(runner, running)
    pending = await new(runner, name='second')
    shared = await runner.command(CHAT, dict(command='start', title='Shared', description='Run', model='haiku'))
    request = dict(command='new', name='third', model='sol', description='Run', request_id=str(uuid.uuid4()))
    third = await runner.command(other, request)
    assert await runner.set_project_target('opus') == 2
    assert runner.store.get(running['key'])['model'] == projects.SOL
    assert runner.store.get(shared['task']['key'])['model'] == 'haiku'
    for job in (pending, third):
        assert runner.store.get(job['task']['key'])['model'] == projects.MODELS['opus']
    assert (await runner.command(other, request))['reused']
    assert runner.store.project_target() == projects.MODELS['opus']
    assert TaskStore(StateManager(runner.store.state.db_path)).project_target() == projects.MODELS['opus']
    during = await runner.command(CHAT, dict(command='send', session='first', description='Continue'))
    assert during['task']['model'] == projects.MODELS['opus']
    assert (await runner.command(CHAT, dict(command='models')))['project_target'] == projects.MODELS['opus']
    await finish(runner, worker)
    assert await runner.set_project_target('auto') == 3
    assert runner.store.get(during['task']['key'])['model'] == projects.SOL
    assert runner.store.get(pending['task']['key'])['model'] == projects.ASTRA
    assert runner.store.get(third['task']['key'])['model'] == projects.SOL
    assert runner.store.project_target() is None


async def test_swapping_stopped_worker_keeps_checkpoint_and_separate_quotas(runner):
    job = await new(runner, name='repair')
    task = job['task']
    worker = launch(runner, task)
    await runner.command(worker, dict(command='checkpoint', text='Halfway through the migration'))
    await finish(runner, worker, outcome='needs_input', summary='Which directory?', verification=[])
    await runner.set_project_target('sonnet')
    resumed = await runner.command(CHAT, dict(command='resume', task_id=task['bd_id']))
    assert resumed['task']['model'] == 'sonnet'
    second = launch(runner, resumed['task'])
    attempt = runner.store.attempt(second['attempt_id'])
    assert 'Halfway through' in attempt['checkpoint'] and 'Which directory?' in attempt['checkpoint']
    assert attempt['quota_key'] == 'sonnet'
    assert runner.store.attempt(worker['attempt_id'])['quota_key'] == 'astra'
    await finish(runner, second)
    await runner.set_project_target('auto')
    next_job = await runner.command(CHAT, dict(command='send', session='repair', description='Next'))
    assert next_job['task']['model'] == projects.ASTRA
    assert 'Use V1' in projects.worker_history(runner.store.conn, next_job['task']['key'])['history'][0]['decisions']


async def test_queued_claude_project_waits_and_switches_without_recreation(runner):
    task = (await new(runner, name='pending', model='sonnet'))['task']
    runner.store.state.memory_set(provider_fallback._KEY, {'blocked_until':time.time()+600})
    runner.beads.ready.return_value = [{'id':task['bd_id']}]
    runner.runtime.launch.return_value = SimpleNamespace(process=SimpleNamespace(pid=12345), log_path='test.log')
    await runner._schedule()
    runner.runtime.launch.assert_not_awaited()
    await runner.set_project_target('astra')
    await runner._schedule()
    submitted, attempt = runner.runtime.launch.call_args.args
    assert submitted['key'] == task['key'] and 'history' in submitted
    assert submitted['project']['name'] == 'pending' and attempt['model'] == projects.ASTRA


async def test_quota_wait_and_legacy_preference_can_switch(runner, monkeypatch):
    monkeypatch.setenv('WENDY_TASK_MODEL_LIMITS', '{"astra":0}')
    t = (await new(runner))['task']
    with runner.store.conn as db:
        db.execute('UPDATE project_jobs SET requested_model=NULL')
    assert runner.store.reserve(t['key']) is None
    assert runner.store.get(t['key'])['phase'] == 'quota_wait'
    assert await runner.set_project_target('sonnet') == 1
    assert runner.store.get(t['key'])['phase'] == 'queued'
    assert await runner.set_project_target('auto') == 1
    assert runner.store.get(t['key'])['model'] == projects.ASTRA
    assert runner.store.reserve(t['key']) is None


async def test_discord_switch_requires_human_admin_or_owner(runner):
    from unittest.mock import Mock

    from wendy.discord_commands import register_commands
    commands = {}
    bot = SimpleNamespace(command=lambda name: lambda f: commands.setdefault(name, f),
                          runtime=SimpleNamespace(task_runner=runner), whitelist_channels={123},
                          is_owner=AsyncMock(return_value=False))
    register_commands(bot)
    ctx = Mock(guild=True, send=AsyncMock())
    ctx.author.bot = False
    ctx.channel.id = 123
    ctx.message.webhook_id = ctx.message.edited_at = None
    ctx.author.guild_permissions.administrator = False
    switch = commands['worker']
    await switch(ctx, model='opus')
    assert runner.store.project_target() is None
    ctx.author.guild_permissions.administrator = True
    await switch(ctx, model='Sonnet')
    assert runner.store.project_target() == 'sonnet'
    await switch(ctx, model='bad')
    assert runner.store.project_target() == 'sonnet'
    ctx.message.webhook_id = 100
    await switch(ctx, model='opus')
    assert runner.store.project_target() == 'sonnet'
    ctx.message.webhook_id = None
    bot.is_owner.return_value = True
    ctx.author.guild_permissions.administrator = False
    await switch(ctx, model='auto')
    assert not runner.store.project_target()
    await switch(ctx)
    assert 'astra' in ctx.send.call_args.args[0]


def test_new_accepts_flags_around_name_and_brief():
    cli = runpy.run_path('bin/wtask')
    parser = cli['parser']()
    brief = 'Check coordinates\nPreserve "quotes", spaces and --model in the brief.'
    name = 'coord-precision'
    directory = 'scratch/coordprecision'
    flags = ['--dir', directory, '--model', 'sol', '--request-id', str(uuid.uuid4())]
    expected = parser.parse_args(['new', *flags, name, brief])
    assert expected.name == name and expected.description == brief
    assert expected.directory == directory and expected.model == 'sol'
    assert parser.parse_args(['new', name, *flags, brief]) == expected
    assert parser.parse_args(['new', name, brief, *flags]) == expected
    assert parser.parse_args(['new', name, '--dir', directory, brief]).description == brief
    assert parser.parse_args(['new', name, '--model', 'sol', brief]).description == brief
    assert parser.parse_args(['new', name, '--json', brief]).json
    assert parser.parse_args(['--json', 'new', name, *flags, brief]).json
    anonymous = parser.parse_args(['new', *flags, brief])
    assert anonymous.name is None and anonymous.description == brief
    for bad in ([name, '--dir'], [name, '--model'], [name, *flags, brief, 'extra']):
        with pytest.raises(SystemExit) as error:
            parser.parse_args(['new', *bad])
        assert error.value.code == 2
    assert parser.parse_args(['new', name, *flags, brief]) == expected


def test_cli_and_compact_output():
    cli = runpy.run_path('bin/wtask')
    parser = cli['parser']()
    assert parser.parse_args(['new', 'Do work']).name is None
    assert parser.parse_args(['new', 'game', 'Do work']).name == 'game'
    args = parser.parse_args(['sessions', 'DS mod', '--page', '2', '--named'])
    assert args.query == 'DS mod' and args.page == 2 and args.named
    assert '--page 3' in cli['format_response']('sessions', dict(sessions=[],page=2,more=True))


@pytest.mark.asyncio
async def test_session_model_choice_persists_without_changing_inflight_work(runner):
    first = await new(runner, name='setup', model='sol')
    assert first['task']['model'] == projects.SOL
    worker = launch(runner, first['task'])
    send = dict(command='send', session='setup', description='Follow up', request_id=str(uuid.uuid4()))
    before = await runner.command(CHAT, send)
    assert before['task']['model'] == projects.SOL
    switch = await runner.command(CHAT, dict(send, model='astra', request_id=str(uuid.uuid4())))
    assert switch['task']['model'] == projects.ASTRA
    assert runner.store.get(first['task']['key'])['model'] == projects.SOL
    assert (await runner.command(CHAT, send))['reused']
    notice = await finish(runner, worker)
    assert notice.payload['model'] == projects.SOL and notice.payload['verified']
    after = await runner.command(CHAT, dict(send, request_id=str(uuid.uuid4())))
    assert after['task']['model'] == projects.ASTRA
    assert (await runner.command(CHAT, dict(command='sessions')))['sessions'][0]['model'] == projects.ASTRA
    assert (await runner.command(CHAT, dict(command='latest', session='setup')))['session']['model'] == projects.ASTRA
    assert runner.store.reserve(before['task']['key'])['model'] == projects.SOL
    with pytest.raises(ValueError):
        await new(runner, model='oops')


@pytest.mark.asyncio
async def test_sol_quota_does_not_spend_astra_slots(runner, monkeypatch):
    monkeypatch.setenv('WENDY_TASK_MODEL_LIMITS', '{"sol":0}')
    first = await new(runner, model='sol')
    assert runner.store.reserve(first['task']['key']) is None
    assert runner.store.get(first['task']['key'])['phase'] == 'quota_wait'
    second = await new(runner)
    assert runner.store.reserve(second['task']['key'])['quota_key'] == 'astra'


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps({'workspaces': [
        dict(queue='coding', channel_id='123', project='ported', remote='build', endpoint='builder-1', network='tailnet'),
        dict(queue='coding', channel_id='124', project='other', remote='private', endpoint='hidden', network='direct')
    ]}))
    monkeypatch.setenv('WENDY_REMOTE_REGISTRY', str(path))
    return path


async def test_remote_grant_scope_followup_and_revocation(runner, registry):
    grants = await runner.command(CHAT, dict(command='remotes'))
    assert grants == {'remotes': [{'remote': 'build', 'project': 'ported'}]}
    cli = runpy.run_path('bin/wtask')
    args = vars(cli['parser']().parse_args(['new', 'ported', '--model', 'sol', '--remote', 'build', 'Compile']))
    assert args['remote'] == 'build'
    for remote in ('other', '-bad', 'some@server', 'build/../other', '', 'private', 5):
        with pytest.raises(ValueError):
            await new(runner, name='ported', remote=remote)
    with pytest.raises(ValueError):
        await new(runner, name='another', remote='build')
    with pytest.raises(ValueError):
        await runner.command(THREAD, args)
    assert not runner.beads.json.called
    args['request_id'] = str(uuid.uuid4())
    created = await runner.command(CHAT, args)
    assert (await runner.command(CHAT, args))['reused']
    with pytest.raises(ValueError, match='different request'):
        await runner.command(CHAT, dict(args, remote=None))
    assert 'remote build' in cli['format_response']('new', created)
    assert 'builder-1' not in str(created)
    assert runner.store.dashboard_rows()[0]['remote'] == 'build'
    meta = runner.beads.json.call_args.args
    origin = json.loads(meta[meta.index('--metadata') + 1])['wendy']
    assert origin['project']['remote'] == 'build'
    assert 'builder-1' not in str(meta)
    sent = dict(command='send', session='PORTED', model='astra', description='Run checks')
    follow = await runner.command(CHAT, sent)
    assert follow['session']['remote'] == 'build' and follow['task']['model'] == projects.ASTRA
    store = TaskStore(StateManager(runner.store.state.db_path))
    project = projects.for_task(store.conn, follow['task']['key'])
    assert project['remote'] == 'build'
    assert projects.sessions(store.conn, 'coding', 123, query='build')['sessions'][0]['remote'] == 'build'
    with pytest.raises(ValueError, match='cannot change'):
        await runner.command(CHAT, dict(sent, remote='different'))
    registry.unlink()
    with pytest.raises(ValueError, match='not authorized'):
        await runner.command(CHAT, sent)
    with pytest.raises(ValueError, match='not authorized'):
        remote_workspaces.endpoint('coding', 123, project)


async def test_attach_remote_does_not_elevate_previous_requests(runner, registry):
    first = await new(runner, name='ported')
    other = await runner.command(CHAT, dict(command='send', session='ported', description='Compile', remote='build'))
    assert projects.for_task(runner.store.conn, first['task']['key'])['remote'] is None
    assert projects.for_task(runner.store.conn, other['task']['key'])['remote'] == 'build'
    assert (await runner.command(CHAT, dict(command='latest', session='ported')))['session']['remote'] == 'build'
    registry.write_text('{"workspaces": [{}]}')
    with pytest.raises(ValueError, match='Invalid remote'):
        await runner.command(CHAT, dict(command='remotes'))
    assert (await new(runner, name='offline'))['session']['remote'] is None


def test_socket_scope_and_transport(registry):
    project = dict(name='ported', id='s-1234567890', remote='build')
    grant = remote_workspaces.endpoint('coding', 123, project)
    link = Path('/run/wendy-links/tmpabcd')
    command = remote_workspaces.connector_command(grant, link, 'local-image')
    assert 'container:wendy-tailnet' in command
    assert 'volume-subpath=tmpabcd' in str(command)
    assert '/targets/builder-1,dst=/target,readonly' in str(command)
    assert 'identity' not in str(command)
    mount = remote_workspaces.socket_mount(link, readonly=True)
    assert 'volume-subpath=tmpabcd' in mount and mount.endswith(',readonly') and 'target' not in mount
    with pytest.raises(ValueError):
        remote_workspaces.endpoint('other', 123, project)
    with pytest.raises(ValueError):
        remote_workspaces.endpoint('coding', 124, project)


@pytest.fixture
def peers(registry):
    config = json.loads(registry.read_text())
    config['routes'] = [dict(queue='coding', channel_id='123', name='tailnet', network='host-tailnet',
                             owners=['77'], scope='peers')]
    registry.write_text(json.dumps(config))
    return {'BackendState': 'Running', 'Peer': {'a': {
        'ID': 'node-a', 'DNSName': 'Builder.sample.ts.net.',
        'TailscaleIPs': ['100.90.0.4', 'fd7a:115c:a1e0::1'], 'Online': False}}}


def test_peer_lookup_is_exact_and_unambiguous(peers):
    for name in ('builder', 'builder.sample.ts.net', '100.90.0.4'):
        assert tailnet.looks_private(name)
        assert tailnet.match_peer(peers, name) == {'id': 'node-a', 'address': '100.90.0.4'}
    for name in ('build', 'builder.other.ts.net', '10.0.0.2', '100.90.0.5', 'builder.example.org', 'localhost'):
        with pytest.raises(ValueError, match='unique'):
            tailnet.match_peer(peers, name)
    peers['Peer']['b'] = dict(ID='node-b', DNSName='builder.other.ts.net.', TailscaleIPs=['100.90.0.5'])
    with pytest.raises(ValueError, match='unique'):
        tailnet.match_peer(peers, 'builder')
    peers['Peer']['a']['Expired'] = True
    with pytest.raises(ValueError, match='unique'):
        tailnet.match_peer(peers, '100.90.0.4')
    with pytest.raises(ValueError, match='unavailable'):
        tailnet.match_peer(dict(peers, BackendState='Stopped'), '100.90.0.5')


@pytest.mark.parametrize('host,via', [('builder', None), ('builder.sample.ts.net', None),
                                      ('100.90.0.4', None), ('builder', 'tailnet')])
async def test_tailnet_registration_pins_peer_with_no_machine_grant(
        runner, registry, tmp_path, peers, monkeypatch, host, via):
    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    monkeypatch.setattr(remote_enrollment, 'public_address', lambda *a: pytest.fail('unexpected public DNS'))
    resolve = AsyncMock(side_effect=lambda host: tailnet.match_peer(peers, host))
    monkeypatch.setattr(tailnet, 'resolve_peer', resolve)
    await new(runner, name='sample')
    key = base64.b64encode(remote_enrollment._PREFIX + bytes(range(32))).decode()
    for i, author in [(1, 77), (2, 88)]:
        runner.store.conn.execute('''INSERT INTO message_history
            (message_id,channel_id,author_id,content,timestamp) VALUES(?,123,?,?,?)''',
            (i, author, f'build@{host}:2222 ssh-ed25519 {key}', time.time()))
    runner.store.conn.commit()
    body = dict(command='connect', session='sample', alias='builder', message=1, via=via)
    with pytest.raises(ValueError, match='author'):
        await runner.command(CHAT, dict(body, message=2))
    resolve.assert_not_called()
    assert (await runner.command(CHAT, dict(command='routes')))['routes'] == ['tailnet']
    assert not (await runner.command(THREAD, dict(command='routes')))['routes']

    async def provision(path, record):
        assert record['peer'] == {'id':'node-a', 'address':'100.90.0.4'}
        path.mkdir()
        (path / 'identity.pub').write_text('ssh-ed25519 public')
        (path / 'registration.json').write_text(json.dumps(record))
    monkeypatch.setattr(remote_enrollment, 'create_profile', provision)
    result = await runner.command(CHAT, body)
    assert f'!ssh sample build@{host}:2222 as builder via tailnet ' in result['approval']
    assert 'public_key' not in result and not list(tmp_path.glob('profile-*'))
    assert (await runner.command(CHAT, dict(command='remotes')))['remotes'] == [
        dict(project='ported', remote='build')]
    await runner.approve_ssh('coding', 123, 77, result['approval'])
    submitted = await runner.command(CHAT, dict(command='send', session='sample', remote='builder', description='Test'))
    assert 'node-a' not in str(submitted)
    project = submitted['session']
    grant = remote_workspaces.endpoint('coding', 123, project)
    command = remote_workspaces.connector_command(grant, tmp_path, 'image')
    assert grant['network'] == 'host-tailnet' and '/route,' not in str(command)
    assert 'tailscaled.sock' not in str(command)
    await tailnet.verify(grant)
    peers['Peer']['a']['ID'] = 'replacement'
    with pytest.raises(ValueError, match='identity changed'):
        await tailnet.verify(grant)
    registry.unlink()
    with pytest.raises(ValueError, match='not authorized'):
        remote_workspaces.endpoint('coding', 123, project)


async def test_public_enrollment_keeps_direct_route_with_tailnet_enabled(
        runner, tmp_path, peers, monkeypatch):
    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    monkeypatch.setattr(tailnet, 'resolve_peer', lambda *_: pytest.fail('unexpected peer lookup'))
    await new(runner, name='outside')
    key = base64.b64encode(remote_enrollment._PREFIX + bytes(range(32))).decode()
    runner.store.conn.execute('''INSERT INTO message_history(message_id,channel_id,author_id,content,timestamp)
        VALUES(33,123,88,?,?)''', (f'build@build.example.org:2222 ssh-ed25519 {key}', time.time()))
    runner.store.conn.commit()
    async def provision(path, record):
        assert record['via'] is None and 'peer' not in record
        path.mkdir()
        (path / 'identity.pub').write_text('ssh-ed25519 public')
    monkeypatch.setattr(remote_enrollment, 'create_profile', provision)
    result = await runner.command(CHAT, dict(command='connect', session='outside', alias='outside', message=33))
    assert result['approval'].startswith('!ssh outside build@build.example.org:2222 as outside via public ')
    await runner.approve_ssh('coding', 123, 88, result['approval'])


async def test_public_enrollment_uses_only_fresh_human_messages_and_new_keys(runner, registry, tmp_path, monkeypatch):
    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    job = await new(runner, name='test')
    sid = job['session']['id']
    key = base64.b64encode(remote_enrollment._PREFIX + bytes(range(32))).decode()
    content = f'please connect demo@my.example:2244 ssh-ed25519 {key}'
    body = dict(command='connect', session='test', alias='build-here', message=101)
    conn = runner.store.conn
    for i, channel, bot, webhook, age in [(101,123,0,0,0), (102,124,0,0,0), (103,123,1,0,0),
                                           (104,123,0,1,0), (105,123,0,0,1900)]:
        conn.execute('''INSERT INTO message_history(message_id,channel_id,author_id,content,timestamp,is_bot,is_webhook)
                        VALUES(?,?,77,?,?,?,?)''', (i, channel, content, int(time.time()) - age, bot, webhook))
    conn.commit()
    for i in (102, 103, 104, 105, 106):
        with pytest.raises(ValueError, match='human message'):
            await runner.command(CHAT, dict(body, message=i))
    for host in ['localhost', '127.0.0.1', '100.64.1.1', '10.10.1.1', '169.254.169.254', '224.1.1.1']:
        with pytest.raises(ValueError):
            await remote_enrollment.public_address(host, 22)
    for line in ['hello', 'ssh-ed25519 AAA', content + '\nother@other.example', content.replace('2244','99999'),
                 content.replace('demo@','bad@name@'), 'PRIVATE KEY ' + content]:
        with pytest.raises(ValueError):
            remote_enrollment.details(line)

    async def provision(path, record):
        assert record['hostname'] == 'my.example' and record['port'] == 2244
        path.mkdir()
        (path / 'identity.pub').write_text('ssh-ed25519 public')
        (path / 'registration.json').write_text(json.dumps(record))
    monkeypatch.setattr(remote_enrollment, 'create_profile', provision)
    proposal = await runner.command(CHAT, body)
    assert key not in str(proposal)
    command = proposal['approval']
    with pytest.raises(ValueError, match='owner'):
        await runner.approve_ssh('coding', 123, 78, command)
    with pytest.raises(ValueError, match='unavailable'):
        await runner.approve_ssh('coding', 124, 77, command)
    with pytest.raises(ValueError, match='expired'):
        await runner.approve_ssh('coding', 123, 77, command.replace('build-here', 'other'))
    with pytest.raises(ValueError):
        await runner.command(CHAT, dict(command='approve_ssh', author=77, approval=command))
    with pytest.raises(ValueError, match='not authorized'):
        await runner.command(CHAT, dict(command='send', session='test', remote='build-here', description='Check'))
    assert not list(tmp_path.glob('profile-*'))
    conn.execute("UPDATE message_history SET content=? WHERE message_id=101", (content.replace('2244','2243'),))
    conn.commit()
    with pytest.raises(ValueError, match='changed'):
        await runner.approve_ssh('coding', 123, 77, command)
    conn.execute("UPDATE message_history SET content=? WHERE message_id=101", (content,))
    conn.commit()
    result = await runner.approve_ssh('coding', 123, 77, command)
    assert result['public_key'] == 'ssh-ed25519 public' and key not in str(result)
    with pytest.raises(ValueError, match='expired'):
        await runner.approve_ssh('coding', 123, 77, command)
    retry = await runner.command(CHAT, body)
    assert await runner.approve_ssh('coding', 123, 77, retry['approval']) == result
    with pytest.raises(ValueError, match='replaced'):
        await runner.command(CHAT, dict(body, alias='another'))
    assert dict(project=sid, remote='build-here') in (await runner.command(CHAT, dict(command='remotes')))['remotes']
    assert 'build-here' not in str(await runner.command(THREAD, dict(command='remotes')))
    sent = await runner.command(CHAT, dict(command='send', session='test', remote='build-here', description='Check'))
    grant = remote_workspaces.endpoint('coding', 123, sent['session'])
    assert grant['enrolled'] and grant['network'] == 'direct'
    assert 'volume-subpath=profile-' + sid in str(remote_workspaces.connector_command(grant, tmp_path, 'mock'))
    assert 'volume-subpath=profile-' not in remote_workspaces.socket_mount(tmp_path, readonly=True)
    monkeypatch.delenv('WENDY_REMOTE_ENROLLMENT')
    with pytest.raises(ValueError, match='disabled'):
        await runner.command(CHAT, body)
    with pytest.raises(ValueError, match='not authorized'):
        remote_workspaces.endpoint('coding', 123, sent['session'])


async def test_reuse_requires_explicit_owner_approval_and_live_original(runner, registry, tmp_path, monkeypatch):
    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    await new(runner, name='ported')
    source = (await new(runner, name='source'))['session']['id']
    dest = (await new(runner, name='deploy'))['session']['id']
    profile = tmp_path / ('profile-' + source)
    profile.mkdir()
    record = dict(queue='coding', channel_id='123', owner='77', alias='lab', via=None,
                  user='build', hostname='example.org', port=22, host_key='public')
    original = profile / 'registration.json'
    original.write_text(json.dumps(record))
    args = dict(command='connect', session='deploy', alias='server', reuse='source')
    for change in (dict(reuse='ported'), dict(reuse='deploy'), dict(via='other'), dict(message=1)):
        with pytest.raises(ValueError):
            await runner.command(CHAT, dict(args, **change))
    cli = runpy.run_path(str(Path(__file__).parents[1] / 'bin' / 'wtask'))
    parsed = cli['parser']().parse_args(['connect', 'deploy', 'server', '--reuse', 'source'])
    result = await runner.command(CHAT, vars(parsed))
    command = result['approval']
    assert command.startswith(f'!ssh deploy build@example.org as server via public from {source} ')
    assert command in cli['format_response']('connect', result)
    assert not (tmp_path / ('profile-' + dest)).exists()
    with pytest.raises(ValueError, match='owner'):
        await runner.approve_ssh('coding', 123, 78, command)
    original.write_text(json.dumps(dict(record, host_key='changed')))
    with pytest.raises(ValueError, match='changed'):
        await runner.approve_ssh('coding', 123, 77, command)
    original.write_text(json.dumps(record))
    replies = await asyncio.gather(*(runner.approve_ssh('coding', 123, 77, command) for _ in range(2)),
                                   return_exceptions=True)
    assert replies[0] == dict(session=dest, alias='server', public_key=None)
    assert isinstance(replies[1], ValueError)
    assert not (tmp_path / ('profile-' + dest) / 'identity').exists()
    project = (await runner.command(CHAT, dict(command='send', session=dest, remote='server',
                                                description='Check')))['session']
    assert remote_workspaces.endpoint('coding', 123, project)['endpoint'] == 'profile-' + source
    original.write_text(json.dumps(dict(record, owner='7')))
    with pytest.raises(ValueError, match='not authorized'):
        remote_workspaces.endpoint('coding', 123, project)
    profile.rename(tmp_path / 'retired')
    with pytest.raises(ValueError, match='not authorized'):
        remote_workspaces.endpoint('coding', 123, project)


async def test_discord_ssh_approval_live_human_only(runner, registry, tmp_path, monkeypatch):
    from wendy import discord_client

    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    monkeypatch.setattr(discord_client, 'ensure_shared_dirs', lambda: None)
    monkeypatch.setattr(discord_client, 'parse_channel_configs', lambda: {123: {'name': 'coding'}})
    monkeypatch.setattr(discord_client, 'MESSAGE_LOGGER_GUILDS', set())
    bot = discord_client.WendyBot()
    bot._connection.user = SimpleNamespace(id=10)
    bot.runtime.task_runner = runner
    bot.runtime.synthetic = Mock()
    bot.runtime.trigger = Mock()
    await new(runner, name='build')
    key = base64.b64encode(remote_enrollment._PREFIX + bytes(range(32))).decode()
    runner.store.conn.execute('''INSERT INTO message_history(message_id,channel_id,author_id,content,timestamp)
        VALUES(33,123,77,?,?)''', (f'build@build.example.org ssh-ed25519 {key}', time.time()))
    runner.store.conn.commit()
    async def provision(path, record):
        path.mkdir()
        (path / 'identity.pub').write_text('ssh-ed25519 client-key')
        (path / 'registration.json').write_text(json.dumps(record))
    monkeypatch.setattr(remote_enrollment, 'create_profile', provision)
    body = dict(command='connect', session='build', alias='builder', message=33)
    command = (await runner.command(CHAT, body))['approval']
    message = SimpleNamespace(content=command, author=SimpleNamespace(bot=False, id=77), webhook_id=None,
                              guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=123), edited_at=None,
                              mentions=[], attachments=[], _state=None)
    async def invoke(ctx):
        ctx.send = AsyncMock()
        await ctx.command.invoke(ctx)
        responses.append(ctx.send)
    responses = []
    bot.invoke = invoke
    try:
        message.author.bot = True
        await bot.on_message(message)
        assert responses == []
        message.author.bot = False
        message.webhook_id = 77
        await bot.on_message(message)
        message.webhook_id = None
        message.edited_at = object()
        await bot.on_message(message)
        message.edited_at = None
        assert not list(tmp_path.glob('profile-*'))
        await bot.on_message(message)
        assert 'client-key' in responses[-1].call_args.args[0]
        assert key not in responses[-1].call_args.args[0]
        bot.runtime.synthetic.assert_called_once()
        bot.runtime.trigger.assert_not_called()
        await new(runner, name='next')
        message.content = (await runner.command(CHAT, dict(command='connect', session='next',
                                                            alias='reuse', reuse='build')))['approval']
        await bot.on_message(message)
        assert 'shares' in responses[-1].call_args.args[0]
        bot.runtime.trigger.assert_called_once_with(123)
        now = time.monotonic()
        message.content = (await runner.command(CHAT, body))['approval']
        with monkeypatch.context() as scoped:
            scoped.setattr(remote_enrollment, 'time', SimpleNamespace(monotonic=lambda: now + 620))
            await bot.on_message(message)
        assert 'expired' in responses[-1].call_args.args[0]
    finally:
        await discord_client.commands.Bot.close(bot)


async def test_named_route_is_tied_to_user_and_destination_and_revocable(runner, registry, tmp_path, monkeypatch):
    monkeypatch.setenv('WENDY_REMOTE_ENROLLMENT', '1')
    monkeypatch.setattr(remote_workspaces, 'private_root', lambda: tmp_path)
    job = await new(runner, name='vm')
    sid = job['session']['id']
    config = json.loads(registry.read_text())
    config['routes'] = [dict(queue='coding', channel_id='123', name='lab', network='tailnet',
                             destinations=['build@vm.internal:22'], owners=['7'])]
    registry.write_text(json.dumps(config))
    assert (await runner.command(CHAT, {'command':'routes'}))['routes'] == ['lab']
    assert not (await runner.command(THREAD, {'command':'routes'}))['routes']
    profile = tmp_path / ('profile-' + sid)
    profile.mkdir()
    record = dict(queue='coding', channel_id='123', owner='7', alias='testvm', via='lab',
                  user='build', hostname='vm.internal', port=22)
    (profile / 'registration.json').write_text(json.dumps(record))
    for change in [dict(owner='8'), dict(hostname='other'), dict(channel_id='124'), dict(via='other'), dict(port=2222)]:
        assert remote_enrollment.route_for(dict(record, **change)) is None
    request = dict(command='send', session=sid, remote='testvm', description='Build')
    project = (await runner.command(CHAT, request))['session']
    grant = remote_workspaces.endpoint('coding', 123, project)
    cmd = remote_workspaces.connector_command(grant, tmp_path, 'mock')
    assert '/routes/lab,dst=/route,readonly' in str(cmd)
    assert 'container:wendy-tailnet' in cmd
    registry.unlink()
    with pytest.raises(ValueError, match='not authorized'):
        remote_workspaces.endpoint('coding', 123, project)
