"""Wendy Web - Unified static sites + game servers + brain feed.

Merges wendy-sites and wendy-games into a single service.

Endpoints:
    Sites:
        POST /api/sites/deploy  - Deploy static site (tarball)
        GET  /api/sites         - List deployed sites
        DEL  /api/sites/{name}  - Delete site

    Games:
        POST /api/games/deploy        - Deploy game (tarball -> Docker container)
        GET  /api/games               - List deployed games
        GET  /api/games/{name}        - Get game status
        POST /api/games/{name}/restart
        DEL  /api/games/{name}
        GET  /api/games/{name}/logs

    Game proxying:
        WS   /game/{name}/ws          - WebSocket proxy to game container
        *    /game/{name}/{path:path} - HTTP proxy to game container

    Public homepage at / on wendy.monster.
    Dashboard, APIs and live feed only on brain.wendy.monster (dashboard.py).

    Webhooks:
        POST /webhook/{token}
        GET  /webhook/{token}/test

    Static site serving (catch-all, last):
        GET  /{site_name}/{path:path}
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import time
import uuid
from functools import wraps
from pathlib import Path
from typing import Literal

# Surface module INFO logs (brain watcher, etc.) in docker logs. Without this,
# `_LOG = logging.getLogger(__name__)` in brain.py silently drops everything
# because uvicorn only configures its own loggers.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

import auth  # noqa: E402
import brain  # noqa: E402
import dashboard  # noqa: E402
import httpx  # noqa: E402
from fastapi import (  # noqa: E402
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
)
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

app = FastAPI(title="Wendy Web", version="1.0.0", openapi_url=None, docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost:\d+|127\.0\.0\.1:\d+|wendy\.monster|.*\.wendy\.monster)$",
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# =============================================================================
# Configuration
# =============================================================================

DEPLOY_TOKEN: str = os.environ.get("DEPLOY_TOKEN", "")
STATIC_DIR: Path = Path(__file__).parent / "static"

app.add_middleware(dashboard.OriginRouter)

# Sites
SITES_DIR: Path = Path(os.environ.get("SITES_DIR", "/data/sites"))
MAX_UPLOAD_SIZE: int = 50 * 1024 * 1024
BASE_URL: str = os.environ.get("BASE_URL", "https://wendy.monster")
SITE_NAME_RE: re.Pattern = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}[a-z0-9]$|^[a-z0-9]$")
RESERVED_NAMES = {"api", "health", "admin", "static", "assets", "ws", "brain", "game", "webhook", "avatar"}

# Games
GAMES_TOKEN: str = os.environ.get("GAMES_TOKEN", DEPLOY_TOKEN)
GAMES_DIR: Path = Path(os.environ.get("GAMES_DIR", "/data/games"))
HOST_GAMES_DIR: str = os.environ.get("HOST_GAMES_DIR", str(GAMES_DIR))
RUNTIME_DIR: Path = Path(os.environ.get("RUNTIME_DIR", "/app/runtime"))
BASE_PORT: int = int(os.environ.get("BASE_PORT", "8921"))
MAX_GAMES: int = int(os.environ.get("MAX_GAMES", "20"))
DOCKER_NETWORK: str = os.environ.get("DOCKER_NETWORK", "wendy_default")
PORTS_FILE: Path = GAMES_DIR / "ports.json"

# Wendy integration
WENDY_DATA_DIR: Path = Path("/data/wendy")
WENDY_DB_PATH: Path = Path(os.getenv("WENDY_DB_PATH", "/data/wendy/shared/wendy.db"))
WEBHOOKS_FILE: Path = WENDY_DATA_DIR / "secrets" / "webhooks.json"
WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "")
WEBHOOK_MAX_PAYLOAD: int = 1024 * 1024
WEBHOOK_RATE_LIMIT: int = 10

_webhook_rate_limits: dict[str, list[float]] = {}
_ports_lock = asyncio.Lock()

SITES_DIR.mkdir(parents=True, exist_ok=True)
GAMES_DIR.mkdir(parents=True, exist_ok=True)


# =============================================================================
# Startup
# =============================================================================


@app.on_event("startup")
async def startup() -> None:
    if auth.is_configured():
        brain.start_watcher()


# =============================================================================
# Shared helpers
# =============================================================================


def _verify_token(authorization: str | None, token: str) -> None:
    if not token:
        raise HTTPException(status_code=500, detail="Server not configured")
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization required")
    t = authorization.removeprefix("Bearer ")
    if not hmac.compare_digest(t, token):
        raise HTTPException(status_code=403, detail="Invalid token")


def _valid_name(name: str) -> bool:
    return bool(name) and bool(SITE_NAME_RE.fullmatch(name))


def _check_content_length(request: Request, limit: int, detail: str) -> None:
    """Reject oversized uploads early, before buffering the whole body.

    The post-read size check remains as the backstop for requests that omit
    or lie about Content-Length.
    """
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > limit:
        raise HTTPException(status_code=413, detail=detail)


def _safe_extract(tar_path: Path, dest_dir: Path) -> None:
    resolved_dest = dest_dir.resolve()
    with tarfile.open(tar_path, "r:gz") as tar:
        members = []
        for member in tar.getmembers():
            if Path(member.name).is_absolute():
                raise HTTPException(status_code=400, detail="Tarball contains absolute paths")
            # Use is_relative_to() instead of startswith() to prevent the
            # prefix-confusion attack where dest="/data/sites/foo" falsely
            # accepts a resolved path of "/data/sites/fooBAR/evil".
            if not (resolved_dest / member.name).resolve().is_relative_to(resolved_dest):
                raise HTTPException(status_code=400, detail="Tarball contains path traversal")
            # Skip hidden files/dirs (any path component starting with ".")
            if any(part.startswith(".") for part in Path(member.name).parts):
                continue
            members.append(member)
        tar.extractall(dest_dir, members=members, filter="data")


# =============================================================================
# Static sites
# =============================================================================


@app.post("/api/sites/deploy")
async def deploy_site(
    request: Request,
    name: str = Form(...),
    files: UploadFile = File(...),
    authorization: str | None = Header(None),
) -> JSONResponse:
    _verify_token(authorization, DEPLOY_TOKEN)
    if not _valid_name(name):
        raise HTTPException(status_code=400, detail="Invalid site name")
    if name in RESERVED_NAMES:
        raise HTTPException(status_code=400, detail=f"Name '{name}' is reserved")
    _check_content_length(request, MAX_UPLOAD_SIZE, "Upload too large (max 50MB)")

    content = await files.read()
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail="Upload too large (max 50MB)")

    tmp_tar = Path(f"/tmp/site_{name}.tar.gz")
    try:
        tmp_tar.write_bytes(content)
        if not tarfile.is_tarfile(tmp_tar):
            raise HTTPException(status_code=400, detail="Not a valid tarball")

        site_dir = SITES_DIR / name
        if (SITES_DIR / ".archived" / name).exists():
            raise HTTPException(409, "Restore the archived site before deploying")
        if site_dir.exists():
            shutil.rmtree(site_dir)
        site_dir.mkdir(parents=True)

        _safe_extract(tmp_tar, site_dir)

        if not (site_dir / "index.html").exists() and not (site_dir / "index.htm").exists():
            shutil.rmtree(site_dir)
            raise HTTPException(status_code=400, detail="Site must contain index.html")

        url = f"{BASE_URL}/{name}/"
        return JSONResponse({"success": True, "url": url, "message": f"Site deployed at {url}"})
    finally:
        tmp_tar.unlink(missing_ok=True)


@app.get("/api/sites")
async def list_sites(authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, DEPLOY_TOKEN)
    sites = [
        {"name": d.name, "url": f"{BASE_URL}/{d.name}/"}
        for d in SITES_DIR.iterdir() if d.is_dir() and _valid_name(d.name)
    ]
    return {"sites": sites}


@app.delete("/api/sites/{name}")
async def delete_site(name: str, authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, DEPLOY_TOKEN)
    if not _valid_name(name):
        raise HTTPException(400, "Invalid site name")
    site_dir = SITES_DIR / name
    if not site_dir.exists():
        raise HTTPException(status_code=404, detail="Site not found")
    shutil.rmtree(site_dir)
    return {"success": True}


# =============================================================================
# Games
# =============================================================================


def _load_registry() -> dict[str, int | dict[str, int]]:
    if PORTS_FILE.exists():
        return json.loads(PORTS_FILE.read_text())
    return {}


def _load_ports(field: Literal["slot", "port"] = "slot") -> dict[str, int]:
    # Legacy entries use the same number for both the slot and the host binding.
    return {name: entry if isinstance(entry, int) else entry[field]
            for name, entry in _load_registry().items()}


def _save_ports(ports: dict[str, int | dict[str, int]]) -> None:
    tmp = PORTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(ports, indent=2))
    tmp.replace(PORTS_FILE)


async def _allocate_port(game_name: str) -> int:
    async with _ports_lock:
        ports = _load_ports()
        if game_name in ports:
            return ports[game_name]
        used = set(ports.values())
        for port in range(BASE_PORT, BASE_PORT + MAX_GAMES):
            if port not in used:
                registry = _load_registry()
                registry[game_name] = port
                _save_ports(registry)
                return port
    raise HTTPException(status_code=503, detail=f"No available ports (max {MAX_GAMES} games)")


async def _release_port(game_name: str) -> None:
    async with _ports_lock:
        ports = _load_registry()
        if game_name in ports:
            del ports[game_name]
            _save_ports(ports)


def _container_name(game_name: str) -> str:
    return f"wendy-game-{game_name}"


async def _docker(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    """Run a docker command without blocking the event loop."""
    proc = await asyncio.create_subprocess_exec(
        "docker", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    result = subprocess.CompletedProcess(
        ["docker"] + args, proc.returncode or 0,
        stdout.decode(errors="replace"), stderr.decode(errors="replace"),
    )
    if check and result.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Docker error: {result.stderr}")
    return result


async def _is_running(game_name: str) -> bool:
    result = await _docker(["ps", "-q", "-f", f"name={_container_name(game_name)}"], check=False)
    return bool(result.stdout.strip())


async def _start_game(name: str, slot: int) -> int:
    port = _load_ports("port")[name]
    cname = _container_name(name)
    host_game_dir = f"{HOST_GAMES_DIR}/{name}"
    args = [
        "run", "-d",
        "--name", cname,
        "--restart", "unless-stopped",
        "--network", DOCKER_NETWORK,
        "-p", f"0.0.0.0:{port}:8000",
        "-v", f"{host_game_dir}:/app/game:ro",
        "-v", f"{host_game_dir}/state.json:/data/state.json",
        "-e", "PORT=8000",
        "-e", "STATE_FILE=/data/state.json",
        "--memory", "256m",
        "--cpus", "0.5",
        "wendy-games-runtime",
    ]
    attempt = await _docker(args, check=False)
    if attempt.returncode == 0:
        return port
    error = attempt.stderr.lower()
    if "port is already allocated" not in error and "address already in use" not in error:
        raise HTTPException(500, f"Docker error: {attempt.stderr}")
    # Docker creates a named container before it tries to bind the port.
    await _docker(["rm", cname])
    args[args.index("-p") + 1] = "0.0.0.0::8000"
    await _docker(args)
    binding = await _docker(["port", cname, "8000/tcp"])
    port = int(binding.stdout.strip().splitlines()[0].rsplit(":", 1)[1])
    registry = _load_registry()
    registry[name] = {"slot": slot, "port": port}
    _save_ports(registry)
    return port


# A game port, container and state file must change ownership together.
_game_mutations = asyncio.Lock()


def _serialize_game_change(handler):
    @wraps(handler)
    async def serialized(*args, **kwargs):
        async with _game_mutations:
            return await handler(*args, **kwargs)
    return serialized


@app.post("/api/games/deploy")
@_serialize_game_change
async def deploy_game(
    request: Request,
    name: str = Form(...),
    files: UploadFile = File(...),
    authorization: str | None = Header(None),
) -> JSONResponse:
    _verify_token(authorization, GAMES_TOKEN)
    if not _valid_name(name):
        raise HTTPException(status_code=400, detail="Invalid game name")
    _check_content_length(request, 10 * 1024 * 1024, "Upload too large (max 10MB)")

    content = await files.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Upload too large (max 10MB)")

    if (GAMES_DIR / ".archived" / name).exists():
        raise HTTPException(409, "Restore the archived game before deploying")
    game_dir = GAMES_DIR / name
    tmp_tar = Path(f"/tmp/game_{name}.tar.gz")
    try:
        tmp_tar.write_bytes(content)
        if not tarfile.is_tarfile(tmp_tar):
            raise HTTPException(status_code=400, detail="Not a valid tarball")

        state_backup = None
        state_file = game_dir / "state.json"
        if state_file.exists():
            state_backup = state_file.read_text()

        dir_existed = game_dir.exists()
        if dir_existed:
            shutil.rmtree(game_dir)
        game_dir.mkdir(parents=True)

        _safe_extract(tmp_tar, game_dir)

        if state_backup:
            state_file.write_text(state_backup)
        elif not state_file.exists():
            state_file.write_text("{}")

        os.chown(state_file, 1993, 1993)

        if not (game_dir / "server.ts").exists():
            shutil.rmtree(game_dir)
            raise HTTPException(status_code=400, detail="server.ts not found")

        port_preexisting = name in _load_ports()
        port = await _allocate_port(name)
        cname = _container_name(name)
        await _docker(["stop", cname], check=False)
        await _docker(["rm", cname], check=False)

        try:
            port = await _start_game(name, port)
        except HTTPException:
            # Roll back what this request created so a failed deploy doesn't
            # leak a phantom port allocation or orphaned game dir. On a failed
            # *re*deploy the port and dir belong to the pre-existing game, so
            # leave them alone.
            if not port_preexisting:
                await _release_port(name)
            if not dir_existed and game_dir.exists():
                shutil.rmtree(game_dir)
            raise

        return JSONResponse({
            "success": True,
            "url": f"{BASE_URL}/game/{name}/",
            "ws": f"wss://{BASE_URL.split('://', 1)[-1]}/game/{name}/ws",
            "port": port,
            "message": f"Game '{name}' deployed",
        })
    finally:
        tmp_tar.unlink(missing_ok=True)


@app.get("/api/games")
async def list_games(authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, GAMES_TOKEN)
    ports = _load_ports("port")
    games = []
    for n, p in ports.items():
        games.append({"name": n, "port": p, "url": f"{BASE_URL}/game/{n}/", "running": await _is_running(n)})
    return {"games": games}


@app.get("/api/games/{name}")
async def get_game(name: str, authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, GAMES_TOKEN)
    ports = _load_ports("port")
    if name not in ports:
        raise HTTPException(status_code=404, detail="Game not found")
    return {"name": name, "port": ports[name], "url": f"{BASE_URL}/game/{name}/", "running": await _is_running(name)}


@app.post("/api/games/{name}/restart")
@_serialize_game_change
async def restart_game(name: str, authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, GAMES_TOKEN)
    if name not in _load_ports():
        raise HTTPException(status_code=404, detail="Game not found")
    await _docker(["restart", _container_name(name)])
    return {"success": True}


@app.delete("/api/games/{name}")
@_serialize_game_change
async def delete_game(name: str, authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, GAMES_TOKEN)
    if not _valid_name(name) or (GAMES_DIR / ".archived" / name).exists():
        raise HTTPException(409, "Cannot delete an archived game")
    ports = _load_ports()
    if name not in ports:
        raise HTTPException(status_code=404, detail="Game not found")
    cname = _container_name(name)
    await _docker(["stop", cname], check=False)
    await _docker(["rm", cname], check=False)
    game_dir = GAMES_DIR / name
    if game_dir.exists():
        shutil.rmtree(game_dir)
    await _release_port(name)
    return {"success": True}


DeploymentKind = Literal["site", "game"]


def _deployment_root(kind: DeploymentKind, authorization: str | None) -> Path:
    _verify_token(authorization, DEPLOY_TOKEN if kind == "site" else GAMES_TOKEN)
    return SITES_DIR if kind == "site" else GAMES_DIR


@app.get("/api/deployments/{kind}")
async def deployment_inventory(kind: DeploymentKind, authorization: str | None = Header(None)) -> dict:
    root = _deployment_root(kind, authorization)
    archives = root / ".archived"
    archived = sorted(p.name for p in archives.iterdir() if _valid_name(p.name)) if archives.exists() else []
    if kind == "game":
        ports = _load_ports()
        pool = set(range(BASE_PORT, BASE_PORT + MAX_GAMES))
        return {
            "active": sorted(ports), "archived": archived,
            "free_slots": len(pool.difference(ports.values())),
            "using_slots": sorted(name for name, port in ports.items() if port in pool),
        }
    active = sorted(p.name for p in root.iterdir() if p.is_dir() and _valid_name(p.name))
    return {"active": active, "archived": archived}


async def _remove_game_container(name: str) -> None:
    cname = _container_name(name)
    result = await _docker(["ps", "-aq", "--filter", f"name=^/{cname}$"])
    if result.stdout.strip():
        await _docker(["stop", cname])
        await _docker(["rm", cname])


@app.post("/api/deployments/{kind}/{name}/{action}")
@_serialize_game_change
async def change_deployment(kind: DeploymentKind, name: str, action: Literal["archive", "restore"],
                            authorization: str | None = Header(None)) -> dict:
    root = _deployment_root(kind, authorization)
    if not _valid_name(name):
        raise HTTPException(400, "Invalid deployment name")
    live = root / name
    archived = root / ".archived" / name
    archived.parent.mkdir(exist_ok=True)
    if kind == "site":
        src, dest = (live, archived) if action == "archive" else (archived, live)
        if src.is_dir():
            if dest.exists():
                raise HTTPException(409, "Destination already exists")
            src.rename(dest)
        elif not dest.is_dir():
            raise HTTPException(404, "Site not found")
    else:
        # An archive marker keeps the original bind mount and saved state intact.
        # Write it first so an interrupted operation can be retried safely.
        if not live.is_dir() or (name not in _load_ports() and not archived.exists()):
            raise HTTPException(404, "Game not found")
        if action == "archive":
            archived.touch(exist_ok=True)
            await _remove_game_container(name)
            await _release_port(name)
        elif archived.exists():
            port = await _allocate_port(name)
            try:
                await _remove_game_container(name)
                await _start_game(name, port)
            except HTTPException:
                # A failed docker run can still create a container.
                await _remove_game_container(name)
                await _release_port(name)
                raise
            archived.unlink()
    return {"name": name, "kind": kind, "status": "archived" if action == "archive" else "active"}


@app.get("/api/games/{name}/logs")
async def game_logs(name: str, lines: int = 50, authorization: str | None = Header(None)) -> dict:
    _verify_token(authorization, GAMES_TOKEN)
    if name not in _load_ports():
        raise HTTPException(status_code=404, detail="Game not found")
    result = await _docker(["logs", "--tail", str(lines), _container_name(name)], check=False)
    return {"name": name, "logs": result.stdout + result.stderr}


# =============================================================================
# Game proxying
# =============================================================================


@app.websocket("/game/{name}/ws")
async def proxy_websocket(websocket: WebSocket, name: str) -> None:
    import websockets as ws_lib

    if name not in _load_ports():
        await websocket.close(code=4004, reason="Game not found")
        return

    cname = _container_name(name)
    await websocket.accept()

    try:
        async with ws_lib.connect(f"ws://{cname}:8000") as backend:
            async def fwd_to_backend():
                try:
                    while True:
                        data = await websocket.receive_text()
                        await backend.send(data)
                except WebSocketDisconnect:
                    pass

            async def fwd_to_client():
                try:
                    async for msg in backend:
                        await websocket.send_text(msg)
                except Exception:
                    pass

            # Run both directions as tasks; when either side hangs up, cancel
            # the other so we don't hold the backend connection open waiting
            # for traffic that will never come. Exiting the `async with`
            # closes the backend connection.
            tasks = [asyncio.create_task(fwd_to_backend()), asyncio.create_task(fwd_to_client())]
            _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    except Exception as e:
        try:
            await websocket.close(code=1011, reason=str(e)[:100])
        except Exception:
            pass


def _strip_proxy_headers(headers: dict) -> dict:
    skip = {"content-encoding", "content-length", "transfer-encoding"}
    return {k: v for k, v in headers.items() if k.lower() not in skip}


@app.get("/game/{name}/")
async def proxy_game_root(name: str) -> Response:
    if name not in _load_ports():
        raise HTTPException(status_code=404, detail="Game not found")
    cname = _container_name(name)
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(f"http://{cname}:8000/")
        return Response(content=resp.content, status_code=resp.status_code,
                        headers=_strip_proxy_headers(dict(resp.headers)))


@app.api_route("/game/{name}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy_game(name: str, path: str, request: Request) -> Response:
    if name not in _load_ports():
        raise HTTPException(status_code=404, detail="Game not found")
    cname = _container_name(name)
    url = f"http://{cname}:8000/{path}"
    if request.query_params:
        url += f"?{request.query_params}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in {"host", "accept-encoding"}}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.request(request.method, url, headers=headers, content=await request.body())
        return Response(content=resp.content, status_code=resp.status_code,
                        headers=_strip_proxy_headers(dict(resp.headers)))


# =============================================================================
# Public homepage
# =============================================================================


@app.get("/api/ssh/{operation}", include_in_schema=False)
@app.post("/api/ssh/{operation}", include_in_schema=False)
async def ssh_setup(request: Request, operation: str) -> Response:
    """Forward only the installer and its two bounded calls to an isolated Unix socket."""
    allowed = {"GET": {"setup.sh", "setup.ps1"}, "POST": {"prepare", "finish"}}
    if (operation not in allowed[request.method] or request.url.hostname != 'wendy.monster'
            or request.url.query or request.headers.get("origin") or request.headers.get("content-encoding")):
        raise HTTPException(404)
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 2048:
            raise HTTPException(413)
        body.extend(part)
    if request.method == "GET" and body:
        raise HTTPException(400)
    transport = httpx.AsyncHTTPTransport(uds="/run/wendy-pairing/setup.sock")
    try:
        async with httpx.AsyncClient(transport=transport, timeout=45) as client:
            response = await client.request(request.method, "http://pairing/" + operation, content=bytes(body))
    except httpx.HTTPError:
        raise HTTPException(503, "SSH setup unavailable") from None
    if response.status_code != 200:
        raise HTTPException(503, "SSH setup unavailable")
    return Response(response.content, media_type="text/plain",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/")
async def homepage() -> HTMLResponse:
    nonce = uuid.uuid4().hex
    html = (STATIC_DIR / "home.html").read_text(encoding="utf-8").replace("{{nonce}}", nonce)
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; img-src data:"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })


# =============================================================================
# Webhooks
# =============================================================================


def _load_webhooks() -> dict:
    if not WEBHOOKS_FILE.exists():
        return {}
    try:
        return json.loads(WEBHOOKS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _validate_webhook_token(token: str) -> dict | None:
    for name, config in _load_webhooks().items():
        stored = config.get("token")
        if isinstance(stored, str) and stored and hmac.compare_digest(stored, token):
            return {"name": name, **config}
    return None


def _check_rate_limit(token: str) -> bool:
    now = time.time()
    minute_ago = now - 60
    _webhook_rate_limits.setdefault(token, [])
    _webhook_rate_limits[token] = [ts for ts in _webhook_rate_limits[token] if ts > minute_ago]
    if len(_webhook_rate_limits[token]) >= WEBHOOK_RATE_LIMIT:
        return False
    _webhook_rate_limits[token].append(now)
    return True


def _detect_source(headers: dict) -> tuple[str, str]:
    if "x-github-event" in headers:
        return "github", headers["x-github-event"]
    if "x-gitlab-event" in headers:
        return "gitlab", headers["x-gitlab-event"]
    if "x-event-key" in headers:
        return "bitbucket", headers["x-event-key"]
    return "webhook", "unknown"


def _format_github(event_type: str, payload: dict) -> str:
    repo = payload.get("repository", {}).get("full_name", "unknown")
    sender = payload.get("sender", {}).get("login", "someone")
    if event_type == "push":
        commits = payload.get("commits", [])
        branch = payload.get("ref", "").replace("refs/heads/", "")
        if len(commits) == 1:
            msg = commits[0].get("message", "").split("\n")[0][:50]
            return f'{sender} pushed to {branch} in {repo}: "{msg}"'
        return f"{sender} pushed {len(commits)} commits to {branch} in {repo}"
    if event_type == "pull_request":
        pr = payload.get("pull_request", {})
        return f'{sender} {payload.get("action", "updated")} PR #{pr.get("number")} in {repo}: "{pr.get("title", "")[:50]}"'
    if event_type == "issues":
        issue = payload.get("issue", {})
        return f'{sender} {payload.get("action", "updated")} issue #{issue.get("number")} in {repo}: "{issue.get("title", "")[:50]}"'
    if event_type == "ping":
        return f"GitHub ping from {repo} - webhook configured successfully"
    return f"GitHub {event_type} event from {sender} in {repo}"


def _format_summary(source: str, event_type: str, payload: dict) -> str:
    if source == "github":
        return _format_github(event_type, payload)
    return f"Webhook event: {event_type}"


def _write_notification(channel_id: str, source: str, event_type: str, summary: str, payload: dict) -> None:
    try:
        channel_id_int = int(channel_id)
    except ValueError:
        return
    payload_str = json.dumps({"event_type": event_type, "raw": payload})
    try:
        WENDY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(WENDY_DB_PATH, timeout=30.0) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type TEXT NOT NULL, source TEXT NOT NULL, channel_id INTEGER,
                    title TEXT NOT NULL, payload TEXT,
                    seen_by_wendy INTEGER DEFAULT 0, seen_by_proxy INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute(
                "INSERT INTO notifications (type, source, channel_id, title, payload) VALUES (?,?,?,?,?)",
                ("webhook", source, channel_id_int, summary, payload_str),
            )
            conn.execute("""
                DELETE FROM notifications WHERE id NOT IN (
                    SELECT id FROM notifications ORDER BY created_at DESC LIMIT 100
                )
            """)
            conn.commit()
    except Exception as e:
        print(f"Failed to write webhook notification: {e}")


@app.post("/webhook/{token}")
async def receive_webhook(token: str, request: Request) -> JSONResponse:
    config = _validate_webhook_token(token)
    if not config:
        raise HTTPException(status_code=404, detail="Not found")
    if not _check_rate_limit(token):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    _check_content_length(request, WEBHOOK_MAX_PAYLOAD, "Payload too large")

    body = await request.body()

    if WEBHOOK_SECRET:
        sig = request.headers.get("x-hub-signature-256")
        if not sig:
            raise HTTPException(status_code=401, detail="Missing signature")
        expected = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise HTTPException(status_code=403, detail="Invalid signature")

    if len(body) > WEBHOOK_MAX_PAYLOAD:
        raise HTTPException(status_code=413, detail="Payload too large")

    try:
        payload = json.loads(body) if body else {}
    except json.JSONDecodeError:
        payload = {"raw": body.decode("utf-8", errors="replace")}

    headers = {k.lower(): v for k, v in request.headers.items()}
    source, event_type = _detect_source(headers)
    summary = _format_summary(source, event_type, payload)
    _write_notification(config["channel_id"], source, event_type, summary, payload)

    return JSONResponse({"success": True, "message": "Webhook received", "event_id": str(uuid.uuid4())})


@app.get("/webhook/{token}/test")
async def test_webhook(token: str) -> JSONResponse:
    config = _validate_webhook_token(token)
    if not config:
        raise HTTPException(status_code=404, detail="Not found")
    return JSONResponse({"valid": True, "channel": config["name"]})


# =============================================================================
# Avatar static files
# =============================================================================

AVATAR_DIR: Path = STATIC_DIR / "avatar"


@app.get("/avatar/")
async def serve_avatar_root() -> FileResponse:
    return FileResponse(AVATAR_DIR / "index.html")


@app.get("/avatar/{path:path}")
async def serve_avatar(path: str) -> FileResponse:
    file_path = (AVATAR_DIR / path).resolve()
    if not file_path.is_relative_to(AVATAR_DIR.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    media_type = None
    if path.endswith(".js"):
        media_type = "application/javascript"
    elif path.endswith(".css"):
        media_type = "text/css"
    return FileResponse(file_path, media_type=media_type)


# =============================================================================
# Health
# =============================================================================


@app.get("/health")
async def health() -> dict:
    return {"status": "healthy"}


# =============================================================================
# Static site serving (catch-all -- must be last)
# =============================================================================


@app.get("/{site_name}")
async def serve_site_root(site_name: str) -> FileResponse:
    if not _valid_name(site_name):
        raise HTTPException(status_code=404, detail="Site not found")
    return await serve_site(site_name, "index.html")


@app.get("/{site_name}/{path:path}")
async def serve_site(site_name: str, path: str = "") -> FileResponse:
    if not _valid_name(site_name):
        raise HTTPException(status_code=404, detail="Site not found")
    site_dir = (SITES_DIR / site_name).resolve()
    if not site_dir.is_relative_to(SITES_DIR.resolve()) or not site_dir.exists():
        raise HTTPException(status_code=404, detail="Site not found")

    # Use is_relative_to() instead of startswith() to prevent the
    # prefix-confusion attack (site "foo" reading sibling "foobar").
    file_path = (site_dir / (path or "index.html")).resolve()
    if not file_path.is_relative_to(site_dir):
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.exists():
        html_path = file_path.with_suffix(".html")
        if html_path.exists():
            file_path = html_path.resolve()
            if not file_path.is_relative_to(site_dir):
                raise HTTPException(status_code=403, detail="Access denied")
        else:
            raise HTTPException(status_code=404, detail="Not found")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Not found")

    return FileResponse(file_path)
