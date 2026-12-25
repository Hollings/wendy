"""Private origin. No deployment, user-uploaded files or game routes live here."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import auth
import brain
import task_board
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.websockets import WebSocketDisconnect

UI = Path(__file__).parent / "static" / "brain"
app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
if (UI / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=UI / "assets"))

HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
        "script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self' wss://" + auth.HOST
    ),
}


class OriginRouter:
    """Dispatch before the public app's CORS middleware and catch-all routes."""

    def __init__(self, app):
        self.public = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = Headers(scope=scope).get("host", "").lower()
            if host in (auth.HOST, auth.HOST + ":443"):
                return await app(scope, receive, send)
            if scope["path"].startswith(("/assets/", "/api/brain", "/ws/brain")):
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await JSONResponse({"detail": "Not found"}, 404, headers={"Cache-Control": "no-store"})(scope, receive, send)
        await self.public(scope, receive, send)


@app.middleware("http")
async def protect(request: Request, call_next):
    path = request.url.path
    origin = request.headers.get("origin")
    if path == "/" or path.startswith("/assets/"):
        response = await call_next(request)
    elif not path.startswith("/api/brain/"):
        response = JSONResponse({"detail": "Not found"}, 404)
    elif ((origin is not None and origin != auth.ORIGIN)
          or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
          or (request.method != "GET" and origin != auth.ORIGIN)):
        response = JSONResponse({"detail": "Origin denied"}, 403)
    elif path in ("/api/brain/auth", "/api/brain/logout") and request.method == "POST":
        response = await call_next(request)
    elif not auth.resolve(request.cookies.get(auth.COOKIE, "")):
        response = JSONResponse({"detail": "Sign in required"}, 401)
    else:
        response = await call_next(request)
    response.headers.update(HEADERS)
    return response


@app.get("/")
async def index():
    return HTMLResponse((UI / "index.html").read_text(encoding="utf-8"))


@app.post("/api/brain/auth")
async def login(request: Request):
    if not auth.is_configured():
        raise HTTPException(503, "Brain unavailable")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "JSON required")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 2048:
            raise HTTPException(413, "Request too large")
        body.extend(chunk)
    try:
        data = json.loads(body)
        code = data.get("code") if isinstance(data, dict) else None
        if not isinstance(code, str):
            raise ValueError()
        code.encode("utf-8")
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid request") from None
    # Caddy overwrites the client header. The global quota applies independently.
    peer = request.headers.get("x-wendy-client") or (request.client.host if request.client else "unknown")
    delay = auth.retry_after(peer)
    if delay:
        raise HTTPException(429, "Too many attempts. Please wait a minute.", headers={"Retry-After": str(delay)})
    if not auth.verify_code(code):
        auth.failed(peer)
        raise HTTPException(401, "Invalid code")
    auth.revoke(request.cookies.get(auth.COOKIE, ""))
    response = JSONResponse({"authenticated": True})
    response.set_cookie(auth.COOKIE, auth.issue(), max_age=auth.LIFETIME, path="/", secure=auth.SECURE,
                        httponly=True, samesite="strict")
    return response


@app.get("/api/brain/session")
async def session_status():
    return {"authenticated": True}


@app.post("/api/brain/logout")
async def logout(request: Request):
    auth.revoke(request.cookies.get(auth.COOKIE, ""))
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(auth.COOKIE, path="/", secure=auth.SECURE, httponly=True, samesite="strict")
    return response


async def _stream(websocket: WebSocket):
    await websocket.send_text(json.dumps({"type": "channels_map", "channels": brain.get_channels_map()}))
    for event in brain.get_recent_events():
        await websocket.send_text(event)
    while True:
        try:
            await asyncio.wait_for(websocket.receive_text(), timeout=60)
        except TimeoutError:
            await websocket.send_text('{"type":"ping"}')


@app.websocket("/ws/brain")
async def brain_websocket(websocket: WebSocket):
    if websocket.headers.get("origin") != auth.ORIGIN or websocket.scope["query_string"]:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    cookie = websocket.cookies.get(auth.COOKIE, "")
    session = auth.resolve(cookie)
    if not session:
        await websocket.close(code=4001)
        return
    if not brain.add_client(websocket):
        await websocket.close(code=4002)
        return
    stream = asyncio.create_task(_stream(websocket))
    revoked = asyncio.create_task(session.revoked.wait())
    try:
        done, _ = await asyncio.wait({stream, revoked}, timeout=max(0, session.expires - time.monotonic()),
                                     return_when=asyncio.FIRST_COMPLETED)
        if not done:
            # Timed out, so the session has expired. A coarse clock can wake this a tick
            # early; end the session here so the cookie stops working as the viewer drops.
            auth.revoke(cookie)
    finally:
        brain.remove_client(websocket)
        stream.cancel()
        revoked.cancel()
        result, _ = await asyncio.gather(stream, revoked, return_exceptions=True)
    if not isinstance(result, (WebSocketDisconnect, OSError)):
        await websocket.close(code=4001 if isinstance(result, asyncio.CancelledError) else 1011)


@app.get("/api/brain/stats")
async def brain_stats():
    return brain.get_stats()


@app.get("/api/brain/channels")
async def brain_channels():
    return {"channels": brain.get_channels_map()}


@app.get("/api/brain/agents")
async def brain_agents():
    return {"agents": brain.list_agents()}


@app.get("/api/brain/agents/{agent_id}")
async def brain_agent_events(agent_id: str, limit: int = Query(50, ge=1, le=500)):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", agent_id):
        raise HTTPException(400, "Invalid agent ID")
    return {"agent_id": agent_id, "events": brain.get_agent_events(agent_id, limit)}


@app.get("/api/brain/beads")
async def brain_beads():
    return {"beads": brain._read_beads_list()}


@app.get("/api/brain/board")
def brain_board():
    return task_board.index()


@app.get("/api/brain/board/{key}")
def brain_task(key: str, attempt: str = "", before: int | None = Query(None, ge=0, le=2**63 - 1)):
    data = task_board.detail(key, attempt, before)
    if data is None:
        raise HTTPException(404, "Task or attempt unavailable")
    return data


@app.get("/api/brain/beads/{task_id}/log")
async def brain_task_log(task_id: str, offset: int = Query(0, ge=0, le=2**63 - 1), log_id: str = ""):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", task_id):
        raise HTTPException(400, "Invalid task ID")
    return brain.read_task_log(task_id, offset, log_id)
