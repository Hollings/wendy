"""Prompt-cache keep-warm logic for Wendy's Claude conversations (no networking).

Why this exists: Wendy's channel conversations run close to the 1M-token
context window. The CLI caches that prefix with the 1-hour TTL, so the first
message after an hour of silence rewrites the whole context at the 1-hour
write price (2x input), while a cache read costs 0.05x input on Opus 5.5 and
resets the 1-hour timer for free. Replaying the conversation's latest request
with ``max_tokens: 0`` shortly before the hour runs out is a cache read with
no output, so it keeps the prefix warm for roughly 1/40th of a rewrite.

A 2026-10-21 replay of 34.7 days of Wendy's calls (API list prices as a proxy
for plan usage): idle-expiry rewrites were 30% of her cost; pinging every
55 minutes for at most 12 hours of silence avoided 180 of 195 rewrites and
cut total cost by about 22%.

``cache_proxy.py`` does the HTTP side; this module holds what can be tested
without a network: request classification, the ping body, SSE usage parsing
and the scheduling decision.
"""
from __future__ import annotations

import json
import re
from collections import Counter, deque
from dataclasses import dataclass, field

MESSAGES_PATH_RE = re.compile(r"^/v1/messages/?$")
# metadata.user_id carries the CLI session either as "..._session_<uuid>" or
# as a JSON string with "session_id":"<uuid>".
SESSION_RE = re.compile(
    r"session(?:_?id)?[\"'\s:=_]*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.IGNORECASE)
TAG_RE = re.compile(r"^/w/([A-Za-z0-9_.:-]{1,64})(/.*)$")


def split_tag(path: str) -> tuple[str | None, str]:
    """``/w/<tag>/v1/messages`` -> (``tag``, ``/v1/messages``); untagged paths pass through."""
    match = TAG_RE.match(path)
    if not match:
        return None, path
    return match.group(1), match.group(2)


def _count_cache_markers(body: dict) -> tuple[int, set[str]]:
    """Number of ``cache_control`` markers in the request and the TTLs they ask for."""
    count, ttls = 0, set()

    def visit(blocks):
        nonlocal count
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict):
                continue
            marker = block.get("cache_control")
            if isinstance(marker, dict):
                count += 1
                ttls.add(str(marker.get("ttl", "5m")))
            visit(block.get("content"))

    visit(body.get("system"))
    visit(body.get("tools"))
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            visit(message.get("content"))
    top = body.get("cache_control")
    if isinstance(top, dict):
        count += 1
        ttls.add(str(top.get("ttl", "5m")))
    return count, ttls


@dataclass
class RequestInfo:
    """What the proxy needs to know about one /v1/messages request body."""
    model: str
    stream: bool
    max_tokens: int | None
    n_messages: int
    n_tools: int
    session_id: str | None
    cache_markers: int
    cache_ttls: list[str]
    thinking: str | None
    effort: str | None

    @property
    def keepwarm_candidate(self) -> bool:
        """A main-loop conversation turn worth keeping warm.

        Side calls the CLI makes (titles, summaries) have no tools or use Haiku;
        our own pings and other prefill-only calls have ``max_tokens: 0``.
        """
        return (
            self.n_tools > 0
            and self.n_messages > 0
            and self.cache_markers > 0
            and "haiku" not in self.model
            and self.max_tokens != 0
        )


def parse_request(raw: bytes) -> RequestInfo | None:
    """Summarize a request body; None when it is not a JSON object."""
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(body, dict):
        return None
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    session = SESSION_RE.search(str(metadata.get("user_id") or ""))
    markers, ttls = _count_cache_markers(body)
    thinking = body.get("thinking") if isinstance(body.get("thinking"), dict) else {}
    output_config = body.get("output_config") if isinstance(body.get("output_config"), dict) else {}
    max_tokens = body.get("max_tokens")
    return RequestInfo(
        model=str(body.get("model") or "?"),
        stream=bool(body.get("stream")),
        max_tokens=max_tokens if isinstance(max_tokens, int) else None,
        n_messages=len(body.get("messages") or []),
        n_tools=len(body.get("tools") or []),
        session_id=session.group(1).lower() if session else None,
        cache_markers=markers,
        cache_ttls=sorted(ttls),
        thinking=thinking.get("type"),
        effort=output_config.get("effort"),
    )


def make_ping_body(raw: bytes) -> tuple[bytes | None, str | None]:
    """The same request as a prefill-only cache read: ``max_tokens: 0``, not streamed.

    Returns (body, None) or (None, reason) when the API would reject
    ``max_tokens: 0`` for this request shape. Everything else is kept as is:
    model, thinking and effort are part of the cached prefix, so a ping with
    different settings would write an entry the real traffic never reads.
    """
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None, "request body is not JSON"
    thinking = body.get("thinking") if isinstance(body.get("thinking"), dict) else {}
    if thinking.get("type") == "enabled":
        return None, "max_tokens 0 rejects thinking.type enabled"
    output_config = body.get("output_config") if isinstance(body.get("output_config"), dict) else {}
    if output_config.get("format"):
        return None, "max_tokens 0 rejects structured outputs"
    tool_choice = body.get("tool_choice") if isinstance(body.get("tool_choice"), dict) else {}
    if tool_choice.get("type") in ("any", "tool"):
        return None, "max_tokens 0 rejects forced tool_choice"
    body["max_tokens"] = 0
    body.pop("stream", None)   # transport only; max_tokens 0 rejects stream: true
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), None


def usage_numbers(usage: dict | None) -> dict:
    """Flatten an API ``usage`` object into the counts the proxy logs."""
    usage = usage or {}
    creation = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    out = {
        "input": int(usage.get("input_tokens") or 0),
        "cache_read": int(usage.get("cache_read_input_tokens") or 0),
        "cache_write": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_write_1h": int(creation.get("ephemeral_1h_input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
    }
    out["prompt"] = out["input"] + out["cache_read"] + out["cache_write"]
    return out


class SseUsage:
    """Incremental parser for the usage and stop reason in a Messages SSE stream."""

    def __init__(self) -> None:
        self._buf = b""
        self.usage: dict = {}
        self.model: str | None = None
        self.stop_reason: str | None = None
        self.error: str | None = None

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in self._buf:
            event, self._buf = self._buf.split(b"\n\n", 1)
            self._handle(event)

    def _handle(self, event: bytes) -> None:
        data = b"".join(line[5:].strip() for line in event.split(b"\n") if line.startswith(b"data:"))
        if not data:
            return
        try:
            payload = json.loads(data)
        except ValueError:
            return
        kind = payload.get("type")
        if kind == "message_start":
            message = payload.get("message") or {}
            self.model = message.get("model")
            self.usage.update(message.get("usage") or {})
        elif kind == "message_delta":
            self.usage.update({k: v for k, v in (payload.get("usage") or {}).items() if v is not None})
            self.stop_reason = (payload.get("delta") or {}).get("stop_reason") or self.stop_reason
        elif kind == "error":
            self.error = str((payload.get("error") or {}).get("message") or payload)[:300]


@dataclass
class Target:
    """The latest completed main-loop request of one conversation (tag + session)."""
    key: str
    tag: str
    session_id: str | None
    path_qs: str
    body: bytes
    headers: dict[str, str]
    model: str
    prompt_tokens: int
    real_started: float               # start of that request (the cache TTL counts from starts)
    last_ping_started: float | None = None
    pings: int = 0
    missed_pings: int = 0             # consecutive pings that had to write the prefix
    disabled: str | None = None
    recent_models: deque = field(default_factory=lambda: deque(maxlen=10))

    @property
    def last_refresh(self) -> float:
        return max(self.real_started, self.last_ping_started or 0.0)

    def summary(self, now: float) -> dict:
        return {
            "key": self.key, "model": self.model, "prompt_tokens": self.prompt_tokens,
            "idle_min": round((now - self.real_started) / 60, 1),
            "since_refresh_min": round((now - self.last_refresh) / 60, 1),
            "pings": self.pings, "missed_pings": self.missed_pings, "disabled": self.disabled,
        }


def conversation_key(tag: str, session_id: str | None) -> str:
    return f"{tag}:{session_id or '-'}"


def main_model(target: Target) -> str:
    """The conversation's usual model, so a one-off refusal fallback doesn't steer pings."""
    if not target.recent_models:
        return target.model
    return Counter(target.recent_models).most_common(1)[0][0]


def ping_due(target: Target, now: float, *, interval_s: float, max_idle_s: float,
             min_prompt_tokens: int, inflight: int) -> bool:
    """Whether to replay ``target`` now.

    Pings start ``interval_s`` after the last real request or ping started and
    stop once the conversation has been idle for ``max_idle_s``: past that, the
    reads spent keeping it warm add up to more than the rewrite they prevent.
    """
    if target.disabled or inflight or target.prompt_tokens < min_prompt_tokens:
        return False
    if now - target.real_started > max_idle_s:
        return False
    return now - target.last_refresh >= interval_s


def judge_ping(target: Target, usage: dict, status: int, error: str | None) -> str | None:
    """Update ``target`` from a ping result; returns the reason when pinging should stop.

    A ping that writes most of the prompt means the cache was already gone (or
    the replay no longer matches what is cached). One miss re-warms it, so it
    is tolerated; two in a row mean pings are only paying for writes.
    """
    if status != 200:
        target.disabled = f"ping HTTP {status}: {error or ''}"[:300]
        return target.disabled
    if usage["cache_write"] > 0.5 * max(usage["prompt"], 1):
        target.missed_pings += 1
        if target.missed_pings >= 2:
            target.disabled = "two pings in a row missed the cache"
            return target.disabled
    else:
        target.missed_pings = 0
    return None
