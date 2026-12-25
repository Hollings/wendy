"""Bridge the controller's bounded audio upload to one disposable Codex process."""
from __future__ import annotations

import asyncio
import json
import uuid

from aiohttp import web

_MAX_SECONDS = 300
_MAX_CLIP = _MAX_SECONDS * 48000  # mono s16le, 24 kHz
_MAX_HEADER = 32768
_LOCK = web.AppKey("media_lock", asyncio.Lock)


def _command(name: str) -> list[str]:
    # No bot files, credentials, Docker socket, host paths or forwarded environment.
    return [
        "docker", "run", "--rm", "--init", "-i", "--name", name, "--pull=never",
        "--log-driver=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m", "--pids-limit=128", "--memory=768m", "--cpus=2",
        "--mount", "type=volume,source=wendy-media-codex,target=/login", "wendy-media:active",
    ]


async def _run(payload: bytes, authorized) -> dict:
    name = "wendy-listen-" + uuid.uuid4().hex
    proc = await asyncio.create_subprocess_exec(
        *_command(name), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    io = asyncio.create_task(proc.communicate(payload))
    try:
        async with asyncio.timeout(150):
            while not io.done():
                if not authorized():
                    raise web.HTTPConflict(text="Conversation turn ended.")
                await asyncio.wait([io], timeout=1)
            output, _ = io.result()
        if proc.returncode or not output:
            raise RuntimeError("Media service unavailable")
        result = json.loads(output)
        if not isinstance(result, dict) or not (result.get("analysis") or result.get("error")):
            raise ValueError("Invalid media service response")
        return result
    finally:
        if proc.returncode is None:
            # Killing the client alone can leave the container running on the Docker host.
            cleanup = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", name,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(cleanup.wait(), 5)
            except TimeoutError:
                cleanup.kill()
                await cleanup.wait()
            if proc.returncode is None:
                proc.kill()
        await asyncio.gather(io, return_exceptions=True)


def _error(message: str, status: int):
    return web.json_response({"error": message}, status=status)


async def handle(request: web.Request, authorized) -> web.Response:
    # The client decodes as the conversation user. No paths or URLs cross the API.
    if request.content_type != "application/octet-stream" or request.headers.get("Content-Encoding"):
        return _error("Use analyze_media FILE [QUESTION].", 415)
    if not request.content_length or request.content_length > _MAX_CLIP + _MAX_HEADER:
        return _error(f"Expected a clip of up to {_MAX_SECONDS} seconds.", 413)
    payload = await request.read()
    header, sep, pcm = payload.partition(b"\n")
    if not sep or len(header) >= _MAX_HEADER or not pcm or len(pcm) % 2 or len(pcm) > _MAX_CLIP:
        return _error("Invalid audio clip.", 400)
    try:
        question = json.loads(header)["question"]
    except (KeyError, ValueError, TypeError, RecursionError):
        return _error("Invalid question.", 400)
    if not isinstance(question, str) or not question.strip() or len(question) > 4096:
        return _error("Question must be 1 to 4096 characters.", 400)
    if not authorized():
        return _error("Conversation turn ended.", 409)
    lock = request.app[_LOCK]
    if lock.locked():
        return _error("Analyze Media is busy with another clip.", 429)
    async with lock:
        try:
            result = await _run(payload, authorized)
        except TimeoutError:
            return _error("Analyze Media timed out. Try a shorter excerpt.", 504)
        except (RuntimeError, OSError, ValueError):
            return _error("Analyze Media service unavailable.", 503)
        if not authorized():
            return _error("Conversation turn ended.", 409)
        return web.json_response(result, status=502 if result.get("error") else 200)


def register(app: web.Application, handler):
    app[_LOCK] = asyncio.Lock()
    app.router.add_post("/api/analyze_media", handler)
