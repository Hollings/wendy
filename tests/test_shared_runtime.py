"""Black-box checks against both installed adapters. No provider or external network."""
import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from wendy import api_server, config, discord_client, inbox, task_auth
from wendy.installation import Installation
from wendy.model_stream import ClaudeCliError
from wendy.notifications import Notifications
from wendy.platforms.archive import Archive
from wendy.platforms.remote import Host
from wendy.profiles import Profile, Tool, chat_profile
from wendy.runtime import Runtime
from wendy.state import StateManager
from wendy.turns import TurnOutcome

SPACE = "did:plc:demo"
ROOM = f"at:space/{SPACE}/social.colibri.beta.channel.text/abc"
MANIFEST = dict(name="demo", platform="colibri", space=SPACE, channels=[dict(name="chat", id=ROOM)])


async def drain(rt):
    async with asyncio.timeout(5):
        while rt.active_jobs:
            await asyncio.gather(*(j.task for j in rt.active_jobs.values()))


@pytest.mark.parametrize("platform", ["discord", "colibri"])
async def test_same_authenticated_inbox_and_delivery(platform, tmp_path, monkeypatch):
    db = StateManager(tmp_path / "state.db")
    sender = AsyncMock()
    deliveries = []
    # Any accidental use of a global store instead of this gateway is a failure.
    monkeypatch.setattr(api_server, "state_manager", None)
    if platform == "discord":
        cid = 42
        db.update_last_seen(cid, 100)
        monkeypatch.setattr(discord_client, "ensure_shared_dirs", Mock())
        monkeypatch.setattr(discord_client, "parse_channel_configs", lambda: {cid: {"name": "chat"}})
        monkeypatch.setattr(discord_client, "state_manager", db)
        monkeypatch.setattr(discord_client, "MESSAGE_LOGGER_GUILDS", set())
        bot = discord_client.WendyBot()
        bot._connection.user = SimpleNamespace(id=9)
        bot._maybe_update_presence = AsyncMock()
        channel = SimpleNamespace(id=cid, send=sender)
        bot.get_channel = lambda _: channel
        now = datetime.datetime.now(datetime.UTC)
        incoming = SimpleNamespace(id=101, author=SimpleNamespace(id=17, display_name="Test", bot=False),
                                   channel=channel, guild=SimpleNamespace(id=1), content="hello",
                                   reference=None, mentions=[], attachments=[], webhook_id=None,
                                   message_snapshots=[], created_at=now)
        sender.return_value = SimpleNamespace(id=102, content="hi", attachments=[], guild=incoming.guild,
                                               author=SimpleNamespace(id=9, display_name="Wendy"), created_at=now)
        rt = bot.runtime
        rt.bot_id = 9
        deliver = bot.on_message
    else:
        instance = Installation.parse(MANIFEST)
        archive = Archive(db, instance, "bot")
        cid = archive.channels[ROOM]
        host = Host(instance, archive, SimpleNamespace(request=sender, acknowledge=AsyncMock()))
        sender.return_value = {"message_id": "bot/2"}
        await host.handle({"event": "caught_up"})
        incoming = dict(event="message", channel=ROOM, author_id="visitor", author="Test",
                        text="hello", message_id="visitor/1", timestamp=1000)
        rt = host.runtime
        deliver = host.handle

    async def model(channel_id, **kwargs):
        token = task_auth.issue(role="controller", channel_id=channel_id)
        headers = {"Authorization": "Bearer " + token}
        try:
            res = await client.get(f"/api/check_messages/{cid}", headers=headers)
            received, = (await res.json())["messages"]
            assert received["content"] == "hello"
            res = await client.post("/api/send_message", json={"channel_id": cid, "content": "hi"}, headers=headers)
            assert res.status == 200
            deliveries.append(received["message_id"])
        finally:
            task_auth.revoke(token)

    rt.engine.run_model = model
    rt.engine.build_prompt = lambda *_: "test"
    try:
        async with TestClient(TestServer(api_server.create_app(rt))) as client:
            await deliver(incoming)
            await drain(rt)
            assert deliveries == [db.get_last_seen(cid)]
            sender.assert_awaited_once()
            assert sender.await_args.kwargs.get("reply_to") is None and "reference" not in sender.await_args.kwargs
            assert db._get_conn().execute("SELECT status FROM conversation_sends").fetchone()[0] == "confirmed"
            assert db.fetch_messages(cid)[0]["content"] == "hi"
    finally:
        await rt.close()
        if platform == "discord":
            await discord_client.commands.Bot.close(bot)


async def test_timeout_then_silence_then_backlog(tmp_path):
    db = StateManager(tmp_path / "state.db")
    db.update_last_seen(7, 100)
    rt = Runtime(db, {7: {"ignore_user_ids": {33}}}, Mock(), Profile(Mock()))
    rt.bot_id = 9
    for mid in range(101, 106):
        db.insert_message(mid, 7, None, 33 if mid == 105 else 1, "user", False, "hi", 1)
    run = AsyncMock(side_effect=ClaudeCliError("timed out"))
    rt.engine.run_model = run
    rt.trigger(7)
    await drain(rt)
    assert run.await_count == 3
    assert db.get_last_seen(7) == 100
    rt.engine.run_model = AsyncMock()
    rt.trigger(7)
    await drain(rt)
    rt.engine.run_model.assert_awaited_once()
    assert db.get_last_seen(7) == 100

    async def read(**kwargs):
        inbox.read_page(db, 7, None, limit=2)
    rt.engine.run_model = AsyncMock(side_effect=read)
    rt.trigger(7)
    await drain(rt)
    assert not rt.pending(7)
    assert rt.engine.run_model.await_count == 2
    assert db.get_last_seen(7) == 104


async def test_wake_capability_requires_explicit_opt_in_and_a_ready_adapter(tmp_path):
    db = StateManager(tmp_path / "state.db")
    for features in [True, "wakes", ["workers"], ["deployments"], ["wakes", "secret"]]:
        with pytest.raises(ValueError):
            Installation.parse({**MANIFEST, "features": features})
    db.set_wake(7, "test", "reminder", 1, None)
    for enabled in (False, True):
        profile = chat_profile(Installation.parse({**MANIFEST, "features": ["wakes"] if enabled else []}))
        rt = Runtime(db, {7: {"name": "chat"}}, Mock(), profile)
        rt.bot_id = 9
        paths = {r.resource.canonical for r in api_server.create_app(rt).router.routes()}
        assert ("/api/schedule_wake" in paths) == enabled
        assert (Tool.WAKES in profile.tools) == enabled
        assert ("wake --help" in profile.build_prompt(7, rt.configs[7])) == enabled
        assert paths.isdisjoint({"/api/tasks", "/api/deploy_site", "/api/analyze_file", "/api/analyze_media"})
        poller = Notifications(rt)
        rt.suspend()
        await poller.poll()
        assert db.list_wakes(7)
        rt.resume()
        await poller.poll()
        await poller.poll()
        if not enabled:
            assert db.list_wakes(7) and not rt.active_jobs
            continue

        seen = []
        async def model(**kwargs):
            seen.extend(inbox.read_page(db, 7, "chat", limit=10)["messages"])
        rt.engine.run_model = model
        job = rt.active_jobs[7]
        await drain(rt)
        assert job.outcome == TurnOutcome.SUCCEEDED
        assert [m["content"] for m in seen] == ["[Scheduled wake: test] reminder"]
        await poller.poll()
        assert not db.list_wakes(7) and not rt.active_jobs


async def test_lifecycle_owns_service_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROXY_PORT", "0")
    monkeypatch.setattr(config, "WENDY_BOT_ID", 0)
    monkeypatch.setenv("WENDY_BOT_USER_ID", "0")
    profile = Profile(Mock(), tools=frozenset({Tool.WAKES}))
    rt = Runtime(StateManager(tmp_path / "state.db"), {7: {}}, Mock(), profile)
    rt.identify(9)
    await rt.start()
    try:
        services = list(rt._services)
        assert [s.get_name() for s in services] == ["notifications"]
        with pytest.raises(RuntimeError):
            await rt.start()
    finally:
        await rt.close()
    rt.resume()
    assert not rt.ready and all(task.done() for task in services)


async def test_worker_result_waits_for_original_room_and_respects_backoff(tmp_path):
    db = StateManager(tmp_path / "worker.db")
    db.update_last_seen(7, 0)
    db.update_last_seen(8, 0)
    db._get_conn().execute("""INSERT INTO notifications(type, source, channel_id, title, payload)
                              VALUES ('task_completion','task_runner',8,'report','{"summary":"ready"}')""")
    db._get_conn().commit()
    rooms = {7: Mock()}
    configs = {7: {"mode": "full"}, 8: {"name": "thread"}}
    rt = Runtime(db, configs, rooms.get, Profile(Mock(), tools=frozenset({Tool.WORKERS})))
    rt.bot_id = 9
    poller = Notifications(rt)
    await poller.poll()
    assert not rt.active_jobs and not db.fetch_messages(7)
    rooms[8] = Mock()
    rt.recovery.schedule(8, rt._retry)
    await poller.poll()
    assert not rt.active_jobs and rt.recovery.pending(8)
    rt.recovery.reset(8)
    seen = []

    async def model(channel_id, **kwargs):
        assert channel_id == 8
        seen.extend(inbox.read_page(db, channel_id, None, limit=10)["messages"])

    rt.engine.run_model = model
    await poller.poll()
    await drain(rt)
    await poller.poll()
    assert len(seen) == 1 and "Agent report: ready" in seen[0]["content"]
    assert not rt.active_jobs and not db.get_unseen_notifications_for_wendy()
