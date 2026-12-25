"""Delivery boundaries and preferences through the real authenticated HTTP API."""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from wendy import api_server, paths, task_auth
from wendy.environment import preferences
from wendy.platforms import discord as delivery
from wendy.profiles import Profile, Tool
from wendy.state import StateManager
from wendy.turns import GenerationJob, TurnPhase, TurnStore, current_turn


@pytest.fixture
async def conversation(tmp_path, monkeypatch):
    state = StateManager(tmp_path / 'state.db')
    state.insert_message(message_id=101, channel_id=7, guild_id=1, author_id=42,
                         author_nickname='reader', is_bot=False, content='unseen private message', timestamp=1)
    state.update_last_seen(7, 100)
    send = AsyncMock(return_value=SimpleNamespace(id=102, content='reply', attachments=[]))
    job = GenerationJob(phase=TurnPhase.RUNNING)
    TurnStore(state).begin(7, job.turn_id)
    profile = Profile(lambda *_: "test", tools=frozenset({Tool.ENVIRONMENT}))
    bot = SimpleNamespace(state=state, bot_id=10, profile=profile, get_outbound=lambda cid: delivery.DiscordChannel(SimpleNamespace(send=send), cid, state),
                          configs={7: {"name":"chat"}}, active_jobs={7:job})
    monkeypatch.setattr(api_server, 'state_manager', state)
    monkeypatch.setattr(delivery, '_save_bot_message', lambda *args: None)
    monkeypatch.setattr(paths, 'find_attachments_for_message', lambda *args: [])
    context = current_turn.set(job.turn_id)
    token = task_auth.issue(role='controller', channel_id=7, active=True)
    current_turn.reset(context)
    client = TestClient(TestServer(api_server.create_app(bot)), headers={'Authorization': f'Bearer {token}'})
    await client.start_server()
    try:
        yield state, client, token, send
    finally:
        task_auth.revoke(token)
        await client.close()


async def test_manual_send_notice_and_stop_never_read_messages(conversation):
    state, client, token, send = conversation
    response = await client.post('/api/send_message', json={'channel_id': 7, 'content': 'reply'})
    body = await response.json()
    assert body['unread_pending'] and 'unseen private message' not in json.dumps(body)
    assert state.get_last_seen(7) == 100
    send.assert_not_awaited()
    notice = await (await client.post('/api/message_delivery', json={'hook': 'PostToolUse'})).json()
    assert 'Unread messages' in notice['observation'] and 'unseen private message' not in json.dumps(notice)
    assert await (await client.post('/api/message_delivery', json={'hook': 'Stop'})).json() == {}
    await client.post('/api/send_message', json={'channel_id': 7, 'content': 'reply', 'force': True})
    assert state.get_last_seen(7) == 100
    send.assert_awaited_once()
    messages = await (await client.get('/api/check_messages/7')).json()
    assert messages['messages'][0]['content'] == 'unseen private message'
    assert state.get_last_seen(7) == 101


async def test_auto_is_opt_in_acknowledged_retriable_and_reversible(conversation):
    state, client, token, _ = conversation
    await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'})
    assert preferences(state, 7)['messages'] == 'auto'
    assert preferences(state, 8)['messages'] == 'manual'
    first = await (await client.post('/api/message_delivery', json={'hook': 'PostToolUse'})).json()
    assert 'unseen private message' in first['observation']
    assert state.get_last_seen(7) == 100  # Lost HTTP response cannot silently consume it.
    again = await (await client.post('/api/message_delivery', json={'hook': 'PostToolUse'})).json()
    assert first == again
    await client.post('/api/message_delivery', json={'ack': first['delivery_id']})
    assert state.get_last_seen(7) == 101
    state.update_last_seen(7, 100)  # A failed model turn restores its checkpoint.
    await client.post('/api/environment', json={'command': 'messages', 'value': 'manual'})
    result = await (await client.post('/api/message_delivery', json={'hook': 'UserPromptSubmit'})).json()
    assert 'unseen private message' not in json.dumps(result)
    assert state.get_last_seen(7) == 100
    assert preferences(StateManager(state.db_path), 7)['messages'] == 'manual'


async def test_environment_rejects_worker_cross_channel_and_idle_capabilities(conversation):
    _, client, token, _ = conversation
    assert (await client.post('/api/environment', json={'channel_id': 8, 'command': 'status'})).status == 403
    worker = task_auth.issue(role='worker', task_key='coding:a')
    try:
        assert (await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'},
                                  headers={'Authorization': f'Bearer {worker}'})).status == 403
    finally:
        task_auth.revoke(worker)
    task_auth.lookup(token)['active'] = False
    assert (await client.post('/api/environment', json={'command': 'status'})).status == 403


async def test_real_hook_and_wenv_helper_deliver_and_ack(conversation):
    state, client, token, _ = conversation
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, 'WENDY_API_TOKEN': token, 'WENDY_PROXY_PORT': str(client.server.port)}
    env.pop('WENDY_ENRICHMENT', None)
    proc = await asyncio.create_subprocess_exec(sys.executable, str(root / 'bin/wenv'), 'messages', 'auto',
                                                env=env, stdout=asyncio.subprocess.PIPE)
    await proc.communicate()
    assert proc.returncode == 0
    proc = await asyncio.create_subprocess_exec(sys.executable, str(root / 'config/hooks/conversation_delivery.py'),
                                                env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    output, _ = await proc.communicate(b'{"hook_event_name":"UserPromptSubmit"}')
    assert proc.returncode == 0
    assert 'unseen private message' in json.loads(output)['hookSpecificOutput']['additionalContext']
    assert state.get_last_seen(7) == 101


async def test_slow_image_cannot_be_consumed_or_skipped_by_later_messages(conversation, monkeypatch, tmp_path):
    state, client, _, _ = conversation
    state.begin_attachment_download(7, 101)
    state.update_message_attachments(101, '["https://example.invalid/photo.jpg"]')
    state.insert_message(message_id=102, channel_id=7, guild_id=1, author_id=43,
                         author_nickname='second', is_bot=False, content='later text', timestamp=2)
    await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'})
    assert await (await client.post('/api/message_delivery', json={'hook': 'UserPromptSubmit'})).json() == {}
    assert (await (await client.get('/api/check_messages/7')).json())['messages'] == []
    assert not state.has_pending_messages(7, 10)  # No pointless follow-up while downloading.
    assert state.count_unread_real_messages(7, 10) == 0
    # Even a stale acknowledgement cannot move the cursor past the image.
    state.update_last_seen(7, 102)
    assert state.get_last_seen(7) == 100
    photo = tmp_path / 'photo.jpg'
    photo.write_bytes(b'ready')
    monkeypatch.setattr(paths, 'find_attachments_for_message', lambda mid, _: [str(photo)] if mid == 101 else [])
    state.finish_attachment_download(101)
    delivery = await (await client.post('/api/message_delivery', json={'hook': 'PostToolUse'})).json()
    transcript = delivery["observation"]
    assert transcript.index("id:101") < transcript.index("id:102")
    assert f"attachment: {photo}" in transcript
    assert state.get_last_seen(7) == 100
    await client.post('/api/message_delivery', json={'ack': delivery['delivery_id']})
    assert state.get_last_seen(7) == 102


@pytest.mark.parametrize("provider", ["chatgpt-fallback", "chatgpt-trial"])
async def test_fallback_can_recheck_automatically_delivered_image_only_message(conversation, monkeypatch, tmp_path, provider):
    state, client, token, _ = conversation
    state.update_message_content(101, '')
    photo = str(tmp_path / 'photo.png')
    monkeypatch.setattr(paths, 'find_attachments_for_message', lambda mid, _: [photo] if mid == 101 else [])
    await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'})
    context = current_turn.set(task_auth.lookup(token)['turn_id'])
    token = task_auth.issue(role='controller', channel_id=7, provider=provider)
    current_turn.reset(context)
    headers = {'Authorization': f'Bearer {token}'}
    try:
        response = await client.post('/api/message_delivery', json={'hook': 'UserPromptSubmit'}, headers=headers)
        delivery = await response.json()
        await client.post('/api/message_delivery', json={'ack': delivery['delivery_id']}, headers=headers)
        assert state.get_last_seen(7) == 101

        # Another capability, history lookup, or peek must not take the recheck.
        assert not (await (await client.get('/api/check_messages/7')).json())['messages']
        assert not (await (await client.get('/api/check_messages/7?peek=true', headers=headers)).json())['messages']
        history = await (await client.get('/api/check_messages/7?count=1', headers=headers)).json()
        assert not history['messages'][0].get('already_delivered')

        response = await client.get('/api/check_messages/7', headers=headers)
        [message] = (await response.json())['messages']
        assert message['message_id'] == 101 and message['content'] == ''
        assert message['attachments'] == [photo] and message['already_delivered']
        assert 'Inspect the listed file' in message['attachment_note']
        assert state.get_last_seen(7) == 101
        assert not (await (await client.get('/api/check_messages/7', headers=headers)).json())['messages']
    finally:
        task_auth.revoke(token)


async def test_multiple_downloads_hold_order_and_only_their_channel(conversation):
    state, _, _, _ = conversation
    state.begin_attachment_download(7, 101)
    state.begin_attachment_download(7, 103)
    state.insert_message(message_id=103, channel_id=7, guild_id=1, author_id=42,
                         author_nickname='reader', is_bot=False, content='second image', timestamp=3)
    state.insert_message(message_id=104, channel_id=8, guild_id=1, author_id=42,
                         author_nickname='reader', is_bot=False, content='other channel', timestamp=4)
    state.finish_attachment_download(103)  # Later image downloads faster.
    assert state.fetch_messages(7, since_id=100) == []
    assert state.fetch_messages(8)[0]['message_id'] == 104
    state.finish_attachment_download(101)
    assert [m['message_id'] for m in state.fetch_messages(7, since_id=100)] == [103, 101]


async def test_failed_download_remains_visibly_attached(conversation):
    state, client, _, _ = conversation
    state.begin_attachment_download(7, 101)
    state.update_message_attachments(101, '["https://example.invalid/photo.jpg"]')
    state.finish_attachment_download(101)
    messages = (await (await client.get('/api/check_messages/7')).json())['messages']
    assert messages[0]['attachment_urls'] == ['https://example.invalid/photo.jpg']
    assert 'Do not assume no file' in messages[0]['attachment_note']


async def test_history_inspection_does_not_skip_unread_inbox(conversation):
    state, client, _, _ = conversation
    for mid in range(102, 125):
        state.insert_message(message_id=mid, channel_id=7, guild_id=1, author_id=42,
                             author_nickname='reader', is_bot=False, content=str(mid), timestamp=mid)
    recent = (await (await client.get('/api/check_messages/7?count=3')).json())['messages']
    assert [m['message_id'] for m in recent] == [122, 123, 124]
    assert state.get_last_seen(7) == 100
    page = await (await client.get('/api/check_messages/7')).json()
    assert [m['message_id'] for m in page['messages']] == list(range(101, 111))
    assert page['more_pending'] == 14


async def test_attachment_fence_survives_restart_and_is_recovered(conversation, monkeypatch):
    from wendy import discord_client
    from wendy.discord_client import WendyBot

    state, _, _, _ = conversation
    state.begin_attachment_download(7, 101)
    reopened = StateManager(state.db_path)
    assert reopened.pending_attachment_downloads() == [{'channel_id': 7, 'message_id': 101}]
    assert reopened.fetch_messages(7, since_id=100) == []
    monkeypatch.setattr(discord_client, 'state_manager', reopened)
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=SimpleNamespace(id=101)))
    save = AsyncMock()
    bot = SimpleNamespace(get_channel=lambda _: channel, channel_configs={7: {'name': 'test'}},
                          _cache_message=lambda *args, **kwargs: None, _save_attachments=save)
    await WendyBot._recover_attachment_downloads(bot)
    channel.fetch_message.assert_awaited_once_with(101)
    save.assert_awaited_once()
    assert reopened.pending_attachment_downloads() == []
    assert reopened.fetch_messages(7, since_id=100)[0]['message_id'] == 101


async def test_history_helpers_preserve_inbox_and_scope(conversation):
    state, client, token, _ = conversation
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "WENDY_CHANNEL_ID": "7", "WENDY_API_TOKEN": token,
           "WENDY_PROXY_PORT": str(client.server.port), "NO_PROXY": "127.0.0.1,localhost"}
    async def tool(name, *args):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(root / "bin" / name), *args, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        output, error = await asyncio.wait_for(proc.communicate(), timeout=15)
        assert proc.returncode == 0, error.decode()
        return output.decode()

    import time
    now = int(time.time())
    for mid, cid, body in [(102, 8, "unrelated"), (103, 7, "50%_Matches" + "x" * 700),
                           (104, 7, "follow-up"), (105, 7, "-hidden")]:
        state.insert_message(mid, cid, 1, 42, "Reader", False, body, now)
    state.update_message_attachments(104, '["https://example.invalid/file"]')
    output = await tool("history-search", "50%_matches", "--from", "reader", "--last", "2h", "--context", "2")
    assert "unrelated" not in output and "hidden" not in output
    assert output.index("id:101") < output.index("id:103") < output.index("id:104")
    assert "msgs --id 103" in output and "> [" in output
    assert "x" * 700 in await tool("msgs", "--id", "103")
    assert "unrelated" not in await tool("msgs", "--id", "102")
    files = json.loads(await tool("msgs", "--files", "--json"))
    assert [m["message_id"] for m in files["messages"]] == [104]
    assert state.get_last_seen(7) == 100
    assert "x" * 700 in await tool("msgs")
    assert state.get_last_seen(7) == 104
    assert (await tool("msg", "reply")).strip() == "Sent #102"
    assert "Delivered text: reply" in await tool("msg", "different")
    assert json.loads(await tool("msg", "--json", "reply"))["message_id"] == 102


async def test_inbox_prompt_tracks_current_conversation(conversation, monkeypatch):
    from wendy import prompt, state
    from wendy.environment import configure
    saved, *_ = conversation
    monkeypatch.setattr(state, 'state', saved)
    assert 'Manual inbox' in prompt.inbox_prompt(7)
    configure(saved, 7, 'messages', 'auto')
    assert 'Auto inbox' in prompt.inbox_prompt(7)
    assert 'Manual inbox' in prompt.inbox_prompt(8)
    assert 'msgs -n 20' in prompt.inbox_prompt(7, was_compacted=True)


async def test_late_hint_once_without_displacing_delivery(conversation):
    import time

    from wendy.cli import timed_prompt
    from wendy.environment import configure
    saved, client, token, _ = conversation
    configure(saved, 7, 'messages', 'auto')
    scope = task_auth.lookup(token)
    async def boundary(hook='PostToolUse'):
        return await (await client.post('/api/message_delivery', json={'hook': hook})).json()
    scope['turn_clock'] = (time.monotonic() - 3550, 3600)
    delivery = await boundary()
    assert 'unseen private message' in delivery['observation']
    assert (await boundary()) == delivery
    await client.post('/api/message_delivery', json={'ack': delivery['delivery_id']})
    assert await boundary('Stop') == {}
    assert 'deadline' in (await boundary())['observation']
    assert await boundary() == {}
    assert saved.get_last_seen(7) == 101
    assert timed_prompt('hello', token, 120).endswith('UTC]\nhello')
    assert scope['turn_clock'][1] == 120
    assert await boundary() == {}


async def test_delayed_ack_cannot_rewind_newer_manual_read(conversation):
    saved, client, _, _ = conversation
    await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'})
    staged = await (await client.post('/api/message_delivery', json={'hook': 'UserPromptSubmit'})).json()
    saved.insert_message(102, 7, 1, 42, 'friend', False, 'newer', 2)
    assert (await client.get('/api/check_messages/7')).status == 200
    assert (await client.post('/api/message_delivery', json={'ack': staged['delivery_id']})).status == 200
    assert saved.get_last_seen(7) == 102


async def test_failed_ack_retries_same_delivery_and_rolls_back_cursor(conversation):
    saved, client, _, _ = conversation
    saved.materialize_task_notification(19, 7, 'build complete')
    await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'})
    async def observe():
        return await (await client.post('/api/message_delivery', json={'hook': 'UserPromptSubmit'})).json()
    staged = await observe()
    conn = saved._get_conn()
    conn.execute("CREATE TRIGGER blocked BEFORE UPDATE OF delivered ON message_history BEGIN SELECT RAISE(ABORT, 'busy'); END")
    ack = {'ack': staged['delivery_id']}
    assert (await client.post('/api/message_delivery', json=ack)).status == 503
    assert saved.get_last_seen(7) == 100
    assert await observe() == staged
    conn.execute('DROP TRIGGER blocked')
    assert (await client.post('/api/message_delivery', json=ack)).status == 200
    assert not saved.has_pending_messages(7, 999)
    saved.rollback_delivered_synthetics(7)
    assert saved.has_pending_messages(7, 999)


async def test_failed_read_is_not_empty_inbox(conversation, monkeypatch):
    saved, client, _, _ = conversation
    def fail(*args, **kwargs):
        raise OSError('disk error')
    monkeypatch.setattr(saved, 'fetch_messages', fail)
    assert (await client.get('/api/check_messages/7')).status == 503
    await client.post('/api/environment', json={'command': 'messages', 'value': 'auto'})
    assert (await client.post('/api/message_delivery', json={'hook': 'UserPromptSubmit'})).status == 503
    assert saved.get_last_seen(7) == 100


async def test_controller_scope_checks_route_and_body_independently(conversation):
    saved, client, _, send = conversation
    assert (await client.get('/api/check_messages/8', json={'channel_id': 7})).status == 403
    assert (await client.post('/api/send_message', data='{"channel_id":8,"content":"x"}')).status == 403
    assert (await client.post('/api/send_message', json=[])).status == 400
    assert saved.get_last_seen(7) == 100
    send.assert_not_awaited()


async def test_page_survives_unread_count_failure(conversation, monkeypatch):
    saved, client, _, _ = conversation
    def fail(*args):
        raise OSError('unavailable')
    monkeypatch.setattr(saved, 'count_unread_real_messages', fail)
    page = await (await client.get('/api/check_messages/7?limit=1')).json()
    assert page['messages'][0]['message_id'] == saved.get_last_seen(7) == 101
    assert page['more_pending']
