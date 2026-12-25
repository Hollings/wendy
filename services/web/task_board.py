"""Authenticated, read-only board projections. Never select worker memory or credentials."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import brain

# Only explicitly configured channels can contribute inbound messages and wakes.
CHANNELS = Path(__file__).with_name('board_channels.json')
WAKE_HISTORY = 100
PAGE = 256 * 1024
COUNT_LIMIT = 4 * 1024 * 1024
CLOSED = {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'}


def _connect():
    db = sqlite3.connect(brain.DB_PATH.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def _channels():
    try:
        config = json.loads(CHANNELS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(config, dict):
        return {}
    return {cid: ignored for cid, ignored in config.items() if cid.isdigit() and isinstance(ignored, list)}


def _incoming(db, now, channels):
    messages = []
    for channel, ignored in channels.items():
        rows = db.execute("""
            SELECT message_id, author_id, author_nickname, timestamp, substr(content,1,4000) AS text,
                   attachment_urls IS NOT NULL AS attachment
            FROM message_history WHERE channel_id=? AND is_bot=0 AND is_webhook=0 AND author_id>0
              AND message_id <= (SELECT last_message_id FROM channel_last_seen WHERE channel_id=?)
              AND message_id >= ? ORDER BY message_id DESC LIMIT 50
        """, (channel, channel, max(0, int(now - 86400)*1000 - 1420070400000) << 22))
        for row in rows:
            text = row['text'] or ''
            if (str(row['author_id']) in ignored or re.match(r'^(-|![A-Za-z][A-Za-z0-9_-]*(?=\s|$))', text)
                    or not (text.strip() or row['attachment'])):
                continue
            messages.append(dict(id=str(row['message_id']), channel=channel, author=row['author_nickname'],
                                 ts=(row['message_id'] >> 22) + 1420070400000, text=text,
                                 attachment=bool(row['attachment'])))
    return messages


def _wakes(db, channels):
    if not channels or db.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
                                    AND name IN ('scheduled_wakes','notifications')""").fetchone()[0] != 2:
        return None
    ids = tuple(channels)
    marks = ','.join('?' for _ in ids)
    scheduled = db.execute(f"""
        SELECT CAST(channel_id AS TEXT) AS channel, name, substr(message,1,4001) AS message,
               due_at * 1000 AS ts, interval_seconds AS interval
        FROM scheduled_wakes WHERE channel_id IN ({marks}) ORDER BY due_at, channel_id, name
    """, ids)
    # Pending reminders stay visible even if many newer occurrences have been handled.
    query = f"""
        SELECT id, CAST(channel_id AS TEXT) AS channel, title AS name, payload,
               CAST(strftime('%s',created_at) AS INTEGER) * 1000 AS ts
        FROM notifications WHERE source='wake_scheduler' AND type='scheduled_wake'
          AND channel_id IN ({marks}) AND seen_by_wendy=? ORDER BY id DESC
    """
    handled = db.execute(query + ' LIMIT ?', (*ids, 1, WAKE_HISTORY + 1)).fetchall()
    history = []
    for seen, rows in ((False, db.execute(query, (*ids, 0))), (True, handled[:WAKE_HISTORY])):
        for row in rows:
            payload = _report(row['payload'])
            message = payload.get('message')
            if not row['ts'] or not isinstance(message, str):
                continue
            history.append(dict(id=row['id'], channel=row['channel'], name=row['name'],
                                ts=row['ts'], message=message[:4001], handled=seen,
                                failed=bool(payload.get('failed'))))
    return dict(scheduled=[dict(r) for r in scheduled], history=history, more=len(handled) > WAKE_HISTORY)


def _log(attempt):
    if not attempt or not attempt['log_path']:
        return None
    # Validate the stored filename and the mount independently of request parameters.
    path = Path(attempt['log_path'])
    if (path.parent != brain.ORCHESTRATOR_LOGS_DIR or path.is_symlink()
            or not re.fullmatch(r'agent_[\w-]+\.log', path.name) or not path.is_file()):
        return None
    return path


def _content(event):
    message = event.get('message')
    return message.get('content') if isinstance(message, dict) else message


def _record(raw):
    try:
        item = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(item, dict):
        return None
    event = item.get('event', item)
    if not isinstance(event, dict) or not isinstance(event.get('type'), str) or event['type'] in ('stream_event', 'ping'):
        return None
    if event.get('type') == 'content_block_delta' or (event.get('type') == 'system' and event.get('subtype') == 'thinking_tokens'):
        return None
    info = event.get('rate_limit_info')
    if (event.get('type') == 'rate_limit_event' and isinstance(info, dict)
            and info.get('status') in ('allowed', 'allowed_warning') and not info.get('isUsingOverage')):
        return None
    # Finish may contain private session notes. Preserve the report but omit those notes.
    content = _content(event)
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and isinstance(block.get('input'), dict):
            block['input'].pop('memory', None)
    return dict(event=event, ts=item.get('ts') or item.get('timestamp') or event.get('timestamp'))


def _window(path, end, budget):
    """Page backwards on complete lines. For very long records read up to 1 MiB extra."""
    skipped = False
    with path.open('rb') as handle:
        size = handle.seek(0, 2)
        end = min(end, size) if end is not None else size
        start = max(0, end-budget)
        if start:
            handle.seek(start-1)
            if handle.read(1) != b'\n':
                prefix = min(start, 1024*1024)
                handle.seek(start-prefix)
                data = handle.read(prefix)
                last = data.rfind(b'\n')
                if last >= 0 or prefix == start:
                    start = start-prefix+last+1
                else:
                    # Skip a middle fragment. The earlier page will drop its incomplete tail.
                    skipped = True
                    handle.seek(start)
                    start += len(handle.readline(end-start))
                    if start == end:
                        return max(0, end-budget), end, [], True
        handle.seek(start)
        data = handle.read(end-start)
    lines = []
    pos = start
    for raw in data.split(b'\n')[:-1]:
        record = _record(raw)
        if record:
            lines.append(dict(record, cursor=pos))
        pos += len(raw)+1
    return start, pos, lines, skipped


def _preview(event):
    content = _content(event)
    if isinstance(content, list):
        for b in reversed(content):
            if not isinstance(b, dict):
                continue
            args = b['input'] if isinstance(b.get('input'), dict) else {}
            if b.get('name'):
                text = next((args[k] for k in ('command', 'file_path', 'path', 'question', 'summary', 'query',
                                               'description') if args.get(k)), '')
                return [str(b['name'])[:40], str(text)[:200]]
            if b.get('type') == 'tool_result':
                return ['Error' if b.get('is_error') else 'Result', str(b.get('content') or 'Done')[:200]]
            if b.get('text'):
                return ['Update', str(b['text'])[:200]]
    return [str(event.get('subtype') or event.get('type'))[:40], content[:200] if isinstance(content, str) else '']


@lru_cache(maxsize=256)
def _stats(path, inode, size, modified):
    start, _, records, skipped = _window(path, size, COUNT_LIMIT)
    preview = next((_preview(r['event']) for r in reversed(records)
                    if r['event'].get('subtype') != 'provider_usage'), None)
    return dict(count=len(records), partial=bool(start or skipped), preview=preview)


def _summary(row):
    path = _log(row)
    if path:
        try:
            stat = path.stat()
            return _stats(path, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except OSError:
            pass
    return {}


def _report(data):
    try:
        result = json.loads(data or '{}')
        return result if isinstance(result, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _has_builds(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_deliverables'").fetchone()


def index():
    now = time.time()
    channels = _channels()
    with closing(_connect()) as db:
        # Read both sides of a firing in one snapshot, including the next recurring deadline.
        db.execute('BEGIN')
        rows = db.execute("""
            SELECT t.key,t.bd_id AS id,t.queue AS _channel,CAST(t.origin_channel AS TEXT) AS channel,
                   substr(t.title,1,240) AS title,t.phase,t.created_at,t.updated_at,
                   t.attempt_id,coalesce(a.model,t.model) AS model,a.started_at,a.ended_at,
                   a.log_path,a.report,substr(t.note,1,500) AS note,p.id AS project,p.name AS project_name,j.remote
            FROM agent_tasks t LEFT JOIN agent_attempts a ON t.attempt_id=a.id AND a.task_key=t.key
            LEFT JOIN project_jobs j ON t.key=j.task_key LEFT JOIN project_sessions p ON p.id=j.project_id
            ORDER BY t.created_at DESC
        """).fetchall()
        messages = _incoming(db, now, channels)
        wakes = _wakes(db, channels)
        builds = dict(db.execute('SELECT attempt_id, max(id) FROM agent_deliverables GROUP BY attempt_id')) if _has_builds(db) else {}
    tasks = []
    for row in rows:
        task = dict(row)
        report = _report(task.pop('report'))
        task.pop('log_path')
        task['build_id'] = builds.get(row['attempt_id'])
        task['validation'] = report.get('validation')
        task['verified'] = (report.get('verified') is True and row['phase'] == 'succeeded'
                            and not report.get('remaining') and task['validation'] != 'build-only')
        note = task.pop('note')
        task['summary'] = str(report.get('summary') or note or '')[:500]
        diff = report.get('diff')
        if isinstance(diff, dict) and all(type(diff.get(k)) is int and diff[k] >= 0 for k in ('added', 'removed')):
            task['diff'] = {k: diff[k] for k in ('added', 'removed')}
        task['finished'] = (row['ended_at'] or row['updated_at']) if row['phase'] in CLOSED else None
        task.update(_summary(row))
        tasks.append(task)
    return dict(tasks=tasks, messages=messages, wakes=wakes, now=int(now*1000))


def detail(key, attempt, before):
    with closing(_connect()) as db:
        task = db.execute('SELECT attempt_id,substr(description,1,32000) AS brief FROM agent_tasks WHERE key=?',
                          (key,)).fetchone()
        if not task:
            return None
        attempts = db.execute("""
            SELECT id,model,status,started_at,ended_at FROM agent_attempts
            WHERE task_key=? ORDER BY rowid DESC
        """, (key,)).fetchall()
        selected = attempt or task['attempt_id']
        row = db.execute('SELECT log_path,report,checkpoint FROM agent_attempts WHERE task_key=? AND id=?',
                         (key, selected)).fetchone()
        if attempt and not row:
            return None
        builds = [dict(r) for r in db.execute('''SELECT id,version,stage,artifact,sha256,revision,note,created_at
            FROM agent_deliverables WHERE task_key=? AND attempt_id=? ORDER BY id DESC''',
            (key,selected))] if _has_builds(db) else []
    report = _report(row['report'] if row else None)
    result = dict(brief=task['brief'], attempt=selected, attempts=[dict(a) for a in attempts], deliverables=builds,
                  checkpoint=(row['checkpoint'] or '')[:2000] if row else '',
                  summary=str(report.get('summary') or '')[:32000], verified=report.get('verified') is True,
                  frames=[], before=0, missing=True)
    for field in ('verification', 'artifacts', 'remaining'):
        entries = report.get(field)
        result[field] = [s[:2048] for s in entries[:32] if isinstance(s, str)] if isinstance(entries, list) else []
    path = _log(row)
    if path:
        try:
            start, _, frames, skipped = _window(path, before, PAGE)
            result.update(frames=frames, before=start, missing=False, skipped=skipped)
            result.update(_summary(row))
        except OSError:
            pass
    return result
