"""Durable agent runs, mailbox, quotas and notifications in Wendy's SQLite DB.

BD owns issue descriptions and dependency edges. These tables own execution.
No operation in this module deletes or resets workspace files.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import project_sessions as projects
from .config import MODEL_MAP, resolve_model

ACTIVE_PHASES = ('starting', 'running', 'stopping', 'finishing')
RESUMABLE_PHASES = ('cancelled', 'interrupted', 'needs_input', 'timed_out')


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def quota_key(model: str) -> str:
    """Aliases, pinned versions and context suffixes share a family allowance."""
    model = resolve_model(model, allow_env_override=False).lower().split('[')[0]
    for alias, model_id in projects.CHATGPT.items():
        if model == model_id:
            return alias
    for family in MODEL_MAP:
        if model == family or model.startswith(f'claude-{family}-'):
            return family
    return model


def quota_config() -> tuple[dict[str, int], ZoneInfo]:
    raw = json.loads(os.getenv('WENDY_TASK_MODEL_LIMITS', '{"fable": 10}'))
    if not isinstance(raw, dict) or any(type(v) is not int or v < 0 for v in raw.values()):
        raise ValueError('WENDY_TASK_MODEL_LIMITS must be a JSON object of nonnegative integer limits')
    limits = {}
    for model, limit in raw.items():
        family = quota_key(model)
        limits[family] = min(limit, limits.get(family, limit))
    return limits, ZoneInfo(os.getenv('WENDY_TASK_QUOTA_TIMEZONE', 'America/Los_Angeles'))


class TaskStore:
    def __init__(self, state=None):
        if state is None:
            from .state import state
        self.state = state

    @property
    def conn(self):
        return self.state._get_conn()

    @contextmanager
    def transaction(self):
        conn = self.conn
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def get(self, key: str) -> dict:
        row = self.conn.execute('SELECT * FROM agent_tasks WHERE key=?', (key,)).fetchone()
        if row is None:
            raise ValueError(f'Unknown task: {key}')
        return dict(row)

    def find(self, queue: str, task_id: str) -> dict:
        row = self.conn.execute('SELECT * FROM agent_tasks WHERE queue=? AND bd_id=?', (queue, task_id)).fetchone()
        if row is None:
            raise ValueError(f'Unknown task {task_id} in {queue}; use wtask list')
        return dict(row)

    def list(self, queue: str | None = None) -> list[dict]:
        sql = 'SELECT * FROM agent_tasks'
        args = ()
        if queue is not None:
            sql += ' WHERE queue=?'
            args = (queue,)
        return [dict(row) for row in self.conn.execute(sql + ' ORDER BY created_at', args)]

    def queued_tasks(self, queue: str):
        return self.conn.execute("""
            SELECT key, bd_id FROM agent_tasks WHERE queue=? AND phase IN ('queued','quota_wait')
            ORDER BY created_at
        """, (queue,)).fetchall()

    def submission(self, queue: str, request_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM agent_tasks WHERE queue=? AND request_id=?",
                                (queue, request_id)).fetchone()
        return dict(row) if row else None

    def dashboard_rows(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute("""
            SELECT bd_id AS id, title, queue AS _channel, phase, model, note AS close_reason, j.remote
            FROM agent_tasks t LEFT JOIN project_jobs j ON j.task_key=t.key ORDER BY created_at
        """)]

    def pending_summary(self, queue: str, channel_id: int | None = None) -> list[dict]:
        """Read only visible task fields, plus one row to indicate overflow."""
        rows = self.conn.execute("""
            SELECT bd_id, phase, substr(title, 1, 120) AS title FROM agent_tasks
            WHERE queue=? AND (? IS NULL OR origin_channel=?) AND phase IN ('starting','running','stopping','finishing',
                                        'needs_input','queued','quota_wait')
            ORDER BY CASE WHEN phase IN ('queued','quota_wait') THEN 1 ELSE 0 END,
                     updated_at DESC, bd_id LIMIT 9
        """, (queue, channel_id, channel_id))
        return [dict(row) for row in rows]

    def attempt(self, attempt_id: str | None) -> dict | None:
        row = self.conn.execute('SELECT * FROM agent_attempts WHERE id=?', (attempt_id,)).fetchone()
        return dict(row) if row else None

    def detail(self, key: str) -> dict:
        task = self.get(key)
        task['deliverables'] = [dict(r) for r in self.conn.execute(
            'SELECT * FROM agent_deliverables WHERE task_key=? ORDER BY id DESC', (key,))]
        task['attempts'] = [dict(r) for r in self.conn.execute(
            'SELECT * FROM agent_attempts WHERE task_key=? ORDER BY rowid', (key,))]
        for attempt in task['attempts']:
            attempt['report'] = json.loads(attempt['report']) if attempt['report'] else None
        task['messages'] = [dict(r) for r in self.conn.execute(
            'SELECT * FROM agent_mailbox WHERE task_key=? ORDER BY id', (key,))]
        return task

    def record_build(self, key, body):
        """Append evidence from chat without editing a worker's report or reopening it."""
        if body.get('stage') not in ('installed','tested','accepted','shared'):
            raise ValueError('Choose installed, tested, accepted or shared')
        fields = {}
        for field, limit in [('version',120), ('artifact',1024), ('sha256',64), ('revision',160), ('note',400)]:
            value = body.get(field,'')
            if not isinstance(value,str) or not value.isprintable() or len(value)>limit:
                raise ValueError(f'{field} must be one line up to {limit} characters')
            fields[field] = value.strip()
        if not fields['version'] or not fields['artifact'] or not re.fullmatch('[0-9a-fA-F]{64}',fields['sha256']):
            raise ValueError('Provide a version, artifact and a SHA256 digest')
        fields['sha256'] = fields['sha256'].lower()
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] != 'succeeded' or not task['attempt_id']:
                raise ValueError('Record the build on its successful task after it finishes')
            fields.update(key=key, attempt=task['attempt_id'], time=timestamp(), stage=body['stage'])
            conn.execute('''INSERT INTO agent_deliverables
                (task_key,attempt_id,created_at,version,stage,artifact,sha256,revision,note)
                VALUES (:key,:attempt,:time,:version,:stage,:artifact,:sha256,:revision,:note)
                ON CONFLICT DO NOTHING''', fields)
            return dict(conn.execute('''SELECT * FROM agent_deliverables WHERE task_key=:key
                AND attempt_id=:attempt AND version=:version AND stage=:stage AND artifact=:artifact
                AND sha256=:sha256 AND revision=:revision AND note=:note''', fields).fetchone())

    def add(self, *, bd_id, queue, origin_channel, source_session, title, description, context, workspace, model,
            request_id=None, prerequisites=None, project=None, parallel=False) -> dict:
        key = f'{queue}:{bd_id}'
        now = timestamp()
        with self.transaction() as conn:
            requested = projects.model_id(model) if project else model
            model = (self.project_target() or requested) if project else requested
            conn.execute('''INSERT OR IGNORE INTO agent_tasks
                (key, bd_id, queue, origin_channel, source_session, title, description, context,
                 workspace, model, created_at, updated_at, request_id, prerequisites, parallel)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (key, bd_id, queue, origin_channel, source_session, title, description, context, workspace, model, now, now,
                 request_id, json.dumps(prerequisites or []), int(bool(parallel))))
            if project:
                projects.link(conn, project, key, queue, origin_channel, now, requested)
        return self.get(key)

    def _event(self, conn, task: dict, status: str, summary: str = '', *, quiet: bool = False, verified: bool = False):
        # The transition and notification are committed together. No lossy outbox bridge.
        project = projects.for_task(conn, task['key'])
        if project:
            summary = summary[:680]
        payload = {'task_id': task['bd_id'], 'task_key': task['key'], 'status': status, 'summary': summary}
        if project:
            payload['project'] = project['name'] or project['id']
            payload['model'] = task['model']
            payload['verified'] = status == 'succeeded' and verified
        conn.execute('''INSERT INTO notifications(type, source, channel_id, title, payload)
                        VALUES (?,?,?,?,?)''',
                     ('task_started' if quiet else 'task_completion', 'task_runner', task['origin_channel'],
                      task['title'], json.dumps(payload)))

    def set_phase(self, key: str, phase: str, note: str = '', *, notify: bool = True):
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] == phase and task['note'] == note:
                return
            conn.execute('UPDATE agent_tasks SET phase=?, note=?, updated_at=? WHERE key=?',
                         (phase, note, timestamp(), key))
            if notify:
                self._event(conn, task, phase, note)

    def acquire_runner(self, owner: str, now: float, ttl: float = 90) -> bool:
        with self.transaction() as conn:
            row = conn.execute('SELECT * FROM agent_runner_lease WHERE singleton=1').fetchone()
            if row and row['owner'] != owner and row['expires'] > now:
                return False
            conn.execute('INSERT OR REPLACE INTO agent_runner_lease VALUES (1,?,?)', (owner, now + ttl))
            return True

    def runner_expiry(self) -> float:
        row = self.conn.execute('SELECT expires FROM agent_runner_lease WHERE singleton=1').fetchone()
        return row[0] if row else 0.0

    def release_runner(self, owner: str):
        with self.transaction() as conn:
            conn.execute('DELETE FROM agent_runner_lease WHERE owner=?', (owner,))

    def project_target(self):
        target = self.state.memory_get('project_worker_target')
        return projects.model_id(target) if target else None

    def set_project_target(self, target: str | None) -> int:
        """Retarget pending projects atomically. Never mutate a running attempt or session preference."""
        model = projects.model_id(target) if target is not None else None
        alias = next((name for name, value in projects.MODELS.items() if value == model), None)
        with self.transaction() as conn:
            conn.execute('INSERT OR REPLACE INTO memory_export_state(key,value) VALUES (?,?)',
                         ('project_worker_target', json.dumps(alias)))
            pending = conn.execute('''SELECT t.key, t.model, j.requested_model FROM agent_tasks t
                JOIN project_jobs j ON j.task_key=t.key WHERE t.phase IN ('queued','quota_wait')''').fetchall()
            changed = 0
            for row in pending:
                chosen = model or row['requested_model'] or row['model']
                if chosen == row['model']:
                    continue
                conn.execute('UPDATE project_jobs SET requested_model=coalesce(requested_model,?) WHERE task_key=?',
                             (row['model'], row['key']))
                conn.execute("""UPDATE agent_tasks SET model=?,phase='queued',attempt_id=NULL,note='',updated_at=?
                                WHERE key=?""", (chosen, timestamp(), row['key']))
                changed += 1
            return changed

    def models(self, now: datetime | None = None) -> dict:
        limits, zone = quota_config()
        local = (now or datetime.now(UTC)).astimezone(zone)
        reset = datetime.combine(local.date() + timedelta(days=1), time(), tzinfo=zone)
        rows = []
        families = projects.MODELS
        for name in sorted(set(families) | set(limits)):
            used = self.conn.execute('''SELECT COUNT(*) FROM agent_attempts
                WHERE quota_key=? AND quota_day=? AND (charged=1 OR status='reserved')''',
                (name, local.date().isoformat())).fetchone()[0]
            limit = limits.get(name)
            rows.append({'name': name, 'model': families.get(name, name), 'limit': limit,
                         'used': used, 'remaining': max(0, limit - used) if limit is not None else None})
        return {'models': rows, 'timezone': str(zone), 'resets_at': reset.isoformat(),
                'project_target': self.project_target()}

    def _blocker(self, conn, task: dict) -> str | None:
        """Why a queued task cannot launch yet, model quota aside."""
        key = task['key']
        # A project has one worker at a time, and its requests run in submission order.
        if conn.execute('''SELECT 1 FROM project_jobs current JOIN project_jobs other
                ON current.project_id=other.project_id JOIN agent_tasks t ON t.key=other.task_key
                WHERE current.task_key=? AND other.task_key<>current.task_key
                AND (t.phase IN ('starting','running','stopping','finishing')
                     OR (other.rowid<current.rowid
                         AND t.phase IN ('queued','quota_wait','needs_input','interrupted','timed_out')))''',
                (key,)).fetchone():
            return 'project'
        for dependency in json.loads(task['prerequisites']):
            row = conn.execute('SELECT phase FROM agent_tasks WHERE queue=? AND bd_id=?', (task['queue'], dependency)).fetchone()
            if row and row['phase'] != 'succeeded':
                return 'dependency'
        # Conservative shared-workspace policy: one worker per channel, even
        # if descriptions name different subdirectories. Never touch git state.
        # Workers share the channel only when every one of them was submitted
        # with the explicit parallel option.
        for row in conn.execute('''SELECT parallel FROM agent_tasks WHERE queue=? AND key<>?
                AND phase IN ('starting','running','stopping','finishing')''', (task['queue'], key)):
            if not (task['parallel'] and row['parallel']):
                return 'workspace'
        return None

    @staticmethod
    def _quota_full(conn, family: str, limits: dict[str, int], day: str) -> bool:
        used = conn.execute('''SELECT COUNT(*) FROM agent_attempts WHERE quota_key=? AND quota_day=?
            AND (charged=1 OR status='reserved')''', (family, day)).fetchone()[0]
        return family in limits and used >= limits[family]

    def awaits_workspace(self, key: str, *, now: datetime | None = None) -> bool:
        """True when only other workers in the channel keep this task from launching.

        The scheduler launches nothing queued behind such a task, so a stream of
        parallel work cannot starve one that needs the workspace to itself.
        """
        limits, zone = quota_config()
        day = (now or datetime.now(UTC)).astimezone(zone).date().isoformat()
        conn = self.conn
        task = self.get(key)
        if task['phase'] not in ('queued', 'quota_wait') or self._blocker(conn, task) != 'workspace':
            return False
        previous = self.attempt(task['attempt_id'])
        return bool(previous and previous['charged']) or not self._quota_full(conn, quota_key(task['model']), limits, day)

    def reserve(self, key: str, *, now: datetime | None = None) -> dict | None:
        """Atomically reserve both the workspace and a global model slot."""
        limits, zone = quota_config()
        day = (now or datetime.now(UTC)).astimezone(zone).date().isoformat()
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] not in ('queued', 'quota_wait'):
                return None
            if self._blocker(conn, task):
                return None
            previous = self.attempt(task['attempt_id'])
            if previous and previous['charged']:
                # Resume is the same attempt, same model and same original quota day.
                checkpoint = previous['checkpoint']
                if previous['report'] and projects.for_task(conn, key):
                    checkpoint = (checkpoint + '\nPrevious report: ' + previous['report'])[-4000:]
                conn.execute("UPDATE agent_attempts SET status='reserved', checkpoint=?, report=NULL, ended_at=NULL WHERE id=?",
                             (checkpoint, previous['id']))
                attempt_id = previous['id']
            else:
                family = quota_key(task['model'])
                if self._quota_full(conn, family, limits, day):
                    if task['phase'] != 'quota_wait':
                        reset = self.models(now)['resets_at']
                        note = f'{family} daily quota exhausted. Resets {reset}. Queue preserved.'
                        if not projects.for_task(conn, key):
                            note += ' Use wtask model to change model.'
                        conn.execute("UPDATE agent_tasks SET phase='quota_wait', note=?, updated_at=? WHERE key=?", (note, timestamp(), key))
                        self._event(conn, task, 'waiting for model quota', note)
                    return None
                attempt_id = str(uuid.uuid4())
                conn.execute('''INSERT INTO agent_attempts
                    (id, task_key, model, quota_key, quota_day, session_id) VALUES (?,?,?,?,?,?)''',
                    (attempt_id, key, task['model'], family, day, str(uuid.uuid4())))
                previous_run = conn.execute('''SELECT checkpoint, report FROM agent_attempts
                    WHERE task_key=? AND id<>? ORDER BY rowid DESC LIMIT 1''', (key, attempt_id)).fetchone()
                if previous_run:
                    checkpoint = previous_run['checkpoint']
                    if previous_run['report']:
                        checkpoint += '\nPrevious report: ' + previous_run['report']
                    conn.execute('UPDATE agent_attempts SET checkpoint=? WHERE id=?', (checkpoint, attempt_id))
            conn.execute("UPDATE agent_tasks SET phase='starting', attempt_id=?, note='', updated_at=? WHERE key=?",
                         (attempt_id, timestamp(), key))
        return self.attempt(attempt_id)

    def begin_launch(self, attempt_id: str):
        """Charge before spawning; refund only a definite failed spawn.

        A crash between OS spawn and PID persistence has an uncertain outcome.
        Conservatively retaining this charge prevents restart quota bypass.
        """
        with self.transaction() as conn:
            conn.execute("UPDATE agent_attempts SET charged=1, status='launching' WHERE id=?", (attempt_id,))

    def launched(self, key: str, pid: int, identity: str, log_path: str):
        with self.transaction() as conn:
            task = self.get(key)
            conn.execute('''UPDATE agent_attempts SET charged=1, status='running', pid=?, process_identity=?,
                log_path=?, started_at=COALESCE(started_at,?), last_activity=? WHERE id=?''',
                (pid, identity, log_path, timestamp(), timestamp(), task['attempt_id']))
            # A stop may arrive while subprocess creation yields to the API.
            if task['phase'] == 'starting':
                conn.execute("UPDATE agent_tasks SET phase='running', updated_at=? WHERE key=?", (timestamp(), key))
            self._event(conn, task, 'started', f"Model: {task['model']}. Workspace: {task['workspace']}", quiet=True)

    def launch_failed(self, key: str, reason: str, *, already_charged: bool = False):
        with self.transaction() as conn:
            task = self.get(key)
            conn.execute("UPDATE agent_attempts SET status='launch_failed', charged=?, ended_at=? WHERE id=?",
                         (int(already_charged), timestamp(), task['attempt_id']))
            conn.execute("UPDATE agent_tasks SET phase='failed', note=?, updated_at=? WHERE key=?", (reason, timestamp(), key))
            self._event(conn, task, 'failed to launch', reason + ' Files preserved. Use wtask retry.')

    def stop(self, key: str, reason: str):
        task = self.get(key)
        if task['phase'] == 'succeeded':
            raise ValueError('Task already succeeded; its result and files are preserved')
        phase = 'stopping' if task['phase'] in ACTIVE_PHASES else 'cancelled'
        self.set_phase(key, phase, reason, notify=True)

    def requeue(self, key: str, *, retry: bool = False, model: str | None = None):
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] in ACTIVE_PHASES:
                raise ValueError('Stop the running task and wait for stopped feedback before resuming, retrying or changing models')
            if not retry and not model and task['phase'] not in RESUMABLE_PHASES:
                raise ValueError('Use resume for stopped/interrupted/needs-input tasks; use retry for a fresh attempt')
            project = projects.for_task(conn, key)
            if project:
                requested = model or project['requested_model'] or task['model']
                requested = projects.model_id(requested)
                conn.execute('UPDATE project_jobs SET requested_model=? WHERE task_key=?', (requested, key))
                model = self.project_target() or requested
            elif model:
                model = resolve_model(model, allow_env_override=False)
            fresh = retry or (model is not None and model != task['model'])
            conn.execute("UPDATE agent_tasks SET phase='queued', model=?, attempt_id=?, note='', updated_at=? WHERE key=?",
                         (model or task['model'], None if fresh else task['attempt_id'], timestamp(), key))
            self._event(conn, self.get(key), 'queued', 'Existing files and past checkpoints preserved.' +
                        (' A new attempt will consume a model slot when launched.' if fresh else ' Continuing the saved attempt.'))

    def tell(self, key: str, text: str) -> int:
        if not text.strip():
            raise ValueError('Message must not be empty')
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] in ('finishing', 'succeeded'):
                raise ValueError('A result has already been submitted. Review it, then retry explicitly before adding new instructions.')
            cursor = conn.execute('INSERT INTO agent_mailbox(task_key,text,created_at) VALUES (?,?,?)',
                                  (key, text, timestamp()))
            return cursor.lastrowid

    def inbox(self, key: str) -> list[dict]:
        with self.transaction() as conn:
            conn.execute('UPDATE agent_mailbox SET delivered_at=COALESCE(delivered_at,?) WHERE task_key=? AND acknowledged_at IS NULL',
                         (timestamp(), key))
            task = self.get(key)
            conn.execute('UPDATE agent_attempts SET last_activity=? WHERE id=?', (timestamp(), task['attempt_id']))
            return [dict(r) for r in conn.execute('SELECT * FROM agent_mailbox WHERE task_key=? AND acknowledged_at IS NULL ORDER BY id', (key,))]

    def ack(self, key: str, message_id: int):
        with self.transaction() as conn:
            cursor = conn.execute('''UPDATE agent_mailbox SET acknowledged_at=COALESCE(acknowledged_at,?)
                WHERE id=? AND task_key=? AND delivered_at IS NOT NULL''', (timestamp(), message_id, key))
            if not cursor.rowcount:
                raise ValueError('Read this task message with inbox before acknowledging it')

    def checkpoint(self, key: str, text: str):
        with self.transaction() as conn:
            task = self.get(key)
            conn.execute('UPDATE agent_attempts SET checkpoint=?, last_activity=? WHERE id=?',
                         (text, timestamp(), task['attempt_id']))

    def report(self, key: str, report: dict):
        if report.get('outcome') not in ('succeeded', 'failed', 'needs_input'):
            raise ValueError('Outcome must be succeeded, failed, or needs_input')
        if not isinstance(report.get('summary'), str) or not report['summary'].strip():
            raise ValueError('A nonempty summary is required')
        for field in ('artifacts', 'verification', 'remaining'):
            if not isinstance(report.get(field, []), list) or any(not isinstance(x, str) for x in report.get(field, [])):
                raise ValueError(f'{field} must be an array of strings')
        if report.get('validation') not in (None, 'build-only', 'runtime-tested'):
            raise ValueError('Validation must be build-only or runtime-tested')
        if report.get('validation') == 'build-only' and not any(x.strip() for x in report.get('remaining', [])):
            report = dict(report, remaining=['Runtime test pending'])
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] == 'finishing':
                saved = self.attempt(task['attempt_id'])['report']
                if saved and json.loads(saved) == report:
                    return
                raise ValueError('A different result was already submitted; the original report is preserved')
            if task['phase'] != 'running':
                raise ValueError('Task is no longer accepting a result; preserve files and exit')
            pending = conn.execute('SELECT 1 FROM agent_mailbox WHERE task_key=? AND acknowledged_at IS NULL', (key,)).fetchone()
            if pending:
                raise ValueError('Read and acknowledge outstanding corrections before submitting a result')
            conn.execute('UPDATE agent_attempts SET report=?, last_activity=? WHERE id=?',
                         (json.dumps(report), timestamp(), task['attempt_id']))
            conn.execute("UPDATE agent_tasks SET phase='finishing', updated_at=? WHERE key=?", (timestamp(), key))

    def finish(self, key: str, outcome: str, summary: str, *, verified: bool = False):
        with self.transaction() as conn:
            task = self.get(key)
            if task['phase'] not in ACTIVE_PHASES:
                return  # Idempotent completion and notification.
            conn.execute('UPDATE agent_attempts SET status=?, ended_at=? WHERE id=?',
                         (outcome, timestamp(), task['attempt_id']))
            conn.execute('UPDATE agent_tasks SET phase=?, note=?, updated_at=? WHERE key=?',
                         (outcome, summary, timestamp(), key))
            self._event(conn, task, outcome, summary, verified=verified)

    def pending_bd_updates(self) -> list[tuple[dict, str]]:
        updates = []
        for task in self.conn.execute("""
            SELECT key, queue, bd_id, note, phase, bd_synced FROM agent_tasks ORDER BY created_at
        """):
            desired = ('closed' if task['phase'] == 'succeeded' else
                       'in_progress' if task['phase'] in ACTIVE_PHASES else
                       'open' if task['phase'] in ('queued', 'quota_wait') else 'blocked')
            if task['bd_synced'] != desired:
                updates.append((dict(task), desired))
        return updates

    def mark_bd_synced(self, key: str, status: str):
        with self.transaction() as conn:
            conn.execute('UPDATE agent_tasks SET bd_synced=? WHERE key=?', (status, key))
