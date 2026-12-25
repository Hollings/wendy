"""Discord REST catchup must be insert-only and resume after partial failure."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from wendy import discord_client
from wendy.discord_client import _HISTORY_CHECKPOINT, WendyBot
from wendy.state import StateManager


async def test_history_catchup_preserves_archive_and_retries_partial_window(tmp_path, monkeypatch):
    state = StateManager(tmp_path / 'history.db')
    monkeypatch.setattr(discord_client, 'state_manager', state)
    base = discord_client.discord.utils.time_snowflake(discord_client.discord.utils.utcnow())
    key = _HISTORY_CHECKPOINT + '7'
    state.memory_set(key, base)
    state.update_last_seen(7, base + 10)

    def cache(message):
        state.insert_message(message.id, 7, 1, 42, 'user', False, message.content, 1)

    cache(SimpleNamespace(id=base + 2, content='existing original'))
    failing = True

    async def history(**kwargs):
        assert kwargs['oldest_first'] and kwargs['before'].id == base + 11
        yield SimpleNamespace(id=base + 1, content='missed message')
        yield SimpleNamespace(id=base + 2, content='do not overwrite this edit')
        if failing:
            raise TimeoutError()
        yield SimpleNamespace(id=base + 3, content='!spawn never replay')
        yield SimpleNamespace(id=base + 4, content='-opt out')
        yield SimpleNamespace(id=base + 5, content='', attachments=[object()])

    bot = SimpleNamespace(get_channel=lambda _: SimpleNamespace(history=history), _cache_message=Mock(side_effect=cache))
    with pytest.raises(TimeoutError):
        await WendyBot._fetch_missed_history(bot, 7, base + 10)
    assert state.has_archived_message(base + 1)
    assert state.memory_get(key) == base

    failing = False
    await WendyBot._fetch_missed_history(bot, 7, base + 10)
    assert state.memory_get(key) == base + 10
    assert state.get_last_seen(7) == base + 10
    assert bot._cache_message.call_count == 2
    assert [row['content'] for row in state.get_recent_messages(7)] == ['missed message', 'existing original', '']


async def test_resume_requests_same_catchup_path():
    bot = SimpleNamespace(_request_history_catchup=Mock())
    await WendyBot.on_resumed(bot)
    bot._request_history_catchup.assert_called_once_with()


async def test_unread_catchup_reuses_active_turn():
    from wendy.profiles import Profile
    from wendy.runtime import Runtime
    from wendy.turns import GenerationJob
    runtime = Runtime(Mock(), {7: {}}, Mock(), Profile(Mock()))
    runtime.active_jobs[7] = job = GenerationJob()
    bot = SimpleNamespace(whitelist_channels={7}, channel_configs={7: {"name": "main"}}, get_channel=lambda _: object(),
                          runtime=runtime)
    await WendyBot._startup_catchup(bot)
    assert job.new_message_pending
    assert runtime.active_jobs[7] is job
