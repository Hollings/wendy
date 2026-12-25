"""Regression coverage for punctuation, bot commands and explicit opt-outs."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wendy import discord_client
from wendy.discord_client import WendyBot
from wendy.state import StateManager

CASES = [
    ("!!", False), ("!!! look at this", False), ("!?", False),
    ("! hello", False), ("!wow!", False), ("/text", False), ("/", False),
    ("hello", False), ("", False), (None, False),
    ("!spawn", True), ("!spawn worker please", True), ("!pause", True),
    ("!help\narguments", True), ("!other-bot arg", True),
    ("-", True), ("-ignore this", True), ("- !!", True),
]


@pytest.mark.parametrize("content,ignored", CASES)
@pytest.mark.parametrize("with_cursor", [False, True])
def test_inbox_filters_agree(tmp_path, content, ignored, with_cursor):
    sm = StateManager(tmp_path / "inbox.db")
    # Logger/import paths can cache commands too: filtering must work at read time.
    sm.insert_message(message_id=101, channel_id=42, guild_id=1, author_id=20,
                      author_nickname="tester", is_bot=False, content=content, timestamp=1000,
                      attachment_urls='["https://example.invalid/attachment.png"]')
    if with_cursor:
        sm.update_last_seen(42, 100)
    assert sm.count_unread_real_messages(42, 10) == int(not ignored)
    assert sm.has_pending_messages(42, 10) is (not ignored)
    assert bool(sm.fetch_messages(42, since_id=100 if with_cursor else None)) is (not ignored)
    if with_cursor:
        assert bool(sm.check_for_new_messages(42, 10, 9_000_000_000_000_000_000, 10)) is (not ignored)
    # Another thread/connection must get the same SQL function registration.
    assert asyncio.run(asyncio.to_thread(sm.count_unread_real_messages, 42, 10)) == int(not ignored)


def _message(content, mid=101, *, bot=False):
    return SimpleNamespace(id=mid, content=content, guild=SimpleNamespace(id=1),
                           author=SimpleNamespace(id=20, bot=bot, display_name="tester"),
                           channel=SimpleNamespace(id=42), attachments=[object()],
                           message_snapshots=[], mentions=[], _state=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("content,ignored", [(c, i) for c, i in CASES if c is not None])
@pytest.mark.parametrize("guild_logging", [False, True])
async def test_gateway_routes_attachments_and_only_invokes_own_commands(monkeypatch, tmp_path, content, ignored, guild_logging):
    monkeypatch.setattr(discord_client, 'state_manager', StateManager(tmp_path / 'state.db'))
    monkeypatch.setattr(discord_client, "ensure_shared_dirs", lambda: None)
    monkeypatch.setattr(discord_client, "parse_channel_configs", lambda: {42: {"name": "chat"}})
    monkeypatch.setattr(discord_client, "MESSAGE_LOGGER_GUILDS", {1} if guild_logging else set())
    bot = WendyBot()
    bot._connection.user = SimpleNamespace(id=10)
    bot._cache_message = Mock()
    bot._save_attachments = AsyncMock()
    async def during_download(*args):
        assert discord_client.state_manager.attachment_delivery_limit(42) == 101
    bot._save_attachments.side_effect = during_download
    bot.runtime.trigger = Mock()
    bot.invoke = AsyncMock()
    message = _message(content)
    try:
        await bot.on_message(message)
        assert bot._cache_message.call_count == int(guild_logging or not ignored)
        assert bot._save_attachments.await_count == int(not ignored)
        assert bot.runtime.trigger.call_count == int(not ignored)
        assert discord_client.state_manager.pending_attachment_downloads() == []
        assert bot.invoke.await_count == int(content.startswith(("!pause", "!help")))
        if bot.invoke.await_count:
            assert bot.invoke.call_args.args[0].valid
        # Preserve discord.py's rule that bots do not invoke Wendy's commands.
        bot.invoke.reset_mock()
        await bot.on_message(_message("!pause", bot=True))
        bot.invoke.assert_not_awaited()
    finally:
        await discord_client.commands.Bot.close(bot)


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("jq"), reason="Linux legacy hook")
def test_legacy_stop_hook_uses_same_filter(tmp_path):
    sm = StateManager(tmp_path / "inbox.db")
    sm.update_last_seen(42, 100)
    env = dict(os.environ, WENDY_DB_PATH=str(sm.db_path), WENDY_CHANNEL_ID="42",
               WENDY_BOT_USER_ID="10", WENDY_ENRICHMENT="0", PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    hook = Path(__file__).resolve().parents[1] / "config/hooks/unread_messages_stop_check.sh"

    def run():
        return subprocess.run(["bash", str(hook)], input='{"stop_hook_active":false}',
                              text=True, capture_output=True, env=env, check=True, timeout=10).stdout

    for i, content in enumerate(["!spawn a worker", "-ignore me"], 101):
        sm.insert_message(message_id=i, channel_id=42, guild_id=1, author_id=20,
                          author_nickname="tester", is_bot=False, content=content, timestamp=1000)
    assert run() == ""
    sm.insert_message(message_id=103, channel_id=42, guild_id=1, author_id=20,
                      author_nickname="tester", is_bot=False, content="!!", timestamp=1000)
    assert json.loads(run())["decision"] == "block"
    sm.reset_last_seen(42)
    assert run() == ""
