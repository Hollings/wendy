import httpx
import main
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def relay(monkeypatch):
    requests = []

    def record(request):
        requests.append(request)
        return httpx.Response(200, content=b'fixture')

    def socket(*, uds):
        assert uds == '/run/wendy-pairing/setup.sock'
        return httpx.MockTransport(record)

    monkeypatch.setattr(main.httpx, 'AsyncHTTPTransport', socket)
    return TestClient(main.app, base_url='https://wendy.monster'), requests


def test_only_fixed_paths_reach_setup_socket(relay):
    client, requests = relay
    for path in ('setup.ps1', 'setup.sh'):
        res = client.get('/api/ssh/' + path)
        assert res.content == b'fixture' and 'no-store' in res.headers['cache-control']
    for path in ('prepare', 'finish'):
        res = client.post('/api/ssh/' + path, content=b'one-time-code', headers={'Authorization':'private'})
        assert res.content == b'fixture'
        assert requests[-1].content == b'one-time-code' and 'Authorization' not in requests[-1].headers
    assert [r.url.path for r in requests] == ['/setup.ps1', '/setup.sh', '/prepare', '/finish']


def test_other_inputs_blocked_before_relay(relay):
    client, requests = relay
    assert client.post('/api/ssh/prepare', content=b'x'*2049).status_code == 413
    assert client.post('/api/ssh/prepare', headers={'Origin':'https://wendy.monster'}).status_code == 404
    for path in ['prepare', 'finish', 'other', 'setup.sh?x=1', 'tasks', 'health']:
        assert client.get('/api/ssh/' + path).status_code == 404
    assert client.post('/api/ssh/setup.ps1').status_code == 404
    for host in ['brain.wendy.monster', 'invalid.example']:
        assert client.get('https://' + host + '/api/ssh/setup.sh').status_code == 404
    assert not requests
