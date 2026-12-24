"""BD-backed task controller. Shared workspaces; durable, explicit recovery."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path

from . import project_sessions as projects
from . import remote_enrollment, remote_workspaces
from .beads import BeadsClient, BeadsError
from .config import MODEL_MAP, parse_channel_configs, resolve_model
from .paths import WENDY_BASE, beads_dir, channel_dir
from .task_store import ACTIVE_PHASES, TaskStore, quota_config
from .worker_runtime import (
    AGENT_PROMPT_TEMPLATE as AGENT_PROMPT_TEMPLATE,
)
from .worker_runtime import (
    WorkerRuntime,
    extract_result_summary,
    process_identity,
    stop_orphan,
    task_activity,
)

_LOG = logging.getLogger(__name__)
CONCURRENCY = max(1, int(os.getenv('ORCHESTRATOR_CONCURRENCY', '3')))
POLL_INTERVAL = max(1, int(os.getenv('ORCHESTRATOR_POLL_INTERVAL', '30')))
AGENT_TIMEOUT = max(1, int(os.getenv('ORCHESTRATOR_AGENT_TIMEOUT', '14400')))
CLOSED_TASK_GRACE_PERIOD = max(1, int(os.getenv('ORCHESTRATOR_CLOSED_GRACE_PERIOD', '30')))
RUNNER_ASSIGNEE = 'task-runner'


def tasks_to_reopen(in_progress: list[dict], running_task_ids: set[str]) -> list[str]:
    """Legacy inspection helper; the controller now holds orphaned work for review."""
    return [t['id'] for t in in_progress if t.get('id') and t['id'] not in running_task_ids
            and (t.get('assignee') or '') in ('', RUNNER_ASSIGNEE)]


def select_task_model(value: str | None) -> str:
    value = (value or os.getenv('WENDY_TASK_DEFAULT_MODEL', 'sonnet')).strip().lower()
    if value in projects.MODELS or value in projects.MODELS.values():
        return projects.model_id(value)
    if value not in MODEL_MAP and not any(value.startswith(f'claude-{family}-') for family in MODEL_MAP):
        raise ValueError('Unknown task model. Use wtask models for aliases or a full Claude model ID in a listed family.')
    return resolve_model(value, allow_env_override=False)


class ControllerNotReady(Exception):
    """The operation was rejected before any work was submitted."""


class TaskRunner:
    def __init__(self, *, store=None, beads=None, runtime=None, configs=None):
        self.configs = configs
        self.store = store or TaskStore()
        self.beads = beads or BeadsClient()
        self.runtime = runtime or WorkerRuntime()
        self.agents = {}
        self.channels = {}
        self.owner = str(uuid.uuid4())
        self.wake = asyncio.Event()
        self._command_lock = asyncio.Lock()
        self._ssh_requests = remote_enrollment.ApprovalRequests()
        self.ssh_pairing = None
        self._offset = 0
        self.available = False
        self._last_snapshot = None
        self._stage = 'starting'
        self._lease_until = 0.0

    @property
    def status(self):
        return 'ready' if self.available else self._stage

    async def run(self):
        try:
            await self._run()
        except Exception:
            self._stage = 'unavailable'
            _LOG.exception('Task controller stopped')
            raise
        finally:
            self.available = False
            if self._stage not in ('unavailable', 'disabled'):
                self._stage = 'stopped'

    async def _run(self):
        quota_config()  # Invalid policy fails closed before worker launch.
        configs = self.configs if self.configs is not None else parse_channel_configs()
        self.channels = {cfg.get('_folder') or cfg['name']: cid for cid, cfg in configs.items()
                         if cfg.get('beads_enabled')}
        if not self.channels:
            self._stage = 'disabled'
            return
        while not self.store.acquire_runner(self.owner, time.time()):
            self._lease_until = self.store.runner_expiry()
            wait = max(1, self._lease_until - time.time())
            if self._stage != 'waiting':
                _LOG.info('Waiting for previous task lease (%.0fs remaining)', wait)
            self._stage = 'waiting'
            await asyncio.sleep(min(10, wait))
        self._stage = 'recovering'
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            from .cli import setup_channel_folder, setup_wendy_scripts
            setup_wendy_scripts()
            for queue in self.channels:
                setup_channel_folder(queue, beads_enabled=True)
                if not (beads_dir(queue) / 'config.yaml').exists():
                    await self.beads.run(queue, 'init', '--skip-agents', '--skip-hooks')
            await self._recover()
            self.available = True
            _LOG.info('Task controller ready for %d queues', len(self.channels))
            next_scan = 0.0
            while True:
                requested = self.wake.is_set()
                self.wake.clear()
                if heartbeat.done():
                    await heartbeat
                try:
                    due = time.monotonic() >= next_scan
                    before = len(self.agents)
                    await self._check_agents(poll_bd=due)
                    if due or requested or len(self.agents) < before:
                        await self._sync_bd()
                        await self._schedule()
                        await self._snapshot()
                        next_scan = time.monotonic() + POLL_INTERVAL
                except Exception:
                    _LOG.exception('Task controller tick failed; durable state retained')
                try:
                    await asyncio.wait_for(self.wake.wait(), 1)
                except TimeoutError:
                    pass
        finally:
            self.available = False
            self._stage = 'stopping'
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            for key, agent in list(self.agents.items()):
                await self.runtime.cleanup(agent, stop=True)
                task = self.store.get(key)
                if task['phase'] in ACTIVE_PHASES:
                    attempt = self.store.attempt(task['attempt_id'])
                    if attempt['report'] and task['phase'] != 'stopping':
                        self._finish_report(task, attempt, agent.process.returncode, interrupted=True)
                    else:
                        outcome = 'cancelled' if task['phase'] == 'stopping' else 'interrupted'
                        self.store.finish(key, outcome, 'Controller stopped. Files, session and checkpoints preserved; use wtask resume.')
            self.agents.clear()
            self.store.release_runner(self.owner)

    async def _heartbeat(self):
        while True:
            await asyncio.sleep(15)
            if not self.store.acquire_runner(self.owner, time.time()):
                raise RuntimeError('Task runner lease lost; stopping workers')

    async def _recover(self):
        for task in self.store.list():
            if task['phase'] not in ACTIVE_PHASES:
                continue
            attempt = self.store.attempt(task['attempt_id'])
            if attempt:
                await stop_orphan(attempt)
            if attempt and attempt['report'] and task['phase'] != 'stopping':
                self._finish_report(task, attempt, None, interrupted=True)
            else:
                self.store.finish(task['key'], 'interrupted',
                                  'Previous execution interrupted. Inspect files/checkpoints with wtask show, then resume or retry explicitly.')
        for queue in self.channels:
            try:
                existing = await self.beads.json(queue, 'list', '--status', 'in_progress', '--limit', '0')
                for issue in existing:
                    if (issue.get('assignee') or '') not in ('', RUNNER_ASSIGNEE, 'wendy-controller'):
                        continue
                    task = await self._adopt(queue, issue)
                    if task['phase'] == 'queued':
                        self.store.set_phase(task['key'], 'interrupted',
                                             'Legacy in-progress task retained for review. Files remain in the shared workspace; use wtask retry.')
            except (BeadsError, TimeoutError, OSError):
                _LOG.warning('Could not inspect legacy tasks in %s; will not infer deletion', queue, exc_info=True)

    async def _adopt(self, queue, issue):
        try:
            return self.store.find(queue, issue['id'])
        except ValueError:
            pass
        details = await self.beads.show(queue, issue['id'])
        metadata = details.get('metadata') or {}
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        origin = metadata.get('wendy', {}) if isinstance(metadata, dict) else {}
        model = next((label[6:] for label in details.get('labels', []) or [] if label.startswith('model:')), None)
        project = origin.get('project')
        workspace = channel_dir(queue).resolve()
        if project:
            workspace = projects.project_path(workspace, Path(project['workspace']).relative_to(workspace).as_posix())
        return self.store.add(bd_id=issue['id'], queue=queue, origin_channel=origin.get('channel_id', self.channels[queue]),
                              source_session=origin.get('session_id'),
                              title=details.get('title', issue['id']), description=details.get('description') or '',
                              context=origin.get('context', 'Imported from raw BD. Origin thread/session is unknown; use the explicit task description.'),
                              workspace=str(workspace), project=project, model=select_task_model(origin.get('model') or model),
                              request_id=origin.get('request_id'), prerequisites=origin.get('after', []),
                              parallel=origin.get('parallel') is True)

    async def _schedule(self):
        from .provider_fallback import blocked
        claude_paused = blocked(self.store.state)
        if claude_paused and not any(projects.is_chatgpt(row[0]) for row in self.store.state._get_conn().execute(
                "SELECT DISTINCT model FROM agent_tasks WHERE phase IN ('queued','quota_wait')")):
            return
        queues = list(self.channels)
        if not queues:
            return
        self._offset = (self._offset + 1) % len(queues)
        for queue in queues[self._offset:] + queues[:self._offset]:
            if len(self.agents) >= CONCURRENCY:
                break
            try:
                ready = await self.beads.ready(queue)
            except (BeadsError, TimeoutError, OSError):
                _LOG.warning('BD queue unavailable: %s', queue, exc_info=True)
                continue
            ready_ids = {issue['id'] for issue in ready}
            for queued in self.store.queued_tasks(queue):
                if queued['bd_id'] not in ready_ids:
                    try:
                        details = await self.beads.show(queue, queued['bd_id'])
                        if details.get('status') == 'closed':
                            self.store.stop(queued['key'], 'Queued task closed externally in BD')
                    except (BeadsError, TimeoutError, OSError):
                        pass
            # One launch fills the channel unless the task opted into sharing it,
            # so keep going: later tasks submitted with the parallel option may join.
            for issue in ready:
                if len(self.agents) >= CONCURRENCY:
                    break
                if (issue.get('assignee') or '') not in ('', RUNNER_ASSIGNEE, 'wendy-controller', 'wendy-pending'):
                    continue
                try:
                    task = await self._adopt(queue, issue)
                    if claude_paused and not projects.is_chatgpt(task['model']):
                        continue
                    if not task['description'].strip() and not self.store.detail(task['key'])['messages']:
                        self.store.set_phase(task['key'], 'needs_input', 'A full task description is required; supply it with wtask tell, then retry.')
                        continue
                    attempt = self.store.reserve(task['key'])
                    if not attempt:
                        if self.store.awaits_workspace(task['key']):
                            break  # Hold its place: nothing queued behind it may start first.
                        continue
                    task = self.store.get(task['key'])
                    try:
                        await self.beads.update(queue, task['bd_id'], 'in_progress')
                        self.store.mark_bd_synced(task['key'], 'in_progress')
                        if self.store.get(task['key'])['phase'] == 'stopping':
                            self.store.finish(task['key'], 'cancelled', 'Stopped before launch; no quota used. Files preserved.')
                            continue
                        self.store.begin_launch(attempt['id'])
                        if project := projects.for_task(self.store.conn, task['key']):
                            task['history'] = projects.worker_history(self.store.conn, task['key'])
                            task['history']['corrections'] = [row[0] for row in self.store.conn.execute(
                                '''SELECT substr(text,1,1200) FROM agent_mailbox WHERE task_key=?
                                   AND acknowledged_at IS NOT NULL ORDER BY id DESC LIMIT 5''', (task['key'],))][::-1]
                            task['project'] = project
                        agent = await self.runtime.launch(task, attempt)
                    except Exception as exc:
                        self.store.launch_failed(task['key'], str(exc), already_charged=bool(attempt['charged']))
                        continue
                    self.agents[task['key']] = agent
                    self.store.launched(task['key'], agent.process.pid, process_identity(agent.process.pid), str(agent.log_path))
                    if not task['parallel']:
                        break
                except (ValueError, BeadsError):
                    _LOG.warning('Cannot schedule %s in %s', issue['id'], queue, exc_info=True)

    def _finish_report(self, task, attempt, exit_code, *, interrupted=False):
        report = json.loads(attempt['report'])
        outcome = report['outcome']
        summary = projects.compact_result(report, report.get('verified', False))
        if not projects.for_task(self.store.conn, task['key']):
            hint = projects.suggestions(self.store, task['queue'], task['origin_channel'],
                                        brief=task['title'] + ' ' + task['description'][:4000])
            if hint:
                summary += '\n' + hint
        if outcome == 'succeeded' and exit_code not in (0, None) and not interrupted:
            outcome = 'failed'
            summary += f' Worker exited with code {exit_code}; inspect its saved report before retrying.'
        if interrupted:
            summary += ' Report was saved before process cleanup; verify the output before publishing.'
        verified = (outcome == 'succeeded' and not interrupted and exit_code == 0
                    and bool(report.get('verified') and report.get('verification')) and not report.get('remaining'))
        self.store.finish(task['key'], outcome, summary, verified=verified)

    async def _check_agents(self, *, poll_bd=True):
        for key, agent in list(self.agents.items()):
            task = self.store.get(key)
            attempt = self.store.attempt(task['attempt_id'])
            if task['phase'] == 'stopping':
                await self.runtime.cleanup(agent, stop=True)
                self.store.finish(key, 'cancelled', task['note'] + ' Files and checkpoints preserved; use wtask resume.')
            elif attempt['report']:
                if agent.report_seen is None:
                    agent.report_seen = time.monotonic()
                if agent.process.returncode is None and time.monotonic() - agent.report_seen < CLOSED_TASK_GRACE_PERIOD:
                    continue
                forced = agent.process.returncode is None
                await self.runtime.cleanup(agent, stop=forced)
                self._finish_report(task, attempt, agent.process.returncode, interrupted=forced)
            elif agent.process.returncode is not None:
                await self.runtime.cleanup(agent)
                if projects.for_task(self.store.conn, key):
                    reason = extract_result_summary(agent.log_path, 320) or 'No report received.'
                    self.store.finish(key, 'interrupted', f'{task["model"]} stopped. {reason} Files preserved. '
                                      f'Use wtask resume {task["bd_id"]} after resolving the blocker.')
                    del self.agents[key]
                    continue
                summary = extract_result_summary(agent.log_path, 4000)
                self.store.finish(key, 'failed', f'Worker exited ({agent.process.returncode}) without a structured result. '
                                  'Files preserved; inspect wtask show before retrying.\n' + summary)
            elif time.monotonic() - agent.started > AGENT_TIMEOUT:
                await self.runtime.cleanup(agent, stop=True)
                self.store.finish(key, 'timed_out', 'Runtime limit reached. Files, session and checkpoints preserved; use wtask resume.')
            else:
                if not poll_bd:
                    continue
                try:
                    details = await self.beads.show(task['queue'], task['bd_id'])
                    if details.get('status') == 'closed':
                        self.store.stop(key, 'Closed externally in BD')
                        self.wake.set()
                except (BeadsError, TimeoutError, OSError):
                    _LOG.warning('Cannot read BD task %s; worker retained', key)
                continue
            del self.agents[key]

    async def _sync_bd(self):
        for task, desired in self.store.pending_bd_updates():
            try:
                await self.beads.update(task['queue'], task['bd_id'], desired, task['note'])
                self.store.mark_bd_synced(task['key'], desired)
            except (BeadsError, TimeoutError, OSError):
                _LOG.warning('BD status delivery pending for %s', task['key'])

    async def _snapshot(self):
        path = WENDY_BASE / 'shared' / 'beads_snapshot.json'
        try:
            rows = self.store.dashboard_rows()
            for row in rows:
                row['status'] = ('closed' if row['phase'] == 'succeeded' else
                                 'in_progress' if row['phase'] in ACTIVE_PHASES else 'open')
            if rows == self._last_snapshot and path.is_file():
                return
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps(rows), encoding='utf-8')
            temp.replace(path)
            self._last_snapshot = rows
        except OSError:
            _LOG.warning('Could not update task dashboard snapshot', exc_info=True)

    async def approve_ssh(self, queue, channel, author, command):
        """Transport-only entry point. Never dispatch this through the tools API."""
        async with self._command_lock:
            if not self.available or self.channels.get(queue) != channel:
                raise ValueError('The task controller is unavailable in this channel. Try again when ready.')
            return await self._ssh_requests.approve(self.store.conn, queue, channel, author, command)

    async def set_project_target(self, value: str) -> int:
        from .provider_fallback import enabled
        async with self._command_lock:
            if not self.available:
                raise ValueError('Task controller unavailable. Try again when ready.')
            target = None if value == 'auto' else projects.model_id(value)
            if target and projects.is_chatgpt(target) and not enabled():
                raise ValueError('ChatGPT project workers require the ChatGPT subscription connection.')
            count = self.store.set_project_target(target)
            self.wake.set()
            return count

    async def command(self, scope: dict, body: dict) -> dict:
        # Read-only queries use durable state and need no scheduler lease.
        read_only = scope['role'] == 'controller' and body.get('command') in (
            'sessions', 'latest', 'models', 'list', 'show', 'result', 'remotes', 'routes')
        if not self.available and not (read_only and self.channels):
            if self.status == 'waiting':
                delay = max(1, int(self._lease_until - time.time()) + 1)
                reason = f'Waiting for the previous task lease. Retry in about {delay}s.'
            elif self.status in ('starting', 'recovering'):
                reason = 'Task controller is recovering. Retry in a few seconds.'
            else:
                reason = f'Task controller is {self.status}. Check service health before retrying.'
            raise ControllerNotReady('No change made. ' + reason)
        if body.get('command') in ('start', 'new', 'send', 'connect'):
            async with self._command_lock:
                result = await self._command(scope, body)
        else:
            result = await self._command(scope, body)
        if body.get('command') in ('new', 'send', 'start', 'stop', 'resume', 'retry', 'model', 'finish', 'ask'):
            self.wake.set()
        return result

    async def _command(self, scope, body):
        command = body.get('command')
        if scope['role'] == 'worker':
            key = scope['task_key']
            task = self.store.get(key)
            if task['attempt_id'] != scope['attempt_id'] or task['phase'] not in ACTIVE_PHASES:
                raise ValueError('This worker attempt is no longer active; preserve files and exit')
            if command == 'inbox':
                return {'messages': self.store.inbox(key), 'phase': task['phase']}
            if command == 'recall' and projects.for_task(self.store.conn, key):
                return projects.worker_history(self.store.conn, key, page=body.get('page', 1))
            if command == 'ack':
                self.store.ack(key, int(body['message_id']))
                return {'acknowledged': int(body['message_id'])}
            if command == 'checkpoint':
                self.store.checkpoint(key, self._text(body, 'text'))
                return {'saved': True}
            if command in ('finish', 'ask'):
                report = body.get('report') if command == 'finish' else {'outcome': 'needs_input', 'summary': self._text(body, 'text')}
                if not isinstance(report, dict):
                    raise ValueError('report must be an object')
                report.pop('verified', None)
                project = projects.for_task(self.store.conn, key)
                if project:
                    if not isinstance(report.get('memory', ''), str):
                        raise ValueError('Project memory must be text')
                    if report.get('outcome') == 'succeeded':
                        checks = report.get('verification')
                        if (not scope.get('project_driver') or not isinstance(checks, list) or not checks
                                or any(not isinstance(c, str) or not c.strip() for c in checks)):
                            raise ValueError('Run a successful check before reporting success')
                        report['verified'] = True
                if not isinstance(report.get('artifacts', []), list):
                    raise ValueError('Artifacts must be a list')
                for artifact in report.get('artifacts', []):
                    if not isinstance(artifact, str):
                        raise ValueError('Use artifact paths')
                    if project and not Path(artifact).resolve().is_relative_to(Path(task['workspace'])):
                        raise ValueError('Artifacts must be in this project')
                    if not Path(artifact).is_absolute() or not Path(artifact).exists():
                        raise ValueError(f'Artifact must exist at an absolute path: {artifact}')
                self.store.report(key, report)
                return {'saved': True, 'instruction': 'Exit now; your report is durable and Wendy will be notified.'}
            raise ValueError('Workers may only use inbox, ack, checkpoint, ask and finish for their own task')
        queue = scope['queue']
        if queue not in self.channels:
            raise ValueError('Background tasks are not enabled for this channel')
        if command == 'models':
            return self.store.models()
        channel = scope['channel_id']
        if command == 'remotes':
            return {'remotes': remote_workspaces.available(queue, channel)}
        if command == 'routes':
            return {'routes': sorted(remote_workspaces.routes(queue, channel))}
        if command == 'connect':
            if self.channels[queue] != channel:
                raise ValueError('Use the original project channel for SSH requests.')
            if body.get('setup') is not None or (self.ssh_pairing and body.get('reuse') is not None):
                if not self.ssh_pairing:
                    raise ValueError('Private SSH setup is unavailable here.')
                return await self.ssh_pairing.request(queue, channel, body)
            if any(body.get(k) is not None for k in ('host', 'port', 'platform')):
                raise ValueError('--host, --port and --platform require --setup.')
            return await self._ssh_requests.propose(self.store.conn, queue, channel, body)
        if body.get('remote') is not None and command not in ('new', 'send'):
            raise ValueError('Use --remote with wtask new or send')
        if command == 'sessions':
            result = projects.sessions(self.store.conn, queue, channel, query=body.get('query', ''),
                                       page=body.get('page', 1), named=body.get('named', False))
            return dict(result, project_target=self.store.project_target())
        if command == 'latest':
            result = projects.latest(self.store.conn, projects.lookup(self.store.conn, queue, channel, self._text(body, 'session')))
            return dict(result, project_target=self.store.project_target())
        if command == 'list':
            return {'tasks': [task for task in self.store.list(queue) if task['origin_channel'] == channel]}
        if command in ('start', 'new', 'send'):
            description = self._text(body, 'description')
            model = select_task_model(body.get('model') or ('astra' if command != 'start' else None))
            title = self._text(body, 'title') if command == 'start' else projects.short(description, 88)
            priority = int(body.get('priority', 2))
            if not 0 <= priority <= 4:
                raise ValueError('priority must be 0 through 4')
            request_id = str(uuid.UUID(body.get('request_id') or str(uuid.uuid4())))
            parallel = body.get('parallel', False)
            if type(parallel) is not bool:
                raise ValueError('parallel must be true or false')
            workspace = channel_dir(queue).resolve()
            project = None
            if command != 'start' or projects.is_chatgpt(model):
                project = projects.prepare(self.store.conn, queue, channel, workspace, body, request_id)
                workspace = Path(project['workspace'])
                if command == 'send' and not body.get('model'):
                    model = project['model']
                model = projects.model_id(model)
                project['model'] = model
            elif body.get('remote'):
                raise ValueError('Use wtask new or send to attach a remote.')
            deps = body.get('after', [])
            if not isinstance(deps, list) or any(not isinstance(dep, str) or not dep.strip() for dep in deps):
                raise ValueError('after must be an array of prerequisite task IDs')
            previous = self.store.submission(queue, request_id)
            if not previous:
                matches = await self.beads.json(queue, 'list', '--all', '--label', f'wtask-request:{request_id}', '--limit', '0')
                if matches:
                    if not isinstance(matches, list) or len(matches) != 1:
                        raise BeadsError('Ambiguous submission ID; inspect BD before retrying')
                    previous = await self._adopt(queue, matches[0])
            if previous:
                prior = projects.for_task(self.store.conn, previous['key'])
                requested = (prior or {}).get('requested_model') or previous['model']
                if command == 'send' and not body.get('model'):
                    model = requested
                if (previous['title'] != title or previous['description'] != description or requested != model
                        or (prior or {}).get('id') != (project or {}).get('id')
                        or (prior or {}).get('name') != (project or {}).get('name')
                        or (prior or {}).get('remote') != (project or {}).get('remote')
                        or previous['workspace'] != str(workspace)
                        or previous['origin_channel'] != scope['channel_id']
                        or bool(previous['parallel']) != parallel
                        or set(json.loads(previous['prerequisites'])) != set(deps)):
                    raise ValueError('Submission ID already belongs to a different request; use its original parameters or a new ID')
                return {'task': previous, 'accepted': True, 'reused': True, 'session': prior}
            if project:
                from .provider_fallback import enabled
                if projects.is_chatgpt(self.store.project_target() or model) and not enabled():
                    raise ValueError('ChatGPT project workers require the ChatGPT subscription connection.')
            messages = [] if project else self.store.state.get_recent_messages(channel, limit=20)
            # Preserve whole records and valid JSON even for long Discord messages.
            records = []
            remaining = 24000 - 2
            for message in reversed(messages):
                record = json.dumps(message, ensure_ascii=False, default=str)
                if len(record) > remaining:
                    break
                records.append(record)
                remaining -= len(record) + 1
            context = '[' + ','.join(reversed(records)) + ']'
            origin = {'schema': 1, 'channel_id': scope['channel_id'], 'session_id': scope.get('session_id'),
                      'context': context, 'model': model, 'request_id': request_id, 'parallel': parallel}
            if project:
                origin['project'] = {k: project[k] for k in ('id', 'name', 'workspace', 'remote')}
            for dep in deps:
                await self.beads.show(queue, dep)
            origin['after'] = deps
            dep_args = ['--deps', ','.join(deps)] if deps else []
            issue = await self.beads.json(queue, 'create', title, '-d', description, '-p', str(priority),
                                          '-l', f'model:{model},wtask-request:{request_id}', '--assignee', 'wendy-pending',
                                          '--metadata', json.dumps({'wendy': origin}), *dep_args)
            if not isinstance(issue, dict) or not issue.get('id'):
                raise BeadsError('BD create returned no task ID; inspect wtask list before resubmitting')
            task = self.store.add(bd_id=issue['id'], queue=queue, origin_channel=scope['channel_id'],
                                  source_session=scope.get('session_id'), title=title, description=description, project=project,
                                  context=context, workspace=str(workspace), model=model, request_id=request_id, prerequisites=deps,
                                  parallel=parallel)
            result = {'task': task, 'accepted': True, 'session': project}
            if not project:
                result['suggestion'] = projects.suggestions(self.store, queue, channel, brief=title+' '+description[:4000])
            if command == 'send':
                waiting = projects.waiting_on(self.store.conn, task['key'])
                if waiting:
                    result['waiting_on'] = waiting
            return result
        task = self.store.find(queue, self._text(body, 'task_id'))
        key = task['key']
        if task['origin_channel'] != channel:
            raise ValueError('Unknown task in this conversation')
        project = projects.for_task(self.store.conn, key)
        if project:
            if command in ('retry', 'model') and task['phase'] == 'succeeded':
                raise ValueError('Use wtask send for new work on a completed project task')
            if command == 'model':
                if self.store.project_target():
                    raise ValueError('A global worker override is active. Check wtask models.')
                projects.model_id(self._text(body, 'model'))
            elif body.get('model'):
                raise ValueError('Use wtask model TASK MODEL to change queued or stopped work.')
        elif body.get('model') and projects.is_chatgpt(select_task_model(body['model'])):
            raise ValueError('Use wtask new to create a project directory')
        if command in ('show', 'result'):
            detail = self.store.detail(key)
            if project:
                detail['project'] = project['id']
            else:
                detail['suggestion'] = projects.suggestions(self.store, queue, channel,
                                                            brief=task['title']+' '+task['description'][:4000])
            if task['phase'] in ACTIVE_PHASES and (attempt := self.store.attempt(task['attempt_id'])):
                detail.update(task_activity(task, attempt))
            return detail
        if command == 'record':
            return {'record': self.store.record_build(key,body)}
        if command == 'tell':
            message_id = self.store.tell(key, self._text(body, 'text'))
            return {'message_id': message_id, 'delivery': 'queued',
                    'instruction': 'Worker receives this at its next tool boundary/inbox check. Use show to check acknowledgment; resume explicitly if stopped.'}
        if command == 'stop':
            self.store.stop(key, body.get('text') or 'Stopped by Wendy')
        elif command in ('resume', 'retry', 'model'):
            model = select_task_model(self._text(body, 'model')) if command == 'model' else None
            self.store.requeue(key, retry=command == 'retry', model=model)
        else:
            raise ValueError('Unknown command; run wtask --help')
        return {'task': self.store.get(key)}

    @staticmethod
    def _text(body, name):
        value = body.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{name} must be a nonempty string')
        return value.strip()
