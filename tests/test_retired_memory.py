"""Old flags and deploy files cannot silently reconnect the paid memory stack."""
from pathlib import Path

from wendy import api_server
from wendy.cli import build_cli_command


def test_old_enabled_flag_does_not_register_memory_runtime(monkeypatch):
    monkeypatch.setenv('WENDY_MEMORY_ENABLED', 'true')
    cmd = build_cli_command('claude', 'saved', False, '', {'name': 'chat'}, 'opus')
    assert '--mcp-config' not in cmd
    assert 'mcp__memory' not in ' '.join(cmd)
    assert '--resume' in cmd and 'saved' in cmd
    app = api_server.create_app()
    assert not any('/api/memory/' in str(route.resource) for route in app.router.routes())


def test_normal_deploy_has_no_memory_overlay():
    root = Path(__file__).resolve().parents[1]
    assert 'docker-compose.memory.yml' not in (root / 'deploy.sh').read_text()
    assert 'research_memory' not in (root / 'config/docs/conversation_tools.md').read_text()
