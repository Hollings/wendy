"""Single-process Brain sessions. Restarting the web service signs everyone out."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass, field

BRAIN_ACCESS_CODE = os.getenv("BRAIN_ACCESS_CODE", "")
HOST = "brain.wendy.monster"
ORIGIN = "https://" + HOST
COOKIE = "__Host-wendy-brain"
SECURE = True
LIFETIME = 24 * 60 * 60
MAX_SESSIONS = 128


def is_configured() -> bool:
    return bool(BRAIN_ACCESS_CODE.strip())


def verify_code(code: str) -> bool:
    return is_configured() and hmac.compare_digest(code.encode(), BRAIN_ACCESS_CODE.encode())


@dataclass
class Session:
    expires: float
    revoked: asyncio.Event = field(default_factory=asyncio.Event)


_sessions: dict[bytes, Session] = {}
_failures: deque[tuple[float, str]] = deque()


def retry_after(client: str) -> int:
    """Sliding one-minute limits per client and across the whole service."""
    now = time.monotonic()
    while _failures and now - _failures[0][0] >= 60:
        _failures.popleft()
    recent = [ts for ts, peer in _failures if peer == client]
    if len(recent) >= 5:
        return max(1, int(61 - (now - recent[0])))
    if len(_failures) >= 50:
        return max(1, int(61 - (now - _failures[0][0])))
    return 0


def failed(client: str):
    _failures.append((time.monotonic(), client))


def _key(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def revoke(value: str):
    session = _sessions.pop(_key(value), None)
    if session:
        session.revoked.set()


def issue() -> str:
    now = time.monotonic()
    for key, session in tuple(_sessions.items()):
        if session.expires <= now or len(_sessions) >= MAX_SESSIONS:
            _sessions.pop(key).revoked.set()
    value = secrets.token_urlsafe(32)
    _sessions[_key(value)] = Session(now + LIFETIME)
    return value


def resolve(value: str) -> Session | None:
    if not value or not is_configured():
        return None
    session = _sessions.get(_key(value))
    if session and time.monotonic() >= session.expires:
        revoke(value)
        return None
    return session
