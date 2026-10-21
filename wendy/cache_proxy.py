"""Loopback pass-through to the Anthropic API that keeps Wendy's prompt cache warm.

``run_cli`` adds :func:`cli_env` to every main-conversation CLI process: it
sets ``HTTPS_PROXY=http://ch-<channel id>:x@127.0.0.1:<port>`` and
``NODE_EXTRA_CA_CERTS`` to a local CA (``proxy_tls.py``). ``proxy_tunnel.py``
decrypts only api.anthropic.com tunnels and pipes them into this module's
internal app; every other host is relayed untouched. The CLI still talks to the
first-party host, so its requests are exactly what it sends direct (a custom
``ANTHROPIC_BASE_URL`` would not be: see ``proxy_tunnel.py``).

Requests are forwarded to the real API unchanged, streaming included. For
each conversation the proxy remembers the latest completed main-loop request
and, while the channel is quiet, replays it as a ``max_tokens: 0`` cache read
(see ``keepwarm.py`` for why that pays). Workers and the ChatGPT fallback keep
talking to the API directly. If the proxy cannot start, :func:`cli_env`
returns ``{}`` and the CLI goes direct, so a proxy fault never stops Wendy.

Environment:
  WENDY_CACHE_PROXY=0           bypass the proxy entirely (default: on)
  WENDY_CACHE_PROXY_PORT        loopback port (default 18945; the container uses host networking)
  WENDY_KEEPWARM=0              forward only, never ping (default: on)
  WENDY_KEEPWARM_INTERVAL_MIN   idle minutes between pings (default 55; the cache TTL is 60)
  WENDY_KEEPWARM_MAX_IDLE_H     stop pinging after this much silence (default 12)
  WENDY_KEEPWARM_MIN_TOKENS     skip conversations smaller than this (default 20000)

``/data/wendy/shared/keepwarm.json`` containing ``{"pings": false}`` pauses
pings at runtime (re-read every tick, no restart). Every proxied main call and
every ping is a line in ``/data/wendy/cache_proxy.jsonl``. Loopback-only admin:
``GET /_keepwarm/status`` and ``POST /_keepwarm/ping?key=<prefix>``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .keepwarm import (
    MESSAGES_PATH_RE,
    SseUsage,
    Target,
    conversation_key,
    judge_ping,
    main_model,
    make_ping_body,
    parse_request,
    ping_due,
    split_tag,
    usage_numbers,
)
from .paths import SHARED_DIR, WENDY_BASE
from .proxy_tls import ensure_certs, server_context
from .proxy_tunnel import TunnelFront

_LOG = logging.getLogger(__name__)

# Never forwarded: per-hop headers, and accept-encoding so responses arrive
# uncompressed and the usage in them can be read on the way through.
HOP_HEADERS = {
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade", "accept-encoding",
}
RESPONSE_DROP = {"content-length", "transfer-encoding", "connection", "keep-alive", "content-encoding"}
RATELIMIT_PREFIX = "anthropic-ratelimit-unified"
NETWORK_RETRY_S = 120


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class ProxyConfig:
    enabled: bool = True
    port: int = 18945
    upstream: str = "https://api.anthropic.com"
    pings: bool = True
    interval_s: float = 55 * 60
    max_idle_s: float = 12 * 3600
    min_prompt_tokens: int = 20_000
    tick_s: float = 30
    control_file: Path = field(default_factory=lambda: SHARED_DIR / "keepwarm.json")
    log_file: Path = field(default_factory=lambda: WENDY_BASE / "cache_proxy.jsonl")
    log_max_bytes: int = 20 * 1024 * 1024
    # Not on the /data/wendy volume: the entrypoint chowns /data/wendy/shared to
    # uid 1000 on every start and wendy-web mounts the volume too. The container's
    # own /run keeps the keys root-only; they are regenerated per container start.
    tls_dir: Path = field(default_factory=lambda: Path(os.getenv("WENDY_CACHE_PROXY_TLS_DIR",
                                                                 "/run/wendy-cache-proxy")))
    intercept_hosts: tuple[str, ...] = ("api.anthropic.com",)

    @classmethod
    def from_env(cls) -> ProxyConfig:
        return cls(
            enabled=os.getenv("WENDY_CACHE_PROXY", "1") != "0",
            port=int(_env_float("WENDY_CACHE_PROXY_PORT", 18945)),
            upstream=os.getenv("WENDY_CACHE_PROXY_UPSTREAM", "https://api.anthropic.com").rstrip("/"),
            pings=os.getenv("WENDY_KEEPWARM", "1") != "0",
            interval_s=_env_float("WENDY_KEEPWARM_INTERVAL_MIN", 55) * 60,
            max_idle_s=_env_float("WENDY_KEEPWARM_MAX_IDLE_H", 12) * 3600,
            min_prompt_tokens=int(_env_float("WENDY_KEEPWARM_MIN_TOKENS", 20_000)),
        )


def _ratelimit_headers(headers) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items() if k.lower().startswith(RATELIMIT_PREFIX)}


def _is_local(request: web.Request) -> bool:
    return request.remote in ("127.0.0.1", "::1")


class CacheProxy:
    """Forwarding, conversation tracking and pings. Runs on one event loop."""

    def __init__(self, cfg: ProxyConfig, session: ClientSession, clock=time.time) -> None:
        self.cfg = cfg
        self.session = session
        self.clock = clock
        self.targets: dict[str, Target] = {}
        self.inflight: Counter = Counter()
        self.tunnel_tags: dict[int, str] = {}   # internal-connection local port -> conversation tag

    # ---- bookkeeping -------------------------------------------------------

    def pings_enabled(self) -> bool:
        enabled = self.cfg.pings
        try:
            data = json.loads(self.cfg.control_file.read_text())
            if isinstance(data, dict) and "pings" in data:
                enabled = bool(data["pings"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            _LOG.warning("keep-warm control file unreadable (%s); using default", exc)
        return enabled

    def log(self, record: dict) -> None:
        record = {"ts": round(self.clock(), 3), **record}
        try:
            path = self.cfg.log_file
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > self.cfg.log_max_bytes:
                path.replace(path.with_name(path.name + ".1"))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            _LOG.debug("cache proxy log write failed: %s", exc)

    def _record_real(self, tag: str, key: str, info, raw: bytes, headers: dict, path_qs: str,
                     started: float, prompt_tokens: int) -> None:
        """Make this completed request the conversation's ping target."""
        for other in [k for k, t in self.targets.items() if t.tag == tag and k != key]:
            self.log({"kind": "superseded", "key": other, "by": key})
            del self.targets[other]
        old = self.targets.get(key)
        if old and started < old.real_started:
            return                      # an older request that finished late
        new = Target(key=key, tag=tag, session_id=info.session_id, path_qs=path_qs, body=raw,
                     headers=headers, model=info.model, prompt_tokens=prompt_tokens, real_started=started)
        if old:
            new.recent_models = old.recent_models
            new.pings = old.pings
        new.recent_models.append(info.model)
        if old and info.model != main_model(new):
            # A one-off model (e.g. a refusal fallback) has its own cache; keep
            # warming the conversation's usual model instead.
            old.recent_models = new.recent_models
            return
        self.targets[key] = new

    # ---- HTTP --------------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024 * 1024)
        app.router.add_get("/_keepwarm/status", self.handle_status)
        app.router.add_post("/_keepwarm/ping", self.handle_ping)
        app.router.add_route("*", "/{tail:.*}", self.handle_proxy)
        return app

    async def handle_proxy(self, request: web.Request) -> web.StreamResponse:
        tag, path = split_tag(request.rel_url.raw_path)
        via_tunnel = False
        if tag is None and request.transport is not None:
            # Arrived through an intercepted HTTPS_PROXY tunnel: the tunnel's
            # proxy-auth username names the conversation ("" when none was sent).
            peer = request.transport.get_extra_info("peername")
            if peer and peer[1] in self.tunnel_tags:
                via_tunnel = True
                tag = self.tunnel_tags[peer[1]] or None
        query = request.rel_url.raw_query_string
        path_qs = path + (f"?{query}" if query else "")
        raw = await request.read()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}

        info = key = None
        if (tag or via_tunnel) and request.method == "POST" and MESSAGES_PATH_RE.match(path):
            info = parse_request(raw)
            if info and info.keepwarm_candidate:
                if tag is None and info.session_id:
                    tag = f"s-{info.session_id}"     # no channel known: one conversation per session
                if tag:
                    key = conversation_key(tag, info.session_id)

        started = self.clock()
        if key:
            self.inflight[key] += 1
        status, error, ratelimit = 0, None, {}
        sse, plain = SseUsage(), bytearray()
        resp: web.StreamResponse | None = None
        try:
            async with self.session.request(request.method, self.cfg.upstream + path_qs,
                                            data=raw or None, headers=headers,
                                            allow_redirects=False) as upstream:
                status = upstream.status
                ratelimit = _ratelimit_headers(upstream.headers)
                streaming = upstream.headers.get("content-type", "").startswith("text/event-stream")
                resp = web.StreamResponse(status=upstream.status, reason=upstream.reason)
                for name, value in upstream.headers.items():
                    if name.lower() not in RESPONSE_DROP:
                        resp.headers.add(name, value)
                await resp.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await resp.write(chunk)
                    if info:
                        if streaming:
                            sse.feed(chunk)
                        elif len(plain) < 4_000_000:
                            plain += chunk
                await resp.write_eof()
        except (TimeoutError, ClientError, ConnectionResetError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
            if resp is None or not resp.prepared:
                _LOG.warning("cache proxy: upstream unreachable for %s: %s", path, error)
                return web.json_response({"type": "error", "error": {
                    "type": "api_error", "message": f"wendy cache proxy: upstream unreachable ({error})"}},
                    status=502)
        finally:
            if key:
                self.inflight[key] -= 1
                if self.inflight[key] <= 0:
                    del self.inflight[key]

        if info:
            usage, stop_reason = sse.usage, sse.stop_reason
            if not usage and plain:
                try:
                    payload = json.loads(bytes(plain))
                    usage, stop_reason = payload.get("usage") or {}, payload.get("stop_reason")
                except ValueError:
                    pass
            nums = usage_numbers(usage)
            self.log({
                "kind": "real", "key": key, "tag": tag, "session": info.session_id, "status": status,
                "model": info.model,
                "dur_ms": int((self.clock() - started) * 1000), **nums, "stop_reason": stop_reason,
                "error": error or sse.error, "messages": info.n_messages, "tools": info.n_tools,
                "cache_markers": info.cache_markers, "ttls": info.cache_ttls, "thinking": info.thinking,
                "effort": info.effort, "stream": info.stream, "max_tokens": info.max_tokens,
                "beta": next((v for k, v in headers.items() if k.lower() == "anthropic-beta"), None),
                "ratelimit": ratelimit,
            })
            if key and status == 200 and not error and not sse.error and usage:
                self._record_real(tag, key, info, raw, headers, path_qs, started, nums["prompt"])
        return resp

    async def handle_status(self, request: web.Request) -> web.Response:
        if not _is_local(request):
            return web.json_response({"error": "forbidden"}, status=403)
        now = self.clock()
        return web.json_response({
            "pings_enabled": self.pings_enabled(),
            "interval_min": self.cfg.interval_s / 60, "max_idle_h": self.cfg.max_idle_s / 3600,
            "min_prompt_tokens": self.cfg.min_prompt_tokens,
            "targets": [t.summary(now) for t in self.targets.values()],
            "inflight": dict(self.inflight),
        })

    async def handle_ping(self, request: web.Request) -> web.Response:
        if not _is_local(request):
            return web.json_response({"error": "forbidden"}, status=403)
        prefix = request.query.get("key", "")
        matches = [k for k in self.targets if k.startswith(prefix)]
        if len(matches) != 1:
            return web.json_response({"error": "key must match exactly one conversation",
                                      "conversations": list(self.targets)}, status=404)
        return web.json_response(await self.ping(matches[0], forced=True))

    # ---- pings -------------------------------------------------------------

    async def ping(self, key: str, *, forced: bool = False) -> dict:
        target = self.targets.get(key)
        if target is None:
            return {"kind": "ping", "key": key, "skipped": "unknown conversation"}
        if self.inflight.get(key):
            return {"kind": "ping", "key": key, "skipped": "real request in flight"}
        body, why = make_ping_body(target.body)
        if body is None:
            target.disabled = why
            record = {"kind": "ping", "key": key, "skipped": why}
            self.log(record)
            return record

        headers = {k: v for k, v in target.headers.items() if k.lower() != "content-type"}
        headers["Content-Type"] = "application/json"
        started = self.clock()
        idle_min = round((started - target.real_started) / 60, 1)
        target.last_ping_started = started          # before awaiting: the scheduler must not double-fire
        status, usage, error, ratelimit = 0, {}, None, {}
        try:
            async with self.session.post(self.cfg.upstream + target.path_qs, data=body,
                                         headers=headers) as upstream:
                status = upstream.status
                ratelimit = _ratelimit_headers(upstream.headers)
                text = await upstream.read()
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {}
            if status == 200:
                usage = payload.get("usage") or {}
            else:
                error = str((payload.get("error") or {}).get("message")
                            or text[:300].decode("utf-8", "replace"))
        except (TimeoutError, ClientError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]

        nums = usage_numbers(usage)
        target.pings += 1
        if status == 0:
            # Network failure: the cache was not refreshed. Try again shortly
            # rather than a full interval later, while the entry may still live.
            target.last_ping_started = started - self.cfg.interval_s + NETWORK_RETRY_S
        else:
            judge_ping(target, nums, status, error)
        record = {
            "kind": "ping", "key": key, "forced": forced, "status": status, "model": target.model,
            "dur_ms": int((self.clock() - started) * 1000), "idle_min": idle_min, **nums,
            "expected_prompt": target.prompt_tokens, "error": error, "disabled": target.disabled,
            "ratelimit": ratelimit,
        }
        self.log(record)
        _LOG.info("keep-warm ping %s: HTTP %s read=%d write=%d idle=%.0fm%s", key, status,
                  nums["cache_read"], nums["cache_write"], idle_min,
                  f" disabled: {target.disabled}" if target.disabled else "")
        return record

    async def tick(self) -> None:
        now = self.clock()
        if self.pings_enabled():
            for key, target in list(self.targets.items()):
                if ping_due(target, now, interval_s=self.cfg.interval_s, max_idle_s=self.cfg.max_idle_s,
                            min_prompt_tokens=self.cfg.min_prompt_tokens,
                            inflight=self.inflight.get(key, 0)):
                    await self.ping(key)
        for key, target in list(self.targets.items()):
            if now - target.real_started > self.cfg.max_idle_s + 3600:
                self.log({"kind": "forgotten", "key": key, "pings": target.pings})
                del self.targets[key]

    async def run_scheduler(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                _LOG.exception("keep-warm tick failed")
            await asyncio.sleep(self.cfg.tick_s)


class _ProxyThread:
    """Runs the proxy on its own event loop so the bot's loop is never involved."""

    def __init__(self, cfg: ProxyConfig) -> None:
        self.cfg = cfg
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.ready = threading.Event()
        self.settled = threading.Event()
        self.error: str | None = None
        self.failed_at = 0.0
        self.running: RunningProxy | None = None

    def ensure(self) -> bool:
        with self.lock:
            if self.thread and self.thread.is_alive() and self.ready.is_set():
                return True
            if self.failed_at and time.time() - self.failed_at < 600:
                return False
            self.ready.clear()
            self.settled.clear()
            self.error = None
            self.thread = threading.Thread(target=self._run, name="wendy-cache-proxy", daemon=True)
            self.thread.start()
            self.settled.wait(10)
            if not self.ready.is_set():
                self.failed_at = time.time()
                _LOG.error("cache proxy unavailable (%s); CLI will call the API directly",
                           self.error or "start timed out")
                return False
            self.failed_at = 0.0
            return True

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            _LOG.exception("cache proxy stopped")
        finally:
            self.ready.clear()
            self.settled.set()

    async def _main(self) -> None:
        timeout = ClientTimeout(total=None, sock_connect=30, sock_read=900)
        async with ClientSession(timeout=timeout, auto_decompress=True) as session:
            running = await start(self.cfg, session)
            self.running = running
            self.ready.set()
            self.settled.set()
            _LOG.info("cache proxy listening on 127.0.0.1:%d (intercepting %s; pings %s, every %.0f min, "
                      "up to %.0f h idle)", running.port, ",".join(self.cfg.intercept_hosts),
                      "on" if running.proxy.pings_enabled() else "paused",
                      self.cfg.interval_s / 60, self.cfg.max_idle_s / 3600)
            try:
                await running.proxy.run_scheduler()
            finally:
                await running.close()


@dataclass
class RunningProxy:
    proxy: CacheProxy
    port: int                 # the HTTPS_PROXY front (CONNECT + admin)
    internal_port: int        # the internal app intercepted tunnels are piped into
    ca_pem: Path
    _runner: web.AppRunner
    _server: asyncio.base_events.Server

    async def close(self) -> None:
        self._server.close()
        await self._server.wait_closed()
        await self._runner.cleanup()


async def start(cfg: ProxyConfig, session: ClientSession, clock=time.time) -> RunningProxy:
    """Certificates, the internal app on an ephemeral loopback port, and the front on ``cfg.port``."""
    ca_pem, leaf_pem, leaf_key = await asyncio.to_thread(ensure_certs, cfg.tls_dir, cfg.intercept_hosts)
    proxy = CacheProxy(cfg, session, clock=clock)
    runner = web.AppRunner(proxy.app(), access_log=None)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.setblocking(False)
    await web.SockSite(runner, sock).start()
    internal_port = sock.getsockname()[1]
    front = TunnelFront(intercept_hosts=cfg.intercept_hosts, internal_port=internal_port,
                        ssl_ctx=server_context(leaf_pem, leaf_key), tunnel_tags=proxy.tunnel_tags)
    server = await asyncio.start_server(front.handle, "127.0.0.1", cfg.port)
    port = server.sockets[0].getsockname()[1]
    return RunningProxy(proxy, port, internal_port, ca_pem, runner, server)


_runner: _ProxyThread | None = None
_runner_lock = threading.Lock()
LOOPBACK = ("localhost", "127.0.0.1", "::1")


def proxy_env(port: int, ca_pem: Path, channel_id: int, base_env: dict | None = None) -> dict[str, str]:
    """HTTPS_PROXY settings for one conversation's CLI process.

    The proxy-auth username carries the channel. Loopback stays direct so the
    CLI's tools keep reaching Wendy's internal API (localhost:8945) unproxied.
    """
    base_env = os.environ if base_env is None else base_env
    url = f"http://ch-{channel_id}:x@127.0.0.1:{port}"
    existing = [h.strip() for h in (base_env.get("NO_PROXY") or base_env.get("no_proxy") or "").split(",") if h.strip()]
    no_proxy = ",".join(dict.fromkeys([*existing, *LOOPBACK]))
    return {"HTTPS_PROXY": url, "https_proxy": url, "NO_PROXY": no_proxy, "no_proxy": no_proxy,
            "NODE_EXTRA_CA_CERTS": str(ca_pem)}


def cli_env(channel_id: int) -> dict[str, str]:
    """Env for a main-conversation CLI process: route it through the proxy, or {}.

    Blocks for at most ~10 s on the first call while the proxy starts; call it
    via ``asyncio.to_thread`` from async code.
    """
    global _runner
    with _runner_lock:
        if _runner is None:
            cfg = ProxyConfig.from_env()
            if not cfg.enabled:
                return {}
            _runner = _ProxyThread(cfg)
    if not _runner.ensure():
        return {}
    return proxy_env(_runner.running.port, _runner.running.ca_pem, channel_id)
