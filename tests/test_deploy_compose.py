"""A deploy reuses each container's compose files and waits for the services to answer."""
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = ROOT / 'deploy' / 'compose-files.sh'
WAIT_HEALTHY = ROOT / 'deploy' / 'wait-healthy.sh'
LABEL = 'com.docker.compose.project.config_files'

# Stand-ins for the programs deploy.sh reaches through ssh. State lives in $STUB_DIR.
STUBS = {
    'ssh': '#!/usr/bin/env bash\n# ssh -o ConnectTimeout=15 HOST COMMAND: run COMMAND here.\nshift 3\nexec bash -c "$*"\n',
    'sudo': '#!/usr/bin/env bash\nexec "$@"\n',
    # Runs a script with the stand-ins first on PATH.
    'launch': '#!/usr/bin/env bash\nhere=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)\nPATH="$here:$PATH" exec bash "$@"\n',
    'curl': '#!/usr/bin/env bash\nexit "$(cat "$STUB_DIR/curl_exit" 2>/dev/null || echo 0)"\n',
    'docker': '''#!/usr/bin/env bash
echo "$*" >> "$STUB_DIR/calls.log"
if [[ $1 == inspect ]]; then
    case "$*" in
        *config_files*) kind=files ;;
        *Mounts*) kind=mounts ;;
    esac
    [[ -f $STUB_DIR/$2.$kind ]] || exit 1
    cat "$STUB_DIR/$2.$kind"
fi
exit 0
''',
}


@pytest.fixture(scope='module')
def bash():
    shell = shutil.which('bash') if os.name != 'nt' else 'C:/Program Files/Git/bin/bash.exe'
    if not shell or not Path(shell).exists():
        pytest.skip('No bash available')
    return shell


@pytest.fixture
def stubs(tmp_path):
    folder = tmp_path / 'stubs'
    folder.mkdir()
    for name, text in STUBS.items():
        (folder / name).write_bytes(text.encode())
        (folder / name).chmod(0o755)
    return folder


def run(bash, script: Path, *args: str, stub_dir: Path | None = None, **env: str):
    extra = {'MSYS': 'noglob', **env}
    if stub_dir:
        extra |= {'STUB_DIR': stub_dir.as_posix(), 'DOCKER': (stub_dir / 'docker').as_posix()}
    return subprocess.run([bash, script.as_posix(), *args], capture_output=True, text=True,
                          env=dict(os.environ, **extra))


def compose_files(bash, stubs, container: str, root: Path):
    return run(bash, COMPOSE_FILES, container, root.as_posix(), stub_dir=stubs)


@pytest.fixture
def host(tmp_path):
    """A server checkout with the base file, the SSH overlay and an overlay kept elsewhere."""
    root = tmp_path / 'srv' / 'wendy-v2'
    viewer = tmp_path / 'srv' / 'wendy-v3' / 'deploy' / 'docker-compose.brain-viewer.yml'
    for path in (root / 'deploy' / 'docker-compose.yml', root / 'deploy' / 'remote' / 'compose.yml',
                 root / 'deploy' / 'docker-compose.memory.yml', viewer):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('services: {}\n')
    return root, viewer


def test_existing_container_is_deployed_with_the_files_it_was_created_from(bash, stubs, host):
    root, viewer = host
    base, remote = root / 'deploy' / 'docker-compose.yml', root / 'deploy' / 'remote' / 'compose.yml'
    recorded = [base.as_posix(), viewer.as_posix(), remote.as_posix()]
    (stubs / 'wendy-web.files').write_text(','.join(recorded) + '\n')

    result = compose_files(bash, stubs, 'wendy-web', root)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == recorded
    assert LABEL in (stubs / 'calls.log').read_text()


def test_new_or_unlabelled_container_gets_the_base_file(bash, stubs, host, tmp_path):
    root, _ = host
    base = (root / 'deploy' / 'docker-compose.yml').as_posix()
    assert compose_files(bash, stubs, 'wendy', root).stdout.splitlines() == [base]
    # A container that was not created by Compose has an empty label.
    (stubs / 'wendy-web.files').write_text('\n')
    assert compose_files(bash, stubs, 'wendy-web', root).stdout.splitlines() == [base]
    # On a first deploy the base file itself arrives with the upload.
    fresh = tmp_path / 'fresh' / 'wendy-v2'
    result = compose_files(bash, stubs, 'wendy', fresh)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [(fresh / 'deploy' / 'docker-compose.yml').as_posix()]


def test_new_web_container_joins_a_bot_that_already_uses_the_ssh_overlay(bash, stubs, host):
    root, _ = host
    (stubs / 'wendy.mounts').write_text('/data/wendy\n/run/wendy-links\n/secrets\n')
    result = compose_files(bash, stubs, 'wendy-web', root)
    assert result.stdout.splitlines() == [(root / 'deploy' / 'docker-compose.yml').as_posix(),
                                          (root / 'deploy' / 'remote' / 'compose.yml').as_posix()]


def test_retired_memory_overlay_is_never_deployed(bash, stubs, host):
    root, _ = host
    base, memory = root / 'deploy' / 'docker-compose.yml', root / 'deploy' / 'docker-compose.memory.yml'
    (stubs / 'wendy.files').write_text(f'{base.as_posix()},{memory.as_posix()}\n')
    result = compose_files(bash, stubs, 'wendy', root)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [base.as_posix()]
    assert 'leaving out the retired' in result.stderr


def test_missing_overlay_stops_the_deploy_instead_of_dropping_it(bash, stubs, host):
    root, viewer = host
    base = (root / 'deploy' / 'docker-compose.yml').as_posix()
    (stubs / 'wendy-web.files').write_text(f'{base},{viewer.as_posix()}\n')
    viewer.unlink()
    result = compose_files(bash, stubs, 'wendy-web', root)
    assert result.returncode == 1
    assert result.stdout == ''
    assert f'wendy-web needs {viewer.as_posix()}' in result.stderr


def test_container_from_another_project_is_refused(bash, stubs, host):
    root, viewer = host
    (stubs / 'wendy.files').write_text(viewer.as_posix() + '\n')
    result = compose_files(bash, stubs, 'wendy', root)
    assert result.returncode == 1 and result.stdout == ''
    assert 'not from' in result.stderr


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen += 1
        self.send_response(200 if self.server.seen > self.server.failures else 503)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def health():
    server = HTTPServer(('127.0.0.1', 0), Health)
    server.seen, server.failures = 0, 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_wait_returns_once_a_starting_service_answers(bash, health):
    health.failures = 2
    result = run(bash, WAIT_HEALTHY, f'http://127.0.0.1:{health.server_port}/health', '30', '1')
    assert result.returncode == 0, result.stderr
    assert 'OK after' in result.stdout
    assert health.seen == 3


def test_wait_gives_up_on_a_service_that_never_answers(bash, health):
    health.failures = 10 ** 6
    url = f'http://127.0.0.1:{health.server_port}/health'
    result = run(bash, WAIT_HEALTHY, url, '2', '1')
    assert result.returncode == 1
    assert f'{url}: NOT RESPONDING' in result.stderr
    assert health.seen >= 2
    assert run(bash, WAIT_HEALTHY, url, 'soon').returncode == 2


def deploy(bash, stubs, *args: str, **env: str):
    """Run deploy.sh with ssh, sudo, docker and curl replaced by the stand-ins."""
    return subprocess.run([bash, (stubs / 'launch').as_posix(), (ROOT / 'deploy.sh').as_posix(), *args],
                          capture_output=True, text=True,
                          env=dict(os.environ, MSYS='noglob', DEPLOY_HOST='deploy@host.invalid',
                                   STUB_DIR=stubs.as_posix(), **env))


def calls(stubs) -> list[str]:
    return [line for line in (stubs / 'calls.log').read_text().splitlines() if line.startswith('compose')]


def test_deploy_recreates_each_service_with_its_own_files_and_waits_for_health(bash, stubs):
    result = deploy(bash, stubs, '--restart-only', 'all')

    assert result.returncode == 0, result.stdout + result.stderr
    base = '-f /srv/wendy-v2/deploy/docker-compose.yml'
    assert calls(stubs) == [f'compose {base} up -d --no-build --force-recreate wendy',
                            f'compose {base} up -d --no-build --force-recreate web',
                            f'compose {base} logs --tail=15 wendy',
                            f'compose {base} logs --tail=15 web']
    assert 'http://127.0.0.1:8945/health: OK' in result.stdout
    assert 'http://127.0.0.1:8910/health: OK' in result.stdout


def test_deploy_fails_when_a_service_does_not_come_back(bash, stubs):
    (stubs / 'curl_exit').write_text('22\n')
    result = deploy(bash, stubs, '--restart-only', DEPLOY_HEALTH_TIMEOUT='0')
    assert result.returncode == 1
    assert 'NOT RESPONDING' in result.stderr
    assert 'not every service came back healthy' in result.stdout
    assert any(' up -d ' in call for call in calls(stubs))


def test_deploy_changes_nothing_when_the_compose_files_cannot_be_determined(bash, stubs):
    (stubs / 'wendy.files').write_text('/opt/elsewhere/compose.yml\n')
    result = deploy(bash, stubs, '--restart-only')
    assert result.returncode == 1
    assert 'Nothing was changed' in result.stdout
    assert calls(stubs) == []
