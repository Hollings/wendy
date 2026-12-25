import json
import sqlite3
import time

import brain
import pytest
import task_board as board


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(brain, 'DB_PATH', tmp_path / 'db.sqlite')
    monkeypatch.setattr(brain, 'ORCHESTRATOR_LOGS_DIR', tmp_path)
    monkeypatch.setattr(board, 'CHANNELS', tmp_path / 'channels.json')
    board.CHANNELS.write_text('{"123":["9"]}')
    log = tmp_path / 'agent_chat-test_a.log'
    log.write_text('{"type":"system","subtype":"init"}\n{"type":"system","subtype":"thinking_tokens"}\n')
    c = sqlite3.connect(brain.DB_PATH)
    c.executescript("""
        CREATE TABLE agent_tasks(key,bd_id,queue,origin_channel,title,phase,created_at,updated_at,attempt_id,model,note,description);
        CREATE TABLE agent_attempts(id,task_key,model,status,started_at,ended_at,log_path,report,checkpoint);
        CREATE TABLE project_jobs(task_key,project_id,remote);
        CREATE TABLE project_sessions(id,name);
        CREATE TABLE channel_last_seen(channel_id INTEGER,last_message_id INTEGER);
        CREATE TABLE message_history(message_id INTEGER,channel_id INTEGER,author_id INTEGER,author_nickname,is_bot,is_webhook,content,timestamp,attachment_urls);
        CREATE TABLE scheduled_wakes(channel_id INTEGER,name,message,due_at INTEGER,interval_seconds INTEGER);
        CREATE TABLE notifications(id INTEGER PRIMARY KEY,channel_id INTEGER,type,source,title,payload,seen_by_wendy,created_at);
        INSERT INTO agent_tasks VALUES('chat:test','test','chat',123,'Test','succeeded','start','later','a','sol','','brief');
        INSERT INTO project_jobs VALUES('chat:test','session','build');
        INSERT INTO project_sessions VALUES('session','Session');
    """)
    report = json.dumps(dict(verified=True, memory='private', summary='Finished', verification=['tests passed']))
    c.execute("INSERT INTO agent_attempts VALUES('a','chat:test','astra','succeeded','start','end',?,?,'')",
              (str(log), report))
    c.commit()
    yield c
    c.close()


def test_scoped_messages_no_commands_webhooks_or_unread(db):
    mid = ((int(time.time()) - 60)*1000 - 1420070400000) << 22
    db.execute("INSERT INTO channel_last_seen VALUES(123,?)", (mid+6,))
    for i, (owner, body) in enumerate([(7,'hello'),(9,'ignored'),(7,'!ssh details'),(7,'-private'),
                                        (7,'webhook'),(7,'bot'),(7,'!! hello'),(7,'unread')]):
        db.execute("INSERT INTO message_history VALUES(?,123,?,'Tester',?,?,?,1,NULL)",
                   (mid+i, owner, i == 5, i == 4, body))
    db.commit()
    assert [m['text'] for m in board.index()['messages']] == ['!! hello','hello']
    board.CHANNELS.unlink()
    assert board.index()['messages'] == []


def test_task_and_attempt_separation(db):
    index = board.index()
    t = index['tasks'][0]
    assert t['model'] == 'astra' and t['finished'] == 'end' and t['count'] == 1
    assert t['project_name'] == 'Session' and t['remote'] == 'build' and t['channel'] == '123'
    assert 'private' not in str(index) and 'log_path' not in t
    assert board.detail('chat:test','other',None) is None
    detail = board.detail('chat:test','a',None)
    assert detail['brief'] == 'brief' and detail['verified'] and 'private' not in str(detail)
    db.execute("UPDATE agent_attempts SET log_path='outside/agent_chat-test_a.log'")
    db.commit()
    assert board.detail('chat:test','a',None)['missing']


def test_wakes_scoped_to_allowed_channels_and_scheduler(db):
    db.executemany("INSERT INTO scheduled_wakes VALUES (?,?,?,?,?)", [
        (123,'repeat','check again',1800000200,3600),
        (123,'once','remind me',1800000000,None),
        (456,'hidden','private',1800000000,None)])
    db.executemany("INSERT INTO notifications VALUES (?,?,?,?,?,?,?,'2026-12-15 10:11:40')", [
        (1,123,'scheduled_wake','wake_scheduler','repeat',json.dumps(dict(message='prior',failed=1,notes='private')),1),
        (2,456,'scheduled_wake','wake_scheduler','hidden','{"message":"private"}',1),
        (3,123,'scheduled_wake','other','wrong','{"message":"private"}',0),
        (4,123,'webhook','wake_scheduler','wrong','{"message":"private"}',1),
        (5,123,'scheduled_wake','wake_scheduler','bad','{',1)])
    db.commit()
    result = board.index()['wakes']
    assert [r['name'] for r in result['scheduled']] == ['once','repeat']
    assert result['scheduled'][1] == dict(channel='123',name='repeat',message='check again',
                                          ts=1800000200000,interval=3600)
    assert result['history'] == [dict(id=1,channel='123',name='repeat',message='prior',
                                     ts=1797329500000,handled=True,failed=True)]
    assert 'private' not in str(result)
    board.CHANNELS.unlink()
    assert board.index()['wakes'] is None


def test_build_history_and_reported_checks_are_distinct(db):
    db.execute('''CREATE TABLE agent_deliverables(id,task_key,attempt_id,version,stage,
                artifact,sha256,revision,note,created_at)''')
    for i, (key,attempt) in enumerate([('chat:test','a'),('chat:test','old'),('other','a2')]):
        db.execute("INSERT INTO agent_deliverables VALUES (?,?,?,'v1','accepted','app','digest','abc','ok','date')",
                   (i+1,key,attempt))
    db.execute("UPDATE agent_attempts SET report=?", (json.dumps(dict(
        verified=True,validation='build-only',remaining=['Device check'])),))
    db.commit()
    task = board.index()['tasks'][0]
    assert not task['verified'] and task['validation']=='build-only' and task['build_id']==1
    detail = board.detail('chat:test','a',None)
    assert detail['verified'] and [b['id'] for b in detail['deliverables']]==[1]


def test_wakes_bound_history_keep_unhandled_and_survive_old_schema(db, monkeypatch):
    monkeypatch.setattr(board, 'WAKE_HISTORY', 2)
    db.executemany("""INSERT INTO notifications VALUES (?,123,'scheduled_wake','wake_scheduler',
        'test','{"message":"hi"}',?,'2026-12-15 10:11:40')""", [(1,0),(2,1),(3,1),(4,1)])
    db.commit()
    wakes = board.index()['wakes']
    assert wakes['more'] and [r['id'] for r in wakes['history']] == [1,4,3]
    assert not wakes['history'][0]['handled']
    db.execute('DROP TABLE scheduled_wakes')
    db.commit()
    assert board.index()['wakes'] is None


def test_bounded_log_pages_partial_line_and_private_notes(tmp_path):
    path = tmp_path / 'log'
    rows = [dict(type='assistant',message={'content':[dict(name='Finish',input={'memory':'private','n':i})]})
            for i in range(20)]
    path.write_bytes(b''.join(json.dumps(r).encode()+b'\n' for r in rows) + b'{"type":')
    cursor, records = None, []
    while cursor != 0:
        cursor, _, page, _ = board._window(path, cursor, 240)
        records = page + records
    assert len(records) == 20 and len({r['cursor'] for r in records}) == 20
    assert 'private' not in str(records)


def test_older_log_messages_can_be_strings():
    line = board._record(b'{"type":"system","message":"Preparing project"}')
    assert board._preview(line['event']) == ['system', 'Preparing project']
