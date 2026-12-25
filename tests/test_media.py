import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from services.media import runner
from wendy import api_server, media, task_auth
from wendy.profiles import Tool

ROUTE = "/api/analyze_media"
PAYLOAD = b'{"question":"What sound?"}\n\x02\x01'


@pytest.fixture
async def client():
    app = api_server.create_app(tools=frozenset({Tool.MEDIA}))
    async with TestClient(TestServer(app)) as client:
        yield client


@pytest.fixture
def controller():
    token = task_auth.issue(role="controller", channel_id=7)
    try:
        yield {"Authorization": "Bearer " + token}
    finally:
        task_auth.revoke(token)


async def test_controller_only(client, monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(media, "_run", mock)
    assert (await client.post("/api/analyze_file")).status == 404
    assert (await client.post(ROUTE, data=PAYLOAD)).status == 403
    worker = task_auth.issue(role="worker", channel_id=7)
    try:
        response = await client.post(ROUTE, data=PAYLOAD, headers={"Authorization": "Bearer " + worker})
        assert response.status == 403
    finally:
        task_auth.revoke(worker)
    mock.assert_not_called()


@pytest.mark.parametrize("body", [
    b"{}",
    b'{"question":"   "}\n\x00\x00',
    b'{"question":true}\n\x00\x00',
    b'{"question":"q"}\n\x00',
    b'{"question":"q"}\n',
    pytest.param(b'{"question":"q"}\n' + b"x" * (media._MAX_CLIP + 2), id="oversized"),
])
async def test_reject_bad_clip(body, client, controller, monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(media, "_run", mock)
    assert (await client.post(ROUTE, data=body, headers=controller)).status == 400
    mock.assert_not_called()


async def test_busy_and_revocation(client, controller, monkeypatch):
    started, done = asyncio.Event(), asyncio.Event()

    async def run(payload, authorized):
        assert payload == PAYLOAD and authorized()
        started.set()
        await done.wait()
        return {"analysis": "private"}

    monkeypatch.setattr(media, "_run", run)
    pending = asyncio.ensure_future(client.post(ROUTE, headers=controller, data=PAYLOAD))
    await asyncio.wait_for(started.wait(), 3)
    assert (await client.post(ROUTE, headers=controller, data=PAYLOAD)).status == 429
    task_auth.revoke(controller["Authorization"].split()[1])
    done.set()
    response = await pending
    assert response.status == 409 and "private" not in await response.text()


async def test_timeout_and_no_provider_fallback(client, controller, monkeypatch):
    mock = AsyncMock(side_effect=[TimeoutError(), {"error": runner.UNSUPPORTED}])
    monkeypatch.setattr(media, "_run", mock)
    assert (await client.post(ROUTE, data=PAYLOAD, headers=controller)).status == 504
    response = await client.post(ROUTE, data=PAYLOAD, headers=controller)
    assert response.status == 502 and (await response.json())["error"] == runner.UNSUPPORTED
    assert mock.await_count == 2


def rpc(*events, auth="chatgpt"):
    responses = [
        {"id": 1, "result": {}},
        {"id": 2, "result": {"account": {"type": auth}}},
        {"id": 3, "result": {"model": "gpt-6.3-astra", "modelProvider": "openai", "thread": {"id": "one"}}},
        {"id": 4, "result": {}},
        *events,
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ]
    return SimpleNamespace(stdin=io.BytesIO(), stdout=[json.dumps(event) for event in responses])


def test_disposable_turn_uses_original_question_and_local_audio(tmp_path):
    proc = rpc({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "three"}}})
    clip = tmp_path / "clip.wav"
    assert runner.exchange(proc, clip, "how many?") == "three"
    sent = {x["method"]: x["params"] for x in map(json.loads, proc.stdin.getvalue().splitlines())}
    assert sent["thread/start"]["ephemeral"] and sent["thread/start"]["sandbox"] == "read-only"
    assert sent["turn/start"]["input"] == [{"type": "text", "text": "how many?"},
                                          {"type": "localAudio", "path": str(clip)}]


def test_no_api_key_or_silent_fallback(tmp_path):
    clip = tmp_path / "clip.wav"
    for proc in (
        rpc(auth="apiKey"),
        rpc({"method": "model/rerouted"}),
        rpc({"method": "item/started", "params": {"item": {"type": "commandExecution"}}}),
        rpc({"method": "error", "params": {"error": "Audio input is not supported. sensitive data"}}),
        rpc({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "NO_AUDIO"}}}),
        rpc(),
    ):
        with pytest.raises(runner.Unavailable) as error:
            runner.exchange(proc, clip, "question")
        assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(("args", "seconds"), [
    (["--duration", "1"], 1),
    (["--duration", "300"], 300),
    ([], 300),
])
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
async def test_cli_end_to_end(tmp_path, controller, client, monkeypatch, args, seconds):
    clip = tmp_path / "sample.wav"
    with wave.open(str(clip), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 24000 + b"\x23\x01" * (24000 * (seconds + 1)))
    run = AsyncMock(return_value={"analysis": "constant tone"})
    monkeypatch.setattr(media, "_run", run)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(Path("bin/analyze_media").resolve()), "--start", "1", *args,
        str(clip), "what's playing?\n♪", env={
            **os.environ, "WENDY_PROXY_PORT": str(client.port), "PYTHONUTF8": "1",
            "WENDY_API_TOKEN": controller["Authorization"].split()[1],
        }, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err
    assert f"more audio at --start {seconds + 1}".encode() in out and b"constant tone" in out
    header, audio = run.await_args.args[0].split(b"\n", 1)
    assert json.loads(header) == {"question": "what's playing?\n♪"}
    assert len(audio) == 48000 * seconds
    assert audio[:2] == audio[-2:] == b"\x23\x01"


def test_cli_rejects_over_five_minutes():
    result = subprocess.run(
        [sys.executable, "bin/analyze_media", "--duration", "300.1", "sample.wav"], capture_output=True,
    )
    assert result.returncode == 2 and b"0.01 to 300" in result.stderr


def test_runner_handles_exactly_five_minutes(monkeypatch):
    monkeypatch.setattr(runner.signal, "alarm", lambda _: None, raising=False)
    monkeypatch.setattr(runner.os, "umask", lambda _: None)
    header = b'{"question":"What sound?"}\n'

    def check_clip(clip, question):
        with wave.open(str(clip), "rb") as wav:
            assert wav.getnframes() == 300 * wav.getframerate()
        return "heard"

    monkeypatch.setattr(runner, "analyze", check_clip)
    for extra in (0, 2):
        stream = io.BytesIO(header + bytes(300 * 48000 + extra))
        monkeypatch.setattr(runner.sys, "stdin", SimpleNamespace(buffer=stream))
        if not extra:
            assert runner.main()["analysis"] == "heard"
        else:
            with pytest.raises(runner.Unavailable):
                runner.main()
