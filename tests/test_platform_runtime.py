"""Offline contract and end-to-end tests for isolated installations."""
import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from wendy import __main__, api_server, cli, config, inbox, task_auth
from wendy.installation import CONNECTORS, MARKER, Channel, ConnectorSpec, Installation, bind_storage, load_installation
from wendy.platforms.archive import Archive
from wendy.platforms.connector import Connector, child_env
from wendy.platforms.remote import Host
from wendy.state import StateManager
from wendy.turns import TurnOutcome

SPACE = "did:plc:example"
PREFIX = "at:space/" + SPACE + "/social.colibri.beta.channel.text/"
CHAT, CODE = PREFIX + "main", PREFIX + "code"
BOT = "did:plc:bot"


def manifest():
    return {"name": "lab", "platform": "colibri", "space": SPACE, "channels": [
        {"id": CHAT, "name": "chat"}, {"id": CODE, "name": "code"},
    ]}


def event(id="m1", channel=CHAT, **overrides):
    return {"event": "message", "channel": channel, "message_id": "did:plc:user/" + id,
            "author_id": "did:plc:user", "author": "Lee", "text": "hey", "timestamp": 5, **overrides}


@pytest.fixture
def instance():
    return Installation.parse(manifest())


@pytest.fixture
def archive(tmp_path, instance, monkeypatch):
    database = StateManager(tmp_path / "isolated.db")
    archive = Archive(database, instance, BOT)
    monkeypatch.setattr(api_server, "state_manager", database)
    monkeypatch.setattr(config, "WENDY_BOT_ID", archive.bot_id)
    return archive


def roots(tmp_path, monkeypatch):
    for key in ("WENDY_BASE_DIR", "CLAUDE_CONFIG_DIR", "COLIBRI_STORE_DIR"):
        monkeypatch.setenv(key, str(tmp_path / key))
    return tmp_path / "WENDY_BASE_DIR"


def test_volume_binding_rejects_reuse_and_mixed_sets(tmp_path, monkeypatch, instance):
    base = roots(tmp_path, monkeypatch)
    bind_storage(instance, check_only=True)
    assert not base.exists()
    bind_storage(instance)
    bind_storage(instance)
    assert (base / MARKER).is_file()
    with pytest.raises(ValueError, match="different installation"):
        bind_storage(replace(instance, name="unrelated"))
    with pytest.raises(ValueError, match="different installation"):
        bind_storage(replace(instance, space="did:plc:different"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(base / "nested"))
    with pytest.raises(ValueError, match="separate"):
        bind_storage(instance)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "fresh"))
    with pytest.raises(ValueError, match="Mismatched"):
        bind_storage(instance)


def test_legacy_data_never_claimed(tmp_path, monkeypatch, instance):
    base = roots(tmp_path, monkeypatch)
    (base / "shared").mkdir(parents=True)
    (base / "shared/wendy.db").write_text("original")
    with pytest.raises(ValueError, match="unmarked"):
        bind_storage(instance)
    assert not (base / MARKER).exists()
    assert (base / "shared/wendy.db").read_text() == "original"


def test_startup_never_falls_back_to_discord(tmp_path, monkeypatch, instance):
    base = roots(tmp_path, monkeypatch)
    bind_storage(instance)
    monkeypatch.setattr(sys, "argv", ["wendy"])
    monkeypatch.setenv("DISCORD_TOKEN", "test")
    monkeypatch.delenv("WENDY_PLATFORM", raising=False)
    with pytest.raises(SystemExit, match="Refusing to start Discord"):
        __main__.main()
    monkeypatch.setenv("WENDY_PLATFORM", "colibri")
    monkeypatch.setenv("WENDY_INSTALLATION_FILE", str(base / "missing.json"))
    with pytest.raises(SystemExit, match="Installation error"):
        __main__.main()
    assert not (base / "shared").exists()


@pytest.mark.parametrize("key", ["DISCORD_TOKEN", "WENDY_CHANNEL_CONFIG", "WENDY_CHATGPT_AUTH_FILE",
                                 "WENDY_DB_PATH", "WENDY_DEV_MODE", "WENDY_CHATGPT_FALLBACK"])
def test_inherited_environment_rejected(tmp_path, monkeypatch, key):
    file = tmp_path / "installation.json"
    file.write_text(json.dumps(manifest()))
    monkeypatch.setenv("WENDY_PLATFORM", "colibri")
    monkeypatch.setenv("WENDY_INSTALLATION_FILE", str(file))
    monkeypatch.setenv(key, "1")
    with pytest.raises(ValueError, match="inherited"):
        load_installation()


@pytest.mark.parametrize("other", [
    {"name": "chat", "id": PREFIX + "other"}, {"name": "CHAT", "id": PREFIX + "other"},
    {"name": "../escape", "id": PREFIX + "other"}, {"name": "other", "id": CHAT},
    {"name": "other", "id": CODE.replace(SPACE, "did:plc:other")},
])
def test_manifest_rejects_conflicts_or_cross_space(other):
    profile = manifest()
    profile["channels"][1] = other
    with pytest.raises(ValueError):
        Installation.parse(profile)


def test_no_cross_process_platform_secrets(monkeypatch):
    monkeypatch.setenv("COLIBRI_PASSWORD", "not-a-password")
    monkeypatch.setenv("COLIBRI_IDENTIFIER", "test")
    monkeypatch.setenv("DISCORD_TOKEN", "unrelated")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "model-only")
    sdk = child_env("colibri")
    assert sdk["COLIBRI_PASSWORD"] == "not-a-password"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in sdk and "DISCORD_TOKEN" not in sdk
    model = cli._build_cli_env("chat", 42, False)
    assert model["CLAUDE_CODE_OAUTH_TOKEN"] == "model-only"
    assert "DISCORD_TOKEN" not in model and not any(k.startswith("COLIBRI_") for k in model)


def test_persona_is_optional_and_kept_in_its_installation(archive, instance):
    profile = Installation.parse({**manifest(), "bot_name": "Pip", "persona": "Talk like a librarian."})
    for host, contains in ((Host(profile, archive, AsyncMock()), True), (Host(instance, archive, AsyncMock()), False)):
        cid = archive.channels[CHAT]
        prompt = host.runtime.profile.build_prompt(cid, archive.configs[cid])
        assert ("Pip" in prompt) == contains and ("librarian" in prompt) == contains
    with pytest.raises(ValueError):
        Installation.parse({**manifest(), "persona_file": "../discord/prompt"})


def test_archive_scope_restart_and_account_binding(tmp_path, archive, instance):
    cid = archive.ingest(event())
    mid = archive.state.fetch_messages(cid)[0]["message_id"]
    second = archive.ingest(event(channel=CODE))
    assert second != cid
    with pytest.raises(ValueError, match="Unknown"):
        archive.target(second, mid)
    with pytest.raises(ValueError, match="Unexpected channel"):
        archive.ingest(event(channel=PREFIX + "not-configured"))
    reopened = Archive(StateManager(archive.state.db_path), instance, BOT)
    assert reopened.target(cid, mid) == event()["message_id"]
    assert reopened.ingest(event()) is None
    assert reopened.ingest(event("echo", author_id=BOT)) is None
    assert reopened.ingest(event("opt", text="-skip")) is None
    assert reopened.ingest(event("reply", reply_to=event()["message_id"])) == cid
    page = inbox.read_page(reopened.state, cid, None, limit=10)
    assert page["messages"][-1]["reply_to"]["message_id"] == mid
    clean = Archive(StateManager(tmp_path / "second.db"), instance, BOT)
    assert clean.state.fetch_messages(cid) == []
    with pytest.raises(ValueError, match="another bot"):
        Archive(archive.state, instance, "did:plc:otherbot")
    with pytest.raises(ValueError, match="reassign"):
        Archive(archive.state, replace(instance, channels=(Channel(PREFIX + "new", "chat"),)), BOT)


async def test_image_only_inbox_and_history(archive, instance, monkeypatch, tmp_path):
    from wendy import paths
    from wendy.platforms import images

    monkeypatch.setenv("WENDY_PLATFORM", "colibri")
    monkeypatch.setattr(paths, "SHARED_DIR", tmp_path / "shared")
    link = "https://api.colibri.social/xrpc/social.colibri.beta.blob.get?sig=secret"
    data = b"RIFF1234WEBPdata"
    fetch = AsyncMock(return_value=("webp", data))
    monkeypatch.setattr(images, "_fetch", fetch)
    host = Host(instance, archive, AsyncMock(), run_model=AsyncMock())
    image = dict(name="../../bad.webp", size=len(data), content_type="image/webp", download=link)
    await host.handle(event(text="", attachments=[
        image, dict(image, download="https://other.example/x"), dict(image, size=5_000_001),
        dict(image, content_type="application/pdf"),
    ]))
    fetch.assert_awaited_once()
    cid = archive.channels[CHAT]
    page = inbox.read_page(archive.state, cid, "chat", limit=10)
    msg, = page["messages"]
    path, = msg["attachments"]
    assert Path(path).parent == tmp_path / "shared" / "attachments" / "chat"
    assert Path(path).read_bytes() == data
    assert msg["content"].count("metadata only") == 3
    assert "secret" not in json.dumps(page)
    assert inbox.history_page(archive.state, cid, "chat", {"files": "true"}, None)["messages"] == [msg]


@pytest.mark.parametrize("status,body", [(302, b"GIF89a"), (200, b"<html>"), (200, b"GIF89a-extra")])
async def test_invalid_image_response(monkeypatch, status, body):
    from wendy.platforms import images

    async def chunks(size):
        yield body[:6]
        yield body[6:]

    monkeypatch.setattr(images, "_LIMIT", 8)
    session = Mock()
    session.get.return_value = AsyncMock()
    response = session.get.return_value.__aenter__.return_value
    response.status, response.content_length = status, None
    response.content.iter_chunked = chunks
    assert await images._fetch(session, "https://example.org/", "gif") is None
    assert session.get.call_args.kwargs["allow_redirects"] is False


async def settle(host):
    async with asyncio.timeout(10):
        while host.runtime.active_jobs:
            await asyncio.gather(*(job.task for job in host.runtime.active_jobs.values()))


async def test_new_connector_reuses_host_without_colibri_identifiers(tmp_path, monkeypatch):
    validate = Mock()
    spec = ConnectorSpec(("example",), ("EXAMPLE_CREDENTIAL",), "EXAMPLE_STORE", 4, validate)
    monkeypatch.setitem(CONNECTORS, "example", spec)
    monkeypatch.setenv("EXAMPLE_CREDENTIAL", "private")
    instance = Installation.parse({"name": "another", "platform": "example", "space": "team/a",
                                   "channels": [{"name": "main", "id": "room:weekend"}]})
    validate.assert_called_once_with(instance)
    archive = Archive(StateManager(tmp_path / "example.db"), instance, "bot-1")
    cid = archive.ingest(event(channel="room:weekend", author_id="guest", message_id="post-xyz"))
    assert child_env("example")["EXAMPLE_CREDENTIAL"] == "private"
    assert "EXAMPLE_CREDENTIAL" not in cli._build_cli_env("main", cid, False)
    connector = AsyncMock()
    connector.request.return_value = {"message_id": "post-123"}
    host = Host(instance, archive, connector, run_model=AsyncMock())
    await host.handle({"event": "caught_up"})
    await settle(host)
    outgoing = host.runtime.get_outbound(cid)
    with pytest.raises(ValueError, match="4 UTF-8 bytes"):
        outgoing.prepare_send({"content": "12345"})
    mid = archive.state.fetch_messages(cid)[0]["message_id"]
    await outgoing.send(**outgoing.prepare_send({"content": "Hey"}))
    connector.request.assert_awaited_once_with("send", channel="room:weekend", text="Hey", reply_to=None)
    assert archive.state.fetch_messages(cid)[0]["reply_to_id"] is None
    connector.request.reset_mock()
    connector.request.return_value = {"message_id": "post-124"}
    await outgoing.send(**outgoing.prepare_send({"content": "Hi", "reply_to": mid}))
    connector.request.assert_awaited_once_with("send", channel="room:weekend", text="Hi", reply_to="post-xyz")
    assert archive.state.fetch_messages(cid)[0]["reply_to_id"] == mid


async def test_catchup_drain_no_spin_or_duplicate_turns(archive, instance):
    observed = []
    connector = AsyncMock()

    async def model(channel_id, **_):
        page = inbox.read_page(archive.state, channel_id, None, limit=10)
        observed.extend(m["content"] for m in page["messages"])
        if len(observed) == 10:
            await host.handle(event("late", text="late"))

    host = Host(instance, archive, connector, run_model=model)
    for i in range(24):
        await host.handle(event(str(i), text=str(i), caught_up=True))
    assert not host.runtime.active_jobs and not observed
    await host.handle({"event": "caught_up"})
    await settle(host)
    assert observed == [str(i) for i in range(24)] + ["late"]
    await host.handle(event("late", text="late"))
    assert not host.runtime.active_jobs and connector.acknowledge.await_count == 26
    await host.handle({"event": "catching_up"})
    assert host.runtime.get_outbound(archive.channels[CHAT]) is None
    await host.handle(event("more", text="more"))
    assert not host.runtime.active_jobs
    await host.handle({"event": "caught_up"})
    await settle(host)
    assert observed[-1] == "more"


async def test_failed_turn_keeps_unread_until_next_trigger(archive, instance):
    async def model(channel_id, **kwargs):
        inbox.read_page(archive.state, channel_id, None, limit=10)
        raise cli.ClaudeCliError("offline")

    host = Host(instance, archive, AsyncMock(), run_model=model)
    await host.handle({"event": "caught_up"})
    await host.handle(event())
    cid = archive.channels[CHAT]
    job = host.runtime.active_jobs[cid]
    await settle(host)
    assert job.outcome == TurnOutcome.FAILED and archive.state.get_last_seen(cid) == 0
    host.runtime.engine.run_model = AsyncMock()
    await host.handle(event("new"))
    await settle(host)
    host.runtime.engine.run_model.assert_awaited_once()


async def test_disconnect_during_generation_rolls_back_and_resumes_after_replay(archive, instance):
    started = asyncio.Event()
    deliveries = []

    async def model(channel_id, **kwargs):
        page = inbox.read_page(archive.state, channel_id, None, limit=10)
        deliveries.append([m["content"] for m in page["messages"]])
        if len(deliveries) == 1:
            started.set()
            await asyncio.Future()

    host = Host(instance, archive, AsyncMock(), run_model=model)
    await host.handle({"event": "caught_up"})
    await host.handle(event())
    await asyncio.wait_for(started.wait(), 2)
    old = host.runtime.active_jobs[archive.channels[CHAT]]
    await host.handle({"event": "catching_up"})
    await host.handle(event("during", text="backlog"))
    # Reconnect before the interrupted turn has finished draining its sends.
    await host.handle({"event": "caught_up"})
    await asyncio.gather(old.task, return_exceptions=True)
    await settle(host)
    assert old.outcome == TurnOutcome.INTERRUPTED
    assert deliveries == [["hey"], ["hey", "backlog"]]


async def test_no_ack_on_failed_ingest_and_replay_after_interrupted_ack(archive, instance, monkeypatch):
    connector = AsyncMock()
    model = AsyncMock()
    host = Host(instance, archive, connector, run_model=model)
    with monkeypatch.context() as patch:
        patch.setattr(archive.state, "insert_message", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            await host.handle(event())
    connector.acknowledge.assert_not_called()
    connector.acknowledge.side_effect = BrokenPipeError
    with pytest.raises(BrokenPipeError):
        await host.handle(event())
    restarted = Host(instance, archive, AsyncMock(), run_model=model)
    await restarted.handle(event())
    await restarted.handle({"event": "caught_up"})
    await settle(restarted)
    model.assert_awaited_once()
    assert len(archive.state.fetch_messages(archive.channels[CHAT])) == 1


async def test_end_to_end_scoped_tools_over_http(archive, instance, monkeypatch):
    # A real generation capability, loopback API, real helper subprocesses and
    # SQLite. Only the model and external chat service are simulated.
    connector = AsyncMock()
    connector.request.return_value = {"message_id": BOT + "/reply"}
    cid = archive.channels[CHAT]
    other_cid = archive.ingest(event("hidden", channel=CODE, text="-private"))
    assert other_cid is None
    completed = []

    async def model(channel_id, channel_config, system_prompt, **kwargs):
        assert "colibri" in system_prompt and "Discord" not in system_prompt
        assert channel_id == cid and channel_config["_isolated"]
        token = task_auth.issue(role="controller", channel_id=cid)
        auth = {"Authorization": "Bearer " + token}
        try:
            req = await client.get(f"/api/check_messages/{archive.channels[CODE]}", headers=auth)
            assert req.status == 403
            req = await client.post("/api/deploy_site", json={"channel_id": cid}, headers=auth)
            assert req.status == 404
            req = await client.post("/api/send_message", json={"channel_id": cid, "content": "too early"}, headers=auth)
            assert (await req.json())["unread_pending"]
            env = {**os.environ, "WENDY_CHANNEL_ID": str(cid), "WENDY_API_TOKEN": token,
                   "WENDY_PROXY_PORT": str(client.port), "PYTHONIOENCODING": "utf-8",
                   "WENDY_BOT_USER_ID": str(archive.bot_id), "NO_PROXY": "localhost,127.0.0.1"}

            async def helper(name, *args):
                helper_path = Path(__file__).resolve().parents[1] / "bin" / name
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(helper_path), *args, env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                stdout, stderr = await proc.communicate()
                assert proc.returncode == 0, stderr.decode()
                return stdout.decode()

            page = json.loads(await helper("msgs", "--json"))
            message = page["messages"][0]
            assert "note.png" in message["content"]
            mid = str(message["message_id"])
            assert "private" not in await helper("history-search", "hey")
            req = await client.post("/api/send_message", json={"channel_id": cid, "actions": [
                {"type": "send_message", "content": "do not send"},
                {"type": "send_message", "content": "bad", "attachment": "/tmp/test"},
            ]}, headers=auth)
            assert req.status == 400
            connector.request.assert_not_called()
            await helper("msg", "-r", mid, "hi")
            await helper("react", mid, "thumbsup")
            completed.append(True)
        finally:
            task_auth.revoke(token)

    host = Host(instance, archive, connector, run_model=model)
    async with TestClient(TestServer(api_server.create_app(host.runtime))) as client:
        await host.handle({"event": "caught_up"})
        await host.handle(event(attachments=[{"name": "note.png", "content_type": "image/png", "size": 10}]))
        await settle(host)
        assert completed
        assert not hasattr(api_server, "_discord_bot")
        calls = connector.request.await_args_list
        assert calls[0].kwargs == {"channel": CHAT, "text": "hi", "reply_to": event()["message_id"]}
        assert calls[1].args == ("react",) and calls[1].kwargs["message_id"] == event()["message_id"]
        assert archive.state.fetch_messages(cid)[0]["content"] == "hi"
        assert archive.state._get_conn().execute("SELECT status FROM conversation_sends").fetchone()[0] == "confirmed"


async def test_ipc_response_and_disconnect():
    process = Mock(stdout=asyncio.StreamReader())
    process.stdin.drain = AsyncMock()
    pipe = Connector(process)
    stream = pipe.events()
    pending = asyncio.create_task(pipe.request("send", text="test"))
    await asyncio.sleep(0)
    request = json.loads(process.stdin.write.call_args.args[0])
    assert request["id"] == 1
    process.stdout.feed_data(b'{"id":1,"ok":true,"message_id":"bot/answer"}\n{"event":"caught_up"}\n')
    assert await anext(stream) == {"event": "caught_up"}
    assert (await pending)["message_id"] == "bot/answer"
    interrupted = asyncio.create_task(pipe.request("react"))
    await asyncio.sleep(0)
    process.stdout.feed_eof()
    with pytest.raises(RuntimeError, match="disconnected"):
        await anext(stream)
    with pytest.raises(RuntimeError, match="disconnected"):
        await interrupted
