"""Tests for wendy.deploy_proxy game-name validation.

``_GAME_NAME_RE`` guards the path segment interpolated into the wendy-web
``/api/games/{name}/logs`` URL, so it must reject anything that could escape
the intended path (slashes, dots, whitespace) or otherwise be unsafe.
"""
from __future__ import annotations

import asyncio
import io
import os
import shutil
import tarfile
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from wendy import api_server, deploy_proxy, task_auth
from wendy.deploy_proxy import _GAME_NAME_RE


def _is_valid(name: str) -> bool:
    return bool(_GAME_NAME_RE.match(name))


@pytest.mark.parametrize("name", [
    "a",
    "1",
    "ab",
    "my-game",
    "game123",
    "a" * 32,  # 1 + 30 middle + 1 == max length
])
def test_game_name_accepts_valid(name):
    assert _is_valid(name)


@pytest.mark.parametrize("name", [
    "",            # empty
    "A",           # uppercase not allowed
    "MyGame",      # uppercase
    "-game",       # leading hyphen
    "game-",       # trailing hyphen
    "my.game",     # dot (path traversal vector)
    "my/game",     # slash (path separator)
    "my game",     # whitespace
    "my_game",     # underscore not allowed
    "../etc",      # traversal
    "a" * 33,      # too long
])
def test_game_name_rejects_invalid(name):
    assert not _is_valid(name)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == 'nt' or not shutil.which('curl'), reason='requires Linux deploy tools')
async def test_site_helper_deploys_with_controller_capability(tmp_path, monkeypatch):
    site = tmp_path / 'sample-site'
    site.mkdir()
    (site / 'index.html').write_text('<h1>Sample</h1>')
    deployments = []

    async def deploy(request):
        assert request.headers['Authorization'] == 'Bearer test-upstream'
        form = await request.post()
        with tarfile.open(fileobj=io.BytesIO(form['files'].file.read()), mode='r:gz') as archive:
            assert archive.extractfile('./index.html').read() == b'<h1>Sample</h1>'
        deployments.append(form['name'])
        return web.json_response({'url': 'https://example.invalid/sample-site/'})

    upstream = web.Application()
    upstream.router.add_post('/api/sites/deploy', deploy)
    controller = task_auth.issue(role='controller', channel_id=7)
    worker = task_auth.issue(role='worker', task_key='test:sample')
    try:
        async with TestServer(upstream) as web_server, TestClient(TestServer(api_server.create_app(tools=frozenset({api_server.Tool.DEPLOYMENTS})))) as api:
            monkeypatch.setattr(deploy_proxy, 'WENDY_WEB_URL', str(web_server.make_url('/')).rstrip('/'))
            monkeypatch.setattr(deploy_proxy, 'WENDY_DEPLOY_TOKEN', 'test-upstream')
            script = Path(__file__).resolve().parents[1] / 'scripts/deploy.sh'
            for token in (worker, controller):
                proc = await asyncio.create_subprocess_exec(
                    'bash', str(script), site.name, cwd=tmp_path,
                    env={**os.environ, 'WENDY_API_TOKEN': token, 'WENDY_PROXY_URL': str(api.make_url('/')).rstrip('/')},
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                output, error = await asyncio.wait_for(proc.communicate(), timeout=10)
                if token == worker:
                    assert proc.returncode != 0 and b'HTTP 403' in error
                    assert not deployments
                else:
                    assert proc.returncode == 0, error.decode()
                    assert b'https://example.invalid/sample-site/' in output
                    assert deployments == ['sample-site']
                assert token.encode() not in output + error
    finally:
        task_auth.revoke(worker)
        task_auth.revoke(controller)
