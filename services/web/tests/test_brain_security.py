"""Host separation and authentication checks with synthetic data only."""
import re
import time
from types import SimpleNamespace

import auth
import brain
import dashboard
import main
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ORIGIN = "https://brain.wendy.monster"
PUBLIC = "https://wendy.monster"
HEADERS = {"origin": ORIGIN}
ENDPOINTS = ("stats", "agents", "agents/unit", "channels", "beads", "beads/unit/log", "session")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "BRAIN_ACCESS_CODE", "fictional-login-🌱")
    monkeypatch.setattr(auth, "_sessions", {})
    auth._failures.clear()
    monkeypatch.setattr(brain, "start_watcher", lambda: None)
    monkeypatch.setattr(brain, "get_channels_map", lambda: {"1": "private-room"})
    monkeypatch.setattr(brain, "get_recent_events", lambda: [])
    monkeypatch.setattr(main, "SITES_DIR", tmp_path)
    (tmp_path / "example").mkdir()
    (tmp_path / "example/index.html").write_text("public-site")
    with TestClient(main.app, base_url=ORIGIN) as session:
        yield session
    auth._failures.clear()


def login(client):
    res = client.post("/api/brain/auth", headers=HEADERS, json={"code": auth.BRAIN_ACCESS_CODE})
    assert res.status_code == 200
    assert res.json() == {"authenticated": True}
    cookie = res.headers["set-cookie"].lower()
    assert all(key in cookie for key in ("__host-", "secure", "httponly", "path=/", "samesite=strict"))
    assert "domain=" not in cookie
    return client.cookies.get(auth.COOKIE)


def test_board_requires_private_origin_and_session(client, monkeypatch):
    monkeypatch.setattr(dashboard.task_board, 'index', lambda: {'tasks': []})
    monkeypatch.setattr(dashboard.task_board, 'detail', lambda *args: {'frames': []})
    paths = ['/api/brain/board', '/api/brain/board/chat%3Atest']
    for path in paths:
        assert client.get(path).status_code == 401
    login(client)
    for path in paths:
        assert client.get(PUBLIC + path).status_code == 404
        assert client.get(path, headers={'origin': PUBLIC}).status_code == 403
        assert client.get(path).headers['cache-control'] == 'private, no-store'
        assert client.get(path).status_code == 200


def test_separate_hosts(client):
    public = client.get(PUBLIC)
    assert "wendy<span>.</span>monster" in public.text
    assert "private-room" not in public.text and "/assets/" not in public.text
    assert client.get(PUBLIC + "/health").json() == {"status": "healthy"}
    assert client.get(PUBLIC + "/example/").text == "public-site"
    assert client.get(PUBLIC + "/example").text == "public-site"
    assert client.get(PUBLIC + "/docs").status_code == 404
    assert client.get(PUBLIC + "/openapi.json").status_code == 404
    assert client.post(PUBLIC + "/api/brain/auth", headers=HEADERS, json={"code": auth.BRAIN_ACCESS_CODE}).status_code == 404
    for url in ("/example/", "/game/example/", "/api/sites", "/webhook/unused/test", "/health", "/openapi.json"):
        assert client.get(url).status_code == 404
    login(client)
    for endpoint in ENDPOINTS:
        response = client.get(PUBLIC + "/api/brain/" + endpoint)
        assert response.status_code == 404 and "cookie" not in response.request.headers
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("wss://wendy.monster/ws/brain", headers=HEADERS):
            pytest.fail("Public domain accepted dashboard connection")


def test_private_assets(client):
    if not (dashboard.UI / "index.html").exists():
        pytest.skip("Run npm run build to exercise production frontend")
    page = client.get("/")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assets = re.findall(r'"/assets/([^"]+)"', page.text)
    assert len(assets) >= 2
    for name in assets:
        script = client.get("/assets/" + name)
        assert script.status_code == 200 and "no-store" in script.headers["cache-control"]
        assert "brain_token" not in script.text and "brain_passphrase" not in script.text
        assert "?token=" not in script.text
        assert client.get(PUBLIC + "/assets/" + name).status_code == 404


def test_private_data_requires_cookie(client):
    for endpoint in ENDPOINTS:
        response = client.get("/api/brain/" + endpoint, headers={"Authorization": "Bearer retired"})
        assert response.status_code == 401 and "no-store" in response.headers["cache-control"]
    with client.websocket_connect("wss://brain.wendy.monster/ws/brain", headers=HEADERS) as ws:
        assert ws.receive()["code"] == 4001
    key = login(client)
    assert client.get("/api/brain/channels").json() == {"channels": {"1": "private-room"}}
    assert client.get("/api/brain/channels", headers={"Origin": PUBLIC}).status_code == 403
    assert client.get("/api/brain/stats", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert client.post("/api/brain/logout", headers={"origin": PUBLIC}).status_code == 403
    assert client.post("/api/brain/logout").status_code == 403
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("wss://brain.wendy.monster/ws/brain", headers={"origin": PUBLIC}):
            pytest.fail("Sibling origin accepted")
    with client.websocket_connect("wss://brain.wendy.monster/ws/brain", headers=HEADERS) as ws:
        assert ws.receive_json()["channels"] == {"1": "private-room"}
        assert client.post("/api/brain/logout", headers=HEADERS).status_code == 200
        assert ws.receive()["code"] == 4001
    assert auth.resolve(key) is None and auth.COOKIE not in client.cookies
    assert client.get("/api/brain/session").status_code == 401


def test_session_must_travel_by_cookie(client):
    # Even a valid synthetic session must not authenticate via the old transports.
    token = login(client)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("wss://brain.wendy.monster/ws/brain?token=retired", headers=HEADERS):
            pytest.fail("Accepted a query string on the live feed")
    client.cookies.clear()
    assert client.get("/api/brain/channels", params={"token": token}).status_code == 401
    assert client.get("/api/brain/channels", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_null_origin_stays_blocked_even_for_same_origin_fetch_metadata(client):
    headers = {"Origin": "null", "Sec-Fetch-Site": "same-origin"}
    response = client.post("/api/brain/auth", headers=headers, json={"code": auth.BRAIN_ACCESS_CODE})
    assert response.status_code == 403
    assert not auth._sessions
    key = login(client)
    assert client.post("/api/brain/logout", headers=headers).status_code == 403
    assert auth.resolve(key) is not None


def test_login_budget_is_per_client_with_a_shared_ceiling(client, monkeypatch):
    now = time.monotonic()
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: now))
    for _ in range(5):
        auth.failed("peer-a")
    assert auth.retry_after("peer-a") > 0
    assert auth.retry_after("peer-b") == 0
    for i in range(45):
        auth.failed(f"other-{i}")
    assert auth.retry_after("peer-b") > 0
    now += 60
    assert auth.retry_after("peer-a") == auth.retry_after("peer-b") == 0


def test_expiry_disconnects_idle_viewers(client):
    key = login(client)
    auth.resolve(key).expires = time.monotonic() + 0.2
    with client.websocket_connect("wss://brain.wendy.monster/ws/brain", headers=HEADERS) as ws:
        assert ws.receive_json()["type"] == "channels_map"
        assert ws.receive()["code"] == 4001
    assert client.get("/api/brain/channels").status_code == 401
    assert not brain.client_count()


def test_signin_limits_and_closed_configuration(client, monkeypatch):
    assert client.post("/api/brain/auth", headers=HEADERS, json={"code": "x" * 3000}).status_code == 413
    for _ in range(5):
        assert client.post("/api/brain/auth", headers=HEADERS, json={"code": "fixture"}).status_code == 401
    limited = client.post("/api/brain/auth", headers=HEADERS, json={"code": "fixture"})
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    auth._failures.clear()
    key = login(client)
    monkeypatch.setattr(auth, "BRAIN_ACCESS_CODE", "")
    assert auth.resolve(key) is None
    assert client.get("/api/brain/session").status_code == 401
    assert client.post("/api/brain/auth", headers=HEADERS, json={"code": ""}).status_code == 503
