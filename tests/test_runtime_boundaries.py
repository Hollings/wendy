"""Regression checks for module boundaries and compatibility with existing installations."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wendy import discord_client, discord_commands, model_stream, prompt
from wendy.conversation import launch_turn
from wendy.schema import CORE_SCHEMA, initialize_schema
from wendy.turns import GenerationJob


def test_upgrade_preserves_existing_data_and_is_repeatable():
    conn = sqlite3.connect(':memory:')
    try:
        legacy = CORE_SCHEMA.replace('    thread_name TEXT,', '').replace('    delivered INTEGER DEFAULT 0,', '')
        conn.executescript(legacy)
        conn.execute("INSERT INTO thread_registry(thread_id,parent_channel_id,folder_name) VALUES(1,2,'thread')")
        for _ in range(2):
            initialize_schema(conn)
        assert conn.execute('SELECT folder_name,thread_name FROM thread_registry').fetchone() == ('thread', None)
        assert 'delivered' in {r[1] for r in conn.execute('PRAGMA table_info(message_history)')}
    finally:
        conn.close()


def test_launch_failure_keeps_previous_owner():
    previous = GenerationJob()
    jobs = {7: previous}
    loop = SimpleNamespace(create_task=Mock(side_effect=RuntimeError('closed')))
    with pytest.raises(RuntimeError, match='closed'):
        launch_turn(jobs, 7, GenerationJob(), AsyncMock()(), loop=loop)
    assert jobs[7] is previous
    assert GenerationJob().pending_sends is not previous.pending_sends


async def test_discord_commands_and_stamped_version(monkeypatch, tmp_path):
    monkeypatch.setattr(discord_client, 'ensure_shared_dirs', lambda: None)
    monkeypatch.setattr(discord_client, 'parse_channel_configs', lambda: {})
    stamp = tmp_path / 'version'
    stamp.write_text('abc123')
    monkeypatch.setattr(discord_commands, '_VERSION_FILE', stamp)
    bot = discord_client.WendyBot()
    try:
        assert {'clear','resume','version','session','system','pause','unpause','lunchtime','endlunch'} <= set(bot.all_commands)
        ctx = SimpleNamespace(send=AsyncMock())
        await bot.get_command('version').callback(ctx)
        ctx.send.assert_awaited_once_with('`abc123`')
    finally:
        await discord_client.commands.Bot.close(bot)


async def test_thread_compaction_is_scoped_to_session(monkeypatch, tmp_path):
    monkeypatch.setattr(prompt, 'channel_dir', lambda name: tmp_path / name)
    monkeypatch.setattr(prompt, 'reminder', lambda *args: '')
    monkeypatch.setattr(prompt, 'get_context_roster_for_nudge', lambda _: '')
    monkeypatch.setattr(prompt, 'inbox_prompt', lambda _, **kwargs: prompt.build_nudge_prompt(**kwargs))
    (tmp_path / 'parent').mkdir()
    flag = tmp_path / 'parent/.compacted_one'
    flag.touch()
    async def build(sid):
        return await prompt.turn_prompt(7, 'thread', 'parent', sid, is_thread=True,
                                        thread_name='testing', beads_enabled=False)
    assert 'compacted' not in await build('two')
    assert 'compacted' in await build('one')
    assert 'compacted' not in await build('one')


def test_stream_retention_keeps_whole_latest_events(tmp_path, monkeypatch):
    log = tmp_path / 'stream.jsonl'
    monkeypatch.setattr(model_stream, 'STREAM_LOG_FILE', log)
    monkeypatch.setattr(model_stream, 'MAX_STREAM_LOG_LINES', 2)
    log.write_bytes(b'first\nsecond\nthird\n')
    model_stream.trim_stream_log()
    model_stream.trim_stream_log()
    assert log.read_bytes() == b'second\nthird\n'
