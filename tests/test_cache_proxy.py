"""Cache proxy + keep-warm: pass-through fidelity, target tracking, ping scheduling, TLS front."""
import asyncio
import base64
import json
import os
import ssl
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientConnectorCertificateError, ClientSession, web
from aiohttp.test_utils import TestServer

from wendy import cache_proxy
from wendy.cache_proxy import CacheProxy, ProxyConfig, proxy_env, start
from wendy.keepwarm import (
    SseUsage,
    Target,
    judge_ping,
    make_ping_body,
    parse_request,
    ping_due,
    split_tag,
    usage_numbers,
)
from wendy.proxy_tls import ensure_certs
from wendy.proxy_tunnel import tag_from_headers

SESSION = "11111111-2222-3333-4444-555555555555"
OTHER_SESSION = "99999999-2222-3333-4444-555555555555"
MIN = 60.0


def js_dumps(obj) -> bytes:
    """Serialize like the CLI's JSON.stringify: no spaces, raw unicode."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def convo_body(*, session=SESSION, model="claude-opus-5-5", stream=True, text="héllo ✓ wendy", tools=True):
    body = {
        "model": model,
        "max_tokens": 32000,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
        "metadata": {"user_id": f"user_abc_account_x_session_{session}"},
        "system": [{"type": "text", "text": "You are Wendy", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
        "tools": [{"name": "Bash", "description": "run", "input_schema": {
            "type": "object", "properties": {"command": {"type": "string"}}}}] if tools else [],
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": text, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}],
    }
    if stream:
        body["stream"] = True
    return body


SSE_EVENTS = [
    b'event: message_start\r\ndata: {"type":"message_start","message":{"id":"msg_1","model":"claude-opus-5-5",'
    b'"usage":{"input_tokens":3,"cache_creation_input_tokens":500,"cache_read_input_tokens":99497,'
    b'"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":500},"output_tokens":1}}}\r\n\r\n',
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n',
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}\n\n',
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
]
SSE_BYTES = b"".join(SSE_EVENTS)


class FakeAnthropic:
    """Stands in for api.anthropic.com and records what reached it."""

    def __init__(self):
        self.requests = []
        self.ping_status = 200
        self.ping_usage = {"input_tokens": 3, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 99997,
                           "output_tokens": 0}

    def app(self):
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/v1/messages", self.messages)
        app.router.add_get("/v1/models", self.models)
        return app

    async def models(self, request):
        return web.json_response({"data": [{"id": "claude-opus-5-5"}]})

    async def messages(self, request):
        raw = await request.read()
        body = json.loads(raw)
        self.requests.append({"path_qs": request.path_qs, "raw": raw, "body": body,
                              "headers": request.headers.copy()})   # case-insensitive
        limits = {"anthropic-ratelimit-unified-5h-utilization": "0.27", "request-id": "req_x"}
        if body.get("stream"):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", **limits})
            await resp.prepare(request)
            for i in range(0, len(SSE_BYTES), 37):           # odd chunking on purpose
                await resp.write(SSE_BYTES[i:i + 37])
            await resp.write_eof()
            return resp
        if body.get("max_tokens") == 0:
            if self.ping_status != 200:
                return web.json_response({"type": "error", "error": {"type": "invalid_request_error",
                                                                     "message": "nope"}}, status=self.ping_status)
            return web.json_response({"id": "msg_p", "type": "message", "content": [], "stop_reason": "max_tokens",
                                      "usage": self.ping_usage}, headers=limits)
        return web.json_response({"id": "msg_2", "type": "message", "content": [], "stop_reason": "end_turn",
                                  "usage": {"input_tokens": 3, "cache_read_input_tokens": 99497,
                                            "cache_creation_input_tokens": 500, "output_tokens": 7}})


class FakeClock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
async def env(tmp_path):
    fake = FakeAnthropic()
    upstream = TestServer(fake.app())
    await upstream.start_server()
    clock = FakeClock()
    upstream_session = ClientSession()
    cfg = ProxyConfig(upstream=str(upstream.make_url("")).rstrip("/"), control_file=tmp_path / "keepwarm.json",
                      log_file=tmp_path / "cache_proxy.jsonl")
    proxy = CacheProxy(cfg, upstream_session, clock=clock)
    server = TestServer(proxy.app())
    await server.start_server()
    client = ClientSession()

    async def send(body, *, tag="ch-42", path="/v1/messages?beta=true", headers=None):
        url = server.make_url(f"/w/{tag}{path}" if tag else path)
        hdrs = {"authorization": "Bearer tok", "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json",
                **(headers or {})}
        async with client.post(url, data=js_dumps(body), headers=hdrs) as resp:
            return resp.status, await resp.read(), dict(resp.headers)

    yield SimpleNamespace(fake=fake, proxy=proxy, server=server, client=client, clock=clock, cfg=cfg, send=send,
                          log=lambda: [json.loads(x) for x in cfg.log_file.read_text().splitlines()])
    await client.close()
    await upstream_session.close()
    await server.close()
    await upstream.close()


# ---- pure logic ------------------------------------------------------------

def test_split_tag():
    assert split_tag("/w/ch-123/v1/messages") == ("ch-123", "/v1/messages")
    assert split_tag("/v1/messages") == (None, "/v1/messages")
    assert split_tag("/w/ch-1") == (None, "/w/ch-1")


def test_parse_request_classifies_main_loop_turns():
    info = parse_request(js_dumps(convo_body()))
    assert info.keepwarm_candidate
    assert info.session_id == SESSION
    assert info.cache_markers == 2 and info.cache_ttls == ["1h"]
    assert (info.thinking, info.effort, info.stream) == ("adaptive", "high", True)
    assert not parse_request(js_dumps(convo_body(model="claude-haiku-5-5"))).keepwarm_candidate
    assert not parse_request(js_dumps(convo_body(tools=False))).keepwarm_candidate
    ping = parse_request(make_ping_body(js_dumps(convo_body()))[0])
    assert not ping.keepwarm_candidate          # our own pings are never targets
    assert parse_request(b"not json") is None
    as_json = {"user_id": json.dumps({"device_id": "d" * 64, "account_uuid": OTHER_SESSION, "session_id": SESSION})}
    assert parse_request(js_dumps({**convo_body(), "metadata": as_json})).session_id == SESSION


def test_ping_body_changes_only_max_tokens_and_stream():
    original = js_dumps(convo_body(stream=False))
    ping, why = make_ping_body(original)
    assert why is None
    # byte-identical apart from max_tokens: same key order, raw unicode, no spaces
    assert ping == original.replace(b'"max_tokens":32000', b'"max_tokens":0')
    streamed, _ = make_ping_body(js_dumps(convo_body(stream=True)))
    assert "stream" not in json.loads(streamed)


@pytest.mark.parametrize("change, reason", [
    ({"thinking": {"type": "enabled", "budget_tokens": 2000}}, "thinking"),
    ({"output_config": {"format": {"type": "json_schema"}}}, "structured"),
    ({"tool_choice": {"type": "any"}}, "tool_choice"),
])
def test_ping_body_refuses_shapes_max_tokens_zero_rejects(change, reason):
    body, why = make_ping_body(js_dumps({**convo_body(), **change}))
    assert body is None and reason in why


def test_sse_usage_parser_handles_crlf_and_split_chunks():
    sse = SseUsage()
    for i in range(0, len(SSE_BYTES), 7):
        sse.feed(SSE_BYTES[i:i + 7])
    nums = usage_numbers(sse.usage)
    assert nums == {"input": 3, "cache_read": 99497, "cache_write": 500, "cache_write_1h": 500, "output": 7,
                    "prompt": 100000}
    assert sse.stop_reason == "end_turn" and sse.model == "claude-opus-5-5"


def _target(**kw):
    base = dict(key="ch-1:s", tag="ch-1", session_id="s", path_qs="/v1/messages", body=b"{}", headers={},
                model="claude-opus-5-5", prompt_tokens=800_000, real_started=0.0)
    return Target(**{**base, **kw})


def test_ping_due_follows_interval_cap_and_guards():
    kw = dict(interval_s=55 * MIN, max_idle_s=12 * 3600, min_prompt_tokens=20_000, inflight=0)
    t = _target()
    assert not ping_due(t, 54 * MIN, **kw)
    assert ping_due(t, 55 * MIN, **kw)
    t.last_ping_started = 55 * MIN
    assert not ping_due(t, 100 * MIN, **kw)
    assert ping_due(t, 110 * MIN, **kw)
    assert not ping_due(t, 12 * 3600 + 1, **kw)                     # past the idle cap
    assert not ping_due(t, 110 * MIN, **{**kw, "inflight": 1})
    assert not ping_due(_target(prompt_tokens=5_000), 60 * MIN, **kw)
    assert not ping_due(_target(disabled="x"), 60 * MIN, **kw)


def test_judge_ping_tolerates_one_miss_then_stops():
    t = _target()
    hit = usage_numbers({"cache_read_input_tokens": 800_000, "input_tokens": 3})
    miss = usage_numbers({"cache_creation_input_tokens": 800_000, "input_tokens": 3})
    assert judge_ping(t, miss, 200, None) is None and t.missed_pings == 1
    assert judge_ping(t, hit, 200, None) is None and t.missed_pings == 0
    judge_ping(t, miss, 200, None)
    assert "missed" in judge_ping(t, miss, 200, None)
    t2 = _target()
    assert "429" in judge_ping(t2, hit, 429, "rate limited")


def test_cli_env_is_empty_when_proxy_disabled(monkeypatch):
    monkeypatch.setenv("WENDY_CACHE_PROXY", "0")
    monkeypatch.setattr(cache_proxy, "_runner", None)
    assert cache_proxy.cli_env(42) == {}


# ---- through the proxy -----------------------------------------------------

async def test_streamed_turn_passes_through_unchanged_and_becomes_target(env):
    body = convo_body()
    status, data, headers = await env.send(body)
    assert status == 200 and data == SSE_BYTES
    assert headers.get("anthropic-ratelimit-unified-5h-utilization") == "0.27"
    seen = env.fake.requests[0]
    assert seen["raw"] == js_dumps(body) and seen["path_qs"] == "/v1/messages?beta=true"
    assert seen["headers"]["authorization"] == "Bearer tok"
    target = env.proxy.targets[f"ch-42:{SESSION}"]
    assert target.prompt_tokens == 100_000 and target.real_started == env.clock.now
    line = env.log()[-1]
    assert line["kind"] == "real" and line["cache_read"] == 99497 and line["stop_reason"] == "end_turn"
    assert line["ratelimit"] == {"anthropic-ratelimit-unified-5h-utilization": "0.27"}
    assert "Bearer" not in env.cfg.log_file.read_text()


async def test_side_calls_and_untagged_paths_are_forwarded_but_not_tracked(env):
    assert (await env.send(convo_body(model="claude-haiku-5-5")))[0] == 200
    assert (await env.send(convo_body(), tag=None))[0] == 200
    async with env.client.get(env.server.make_url("/w/ch-42/v1/models")) as resp:
        assert resp.status == 200 and (await resp.json())["data"][0]["id"] == "claude-opus-5-5"
    assert env.proxy.targets == {}


async def test_manual_ping_replays_last_turn_as_prefill_only(env):
    await env.send(convo_body())
    async with env.client.post(env.server.make_url("/_keepwarm/ping?key=ch-42")) as resp:
        result = await resp.json()
    replay = env.fake.requests[-1]
    expected = convo_body()
    expected.pop("stream")
    expected["max_tokens"] = 0
    assert replay["body"] == expected and replay["path_qs"] == "/v1/messages?beta=true"
    assert replay["headers"]["authorization"] == "Bearer tok"
    assert result["status"] == 200 and result["cache_read"] == 99997 and result["cache_write"] == 0
    assert result["ratelimit"]["anthropic-ratelimit-unified-5h-utilization"] == "0.27"
    assert env.proxy.targets[f"ch-42:{SESSION}"].pings == 1


async def test_scheduler_pings_while_idle_and_stops_after_the_cap(env):
    await env.send(convo_body())
    start = env.clock.now

    async def tick_at(minutes):
        env.clock.now = start + minutes * MIN
        before = len(env.fake.requests)
        await env.proxy.tick()
        return len(env.fake.requests) - before

    assert await tick_at(54) == 0
    assert await tick_at(55) == 1
    assert await tick_at(100) == 0
    assert await tick_at(110) == 1
    env.proxy.targets[f"ch-42:{SESSION}"].last_ping_started = start + 11.5 * 3600
    assert await tick_at(12 * 60 + 30) == 0             # idle cap reached
    assert await tick_at(13 * 60 + 1) == 0
    assert env.proxy.targets == {}                       # forgotten after cap + 1h
    assert env.log()[-1]["kind"] == "forgotten"


async def test_control_file_pauses_pings(env):
    await env.send(convo_body())
    env.cfg.control_file.write_text('{"pings": false}')
    env.clock.now += 60 * MIN
    await env.proxy.tick()
    assert len(env.fake.requests) == 1
    env.cfg.control_file.write_text('{"pings": true}')
    await env.proxy.tick()
    assert len(env.fake.requests) == 2


async def test_new_session_on_same_channel_supersedes_old(env):
    await env.send(convo_body())
    await env.send(convo_body(session=OTHER_SESSION))
    assert list(env.proxy.targets) == [f"ch-42:{OTHER_SESSION}"]
    await env.send(convo_body(), tag="ch-7")               # another channel is independent
    assert len(env.proxy.targets) == 2


async def test_one_off_fallback_model_does_not_steer_pings(env):
    for _ in range(3):
        await env.send(convo_body(text="turn"))
    env.clock.now += 5
    await env.send(convo_body(model="claude-opus-4-8", text="fallback"))
    target = env.proxy.targets[f"ch-42:{SESSION}"]
    assert target.model == "claude-opus-5-5" and b"fallback" not in target.body


async def test_ping_errors_and_repeated_misses_stop_pinging(env):
    await env.send(convo_body())
    key = f"ch-42:{SESSION}"
    env.fake.ping_status = 400
    await env.proxy.ping(key)
    assert "400" in env.proxy.targets[key].disabled
    await env.send(convo_body())                           # a real turn re-arms the conversation
    assert env.proxy.targets[key].disabled is None
    env.fake.ping_status = 200
    env.fake.ping_usage = {"input_tokens": 3, "cache_creation_input_tokens": 99997, "output_tokens": 0}
    await env.proxy.ping(key)
    await env.proxy.ping(key)
    assert "missed" in env.proxy.targets[key].disabled


async def test_upstream_down_returns_retryable_502(env):
    await env.server.close()
    proxy = CacheProxy(ProxyConfig(upstream="http://127.0.0.1:9", log_file=env.cfg.log_file,
                                   control_file=env.cfg.control_file), env.proxy.session)
    server = TestServer(proxy.app())
    await server.start_server()
    async with env.client.post(server.make_url("/w/ch-1/v1/messages"), data=js_dumps(convo_body())) as resp:
        assert resp.status == 502
        assert (await resp.json())["error"]["type"] == "api_error"
    await server.close()


# ---- HTTPS_PROXY front: local CA, interception, relay ------------------------

def test_ensure_certs_creates_once_and_reuses(tmp_path):
    from cryptography import x509

    ca, leaf, key = ensure_certs(tmp_path / "tls", ("api.anthropic.com",))
    first = leaf.read_bytes()
    again = ensure_certs(tmp_path / "tls", ("api.anthropic.com",))
    assert again == (ca, leaf, key) and leaf.read_bytes() == first
    cert = x509.load_pem_x509_certificate(first)
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert sans.get_values_for_type(x509.DNSName) == ["api.anthropic.com"]
    assert cert.issuer == x509.load_pem_x509_certificate(ca.read_bytes()).subject
    if os.name == "posix":
        assert ((tmp_path / "tls").stat().st_mode & 0o777) == 0o711   # CLI (uid 1000) must reach ca.pem
        assert (ca.stat().st_mode & 0o777) == 0o644
        assert (key.stat().st_mode & 0o777) == 0o600
        assert ((tmp_path / "tls" / "ca.key").stat().st_mode & 0o777) == 0o600


def test_tag_from_headers():
    auth = "Proxy-Authorization: Basic " + base64.b64encode(b"ch-42:x").decode()
    assert tag_from_headers(["Host: api.anthropic.com:443", auth]) == "ch-42"
    assert tag_from_headers(["Host: x"]) is None
    bad = "Proxy-Authorization: Basic " + base64.b64encode(b"../etc:x").decode()
    assert tag_from_headers([bad]) is None


def test_proxy_env_keeps_loopback_direct():
    env = proxy_env(18945, Path("/data/ca.pem"), 42, base_env={"NO_PROXY": "internal.example"})
    assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://ch-42:x@127.0.0.1:18945"
    assert env["NO_PROXY"] == env["no_proxy"] == "internal.example,localhost,127.0.0.1,::1"
    assert env["NODE_EXTRA_CA_CERTS"] == str(Path("/data/ca.pem"))


@pytest.fixture
async def front(tmp_path):
    fake = FakeAnthropic()
    upstream = TestServer(fake.app())
    await upstream.start_server()
    session = ClientSession()
    cfg = ProxyConfig(port=0, upstream=str(upstream.make_url("")).rstrip("/"), tls_dir=tmp_path / "tls",
                      control_file=tmp_path / "keepwarm.json", log_file=tmp_path / "cache_proxy.jsonl")
    running = await start(cfg, session)
    client = ClientSession()
    yield SimpleNamespace(fake=fake, running=running, upstream=upstream, client=client,
                          ca_ctx=ssl.create_default_context(cafile=str(running.ca_pem)),
                          proxy_url=f"http://ch-9:x@127.0.0.1:{running.port}")
    await client.close()
    await running.close()
    await session.close()
    await upstream.close()


async def test_intercepted_tunnel_reaches_proxy_with_channel_tag(front):
    body = convo_body()
    async with front.client.post("https://api.anthropic.com/v1/messages?beta=true", data=js_dumps(body),
                                 headers={"authorization": "Bearer tok", "content-type": "application/json"},
                                 proxy=front.proxy_url, ssl=front.ca_ctx) as resp:
        assert resp.status == 200
        assert await resp.read() == SSE_BYTES
    assert front.fake.requests[0]["raw"] == js_dumps(body)
    assert front.fake.requests[0]["path_qs"] == "/v1/messages?beta=true"
    assert list(front.running.proxy.targets) == [f"ch-9:{SESSION}"]


async def test_client_without_the_local_ca_rejects_the_interception_cert(front):
    with pytest.raises(ClientConnectorCertificateError):
        async with front.client.post("https://api.anthropic.com/v1/messages", data=b"{}",
                                     proxy=front.proxy_url, ssl=ssl.create_default_context()):
            pass
    assert front.fake.requests == []


async def test_other_hosts_are_relayed_byte_for_byte(front):
    reader, writer = await asyncio.open_connection("127.0.0.1", front.running.port)
    writer.write(f"CONNECT 127.0.0.1:{front.upstream.port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
    writer.write(b"GET /v1/models HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    await writer.drain()
    reply = await reader.read()
    writer.close()
    assert reply.startswith(b"HTTP/1.1 200") and b"claude-opus-5-5" in reply


async def test_admin_status_is_served_on_the_front_port(front):
    async with front.client.get(f"http://127.0.0.1:{front.running.port}/_keepwarm/status") as resp:
        assert resp.status == 200
        assert (await resp.json())["targets"] == []
