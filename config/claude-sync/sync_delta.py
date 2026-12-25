"""Python 3.9+ stdlib client for verified, append-only transcript uploads."""
import hashlib
import http.client
import json
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

BLOCK = 1024 * 1024
DEFAULT_URL = "http://127.0.0.1:8960"  # same host as the bot; CLAUDE_SYNC_URL overrides


def _hash(source, length):
    digest = hashlib.sha256()
    while length:
        block = source.read(min(BLOCK, length))
        if not block:
            raise OSError("Transcript shrank during verification")
        digest.update(block)
        length -= len(block)
    return digest.hexdigest()


def _post(config, route, headers, source=None, length=0):
    url = urlsplit(config["url"].rstrip("/") + "/api/sessions/" + route)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("Invalid sync address")
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=config.get("timeout", 25))
    try:
        conn.putrequest("POST", url.path)
        for key, value in headers.items():
            conn.putheader(key, value)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(length))
        conn.endheaders()
        while length:
            block = source.read(min(BLOCK, length))
            if not block:
                raise OSError("Transcript shrank during transmission")
            conn.send(block)
            length -= len(block)
        if conn.sock:
            conn.sock.settimeout(config.get("response_timeout", 600))
        response = conn.getresponse()
        body = response.read(8192)
        return response.status, json.loads(body) if response.status == 200 else {}
    finally:
        conn.close()


def upload(config, session_id, path, provider):
    """Check the entire stored prefix. Never replace a different or newer copy."""
    headers = {
        "X-API-Key": config["api_key"],
        "X-Sync-Machine": str(config["machine_id"])[:64],
        "X-Sync-Session": session_id[:64],
        "X-Sync-Provider": provider,
    }
    with path.open("rb") as source:
        original = os.fstat(source.fileno())
        size = original.st_size
        for _ in range(2):
            status, state = _post(config, "probe", headers)
            if status != 200:
                return status
            offset = state["size"]
            source.seek(0)
            if not (0 <= offset <= size) or _hash(source, offset) != state["sha256"]:
                return 409
            if offset == size and state["committed"]:
                return 200
            length = size - offset
            tail_digest = _hash(source, length)
            now = path.stat()
            if (now.st_ino != original.st_ino or now.st_size < size or
                    (now.st_size == size and now.st_mtime_ns != original.st_mtime_ns)):
                return 409
            source.seek(offset)
            status, result = _post(config, "delta", {
                **headers, "X-Sync-Offset": str(offset), "X-Sync-Base": state["sha256"],
                "X-Sync-Digest": tail_digest,
            }, source, length)
            if status == 409:
                continue  # Another hook won the race. Verify its new prefix.
            if status == 200 and (result.get("file_size"), result.get("appended")) != (size, length):
                raise OSError("Incomplete acknowledgment")
            return status
    return 409


if __name__ == "__main__":
    try:
        status = upload({
            "url": os.environ.get("CLAUDE_SYNC_URL") or DEFAULT_URL,
            "api_key": os.environ["CLAUDE_SYNC_KEY"],
            "machine_id": os.environ.get("CLAUDE_MACHINE_ID") or socket.gethostname(),
        }, sys.argv[1], Path(sys.argv[2]).expanduser(), "claude")
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        status = 0
    print(status)
    sys.exit(0 if status == 200 else 1)
