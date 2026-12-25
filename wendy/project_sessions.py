"""Persistent project sessions. Only the worker receives project history."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import remote_workspaces
from .config import MODEL_MAP

ASTRA = 'gpt-6.3-astra'
SOL = 'gpt-6.1-sol'
CHATGPT = {'astra': ASTRA, 'sol': SOL}
MODELS = {**MODEL_MAP, **CHATGPT}
EFFORT = {ASTRA: 'low', SOL: 'medium'}
PAGE_SIZE = 8
ID = re.compile(r's-[0-9a-f]{10}', re.I)


def model_id(value: str) -> str:
    """Only registered project targets. A conversation override never applies."""
    value = value.strip().lower() if isinstance(value, str) else ''
    resolved = MODELS.get(value, value)
    if resolved not in MODELS.values():
        raise ValueError('Unknown project model. Choose ' + ', '.join(sorted(MODELS)) + '.')
    return resolved


def is_chatgpt(model: str) -> bool:
    return model in CHATGPT.values()


def short(text: str, limit: int) -> str:
    line = ' '.join(text.split())
    return line if len(line) <= limit else line[:limit-1] + '…'


def project_path(root: Path, directory: str) -> Path:
    root = root.resolve()
    if not isinstance(directory, str) or not directory or Path(directory).is_absolute():
        raise ValueError('Use a project directory relative to the channel workspace')
    if any(not re.fullmatch(r'[\w][\w. +()-]*', p) for p in directory.split('/')):
        raise ValueError('Use a project directory without hidden components or traversal')
    path = root / directory
    if path.resolve() != path or not path.is_relative_to(root) or (path.exists() and not path.is_dir()):
        raise ValueError('Project must be a real directory in this workspace')
    return path


def find(conn, queue, channel, ref):
    row = conn.execute('''SELECT * FROM project_sessions WHERE queue=? AND channel_id=?
        AND (id=? OR name=?)''', (queue, channel, ref, ref)).fetchone()
    return dict(row) if row else None


def lookup(conn, queue, channel, ref):
    row = find(conn, queue, channel, ref)
    if not row:
        raise ValueError('Unknown session here. Search with wtask sessions KEYWORD.')
    return row


def prepare(conn, queue, channel, root, body, request_id):
    if body['command'] == 'send':
        project = lookup(conn, queue, channel, body.get('session'))
        project_path(root, Path(project['workspace']).relative_to(root).as_posix())
        remote_workspaces.bind(queue, channel, project, body.get('remote'))
        return project
    name = body.get('name')
    if name is not None and (not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_. -]{0,59}', name)
                             or ID.fullmatch(name) or name.strip() != name):
        raise ValueError('Use a short project name such as ds-modding')
    sid = 's-' + request_id.replace('-', '')[:10]
    workspace = str(project_path(root, body.get('directory') or 'projects/' + (name or sid)))
    for row in conn.execute('SELECT * FROM project_sessions WHERE queue=? AND '
                            '((channel_id=? AND name=?) OR workspace=? OR instr(workspace, ?)=1 OR instr(?, workspace||?)=1)',
                            (queue, channel, name, workspace, workspace + os.sep, workspace, os.sep)):
        if row['id'] != sid:
            if row['channel_id'] == channel:
                raise ValueError(f"Existing project. Use wtask send {row['id']} with your follow-up.")
            raise ValueError('That workspace is already assigned to another conversation')
    project = dict(id=sid, name=name, workspace=workspace)
    remote_workspaces.bind(queue, channel, project, body.get('remote'))
    return project


def reserve(conn, project, queue, channel, now, model=ASTRA):
    model = model_id(model)
    conn.execute('''INSERT INTO project_sessions(id,queue,channel_id,name,workspace,created_at,model)
                 VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING''',
                 (project['id'], queue, channel, project.get('name'), project['workspace'], now, model))
    saved = lookup(conn, queue, channel, project['id'])
    if saved['workspace'] != project['workspace'] or saved['name'] != project.get('name'):
        raise ValueError('Project identity changed')
    return saved


def link(conn, project, key, queue, channel, now, model):
    saved = reserve(conn, project, queue, channel, now, model)
    remote = project.get('remote')
    if saved['remote'] and remote != saved['remote']:
        raise ValueError('Project remote changed')
    inserted = conn.execute('''INSERT OR IGNORE INTO project_jobs(task_key, project_id, remote, requested_model)
                              VALUES (?,?,?,?)''', (key, saved['id'], remote, model))
    if inserted.rowcount:
        # New submissions change the preference. Retries and finishes leave it alone.
        conn.execute('UPDATE project_sessions SET model=?, remote=? WHERE id=?', (model, remote, saved['id']))


def for_task(conn, key):
    row = conn.execute('''SELECT p.id,p.name,p.workspace,p.model,p.queue,p.channel_id,p.created_at,j.remote,j.requested_model
                           FROM project_sessions p JOIN project_jobs j ON j.project_id=p.id
                           WHERE j.task_key=?''', (key,)).fetchone()
    return dict(row) if row else None


def waiting_on(conn, key):
    row = conn.execute("""SELECT t.phase,t.bd_id FROM project_jobs current JOIN project_jobs prior
        ON current.project_id=prior.project_id JOIN agent_tasks t ON t.key=prior.task_key
        WHERE current.task_key=? AND prior.rowid<current.rowid
        AND t.phase IN ('needs_input','interrupted','timed_out') ORDER BY prior.rowid LIMIT 1""", (key,)).fetchone()
    return dict(row) if row else None


def sessions(conn, queue, channel, *, query='', page=1, named=False):
    if type(page) is not int or not 1 <= page <= 100000 or not isinstance(query, str) or len(query) > 120:
        raise ValueError('Use a positive page number and a short search term')
    rows = conn.execute('''
        WITH activity AS (
            SELECT p.id,p.name,p.workspace,p.model,p.remote,t.title,t.phase,t.bd_id,t.updated_at,
                   row_number() OVER (PARTITION BY p.id ORDER BY t.updated_at DESC,t.key DESC) AS rank,
                   max(instr(lower(t.description),lower(?))) OVER (PARTITION BY p.id) AS matched
            FROM project_sessions p JOIN project_jobs j ON p.id=j.project_id
            JOIN agent_tasks t ON t.key=j.task_key
            WHERE p.queue=? AND p.channel_id=? AND (NOT ? OR p.name IS NOT NULL)
        )
        SELECT id,name,workspace,model,remote,substr(title,1,96) AS title,phase,bd_id,updated_at FROM activity
        WHERE rank=1 AND (?='' OR matched>0 OR instr(lower(id||' '||coalesce(name,'')||' '||workspace||' '||coalesce(remote,'')),lower(?))
            OR instr(lower(replace(replace(name,'-',' '),'_',' ')),lower(?)))
        ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?
    ''', (query, queue, channel, bool(named), query, query, re.sub(r'[-_]+', ' ', query), PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
    return {'sessions': [dict(row) for row in rows[:PAGE_SIZE]], 'page': page, 'more': len(rows) > PAGE_SIZE}


def latest(conn, project):
    rows = conn.execute('''SELECT t.bd_id,t.phase,t.updated_at,substr(t.note,1,640) AS note
        FROM project_jobs j JOIN agent_tasks t ON t.key=j.task_key WHERE j.project_id=?
        ORDER BY t.updated_at DESC,t.key DESC''', (project['id'],))
    active, result = [], None
    for row in rows:
        if row['phase'] in ('queued', 'quota_wait', 'starting', 'running', 'finishing', 'stopping'):
            if len(active) < 4:
                active.append(f"{row['bd_id']} {row['phase']}")
        elif not result:
            result = dict(row)
        if result and len(active) == 4:
            break
    build = conn.execute('''SELECT d.*,t.bd_id FROM agent_deliverables d
        JOIN project_jobs j ON d.task_key=j.task_key JOIN agent_tasks t ON t.key=d.task_key
        WHERE j.project_id=? ORDER BY d.id DESC LIMIT 1''', (project['id'],)).fetchone()
    return {'session': project, 'active': active, 'result': result,
            'deliverable': dict(build) if build else None}


def worker_history(conn, key, *, page=1):
    """Rebuild from durable outcomes at launch, including work finished while queued."""
    if type(page) is not int or not 1 <= page <= 100000:
        raise ValueError('Invalid history page')
    rows = conn.execute('''SELECT t.key,t.bd_id,t.phase,t.description,t.note,a.checkpoint,a.report
        FROM project_jobs j JOIN agent_tasks t ON t.key=j.task_key
        LEFT JOIN agent_attempts a ON a.id=t.attempt_id
        WHERE j.project_id=(SELECT project_id FROM project_jobs WHERE task_key=?) AND t.key<>?
          AND t.phase NOT IN ('queued','quota_wait','starting','running','finishing','stopping')
        ORDER BY t.updated_at DESC,t.key DESC LIMIT 4 OFFSET ?''', (key, key, (page - 1) * 3)).fetchall()
    history = []
    for row in rows[:3]:
        report = json.loads(row['report'] or '{}')
        history.append({'task': row['bd_id'], 'request': row['description'][:1600], 'status': row['phase'],
                        'result': row['note'][:750], 'decisions': (report.get('memory') or row['checkpoint'] or '')[:2500]})
        build = conn.execute('''SELECT version,stage,artifact,sha256,revision,note FROM agent_deliverables
                                WHERE task_key=? ORDER BY id DESC LIMIT 1''',(row['key'],)).fetchone()
        if build:
            history[-1]['deliverable'] = dict(build)
    return {'history': history, 'more': len(rows) > 3}


def suggestions(store, queue, channel, *, brief=None):
    """Surface relevant projects in this conversation. Never choose a worker or grant access."""
    rows = store.conn.execute("""SELECT p.id,p.name,p.remote FROM project_sessions p JOIN project_jobs j
        ON p.id=j.project_id JOIN agent_tasks t ON j.task_key=t.key
        WHERE p.queue=? AND p.channel_id=? GROUP BY p.id ORDER BY max(t.updated_at) DESC""", (queue, channel))
    projects = list(rows)
    if not projects:
        return ''
    def words(text):
        return ' '.join(re.findall(r'\w+', text.lower().replace('_', ' ')))
    recent = [brief] if brief is not None else [
        row.get('content') or '' for row in store.state.get_recent_messages(channel, limit=2)]
    texts = [' ' + words(text) + ' ' for text in recent]
    # A project slug may join a pair of words (e.g. "mygame-tools" vs "My Game").
    tokens = set()
    for text in texts:
        parts = text.split()
        tokens.update(parts)
        tokens.update(a+b for a,b in zip(parts,parts[1:]) if min(len(a),len(b))>=2)
    matches = []
    for row in projects:
        name = row['name'] or ''
        keys = [words(row['id'])]
        if len(name) >= 4:
            keys.append(words(name))
        prefix = words(name).partition(' ')[0]
        if ((len(prefix)>=6 and prefix in tokens)
                or any(key and ' ' + key + ' ' in text for key in keys for text in texts)):
            label = (name + ' ' + row['id']).strip()
            matches.append(label + (f" (remote {row['remote']})" if row['remote'] else ''))
            if len(matches) == 3:
                break
    return '[Possible projects for wtask send: ' + ', '.join(matches) + ']' if matches else ''


def compact_result(report, verified):
    parts = [short(report['summary'], 210)]
    if report.get('validation'):
        parts.append('Validation: ' + report['validation'])
    if report.get('remaining'):
        parts.append('Remaining: ' + short(' / '.join(report['remaining']), 125))
    if report.get('verification'):
        parts.append(('Check passed: ' if verified else 'Reported check: ') + short(report['verification'][-1], 100))
    if report.get('artifacts'):
        path = report['artifacts'][0]
        parts.append('Artifact: ' + (path if len(path)<=140 else '…'+path[-139:]))
    return '\n'.join(parts)
