"""The production deploy must never remove what exists only on the server."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / 'deploy' / 'install-tree.sh'
LINE_ENDINGS = ROOT / 'deploy' / 'check-line-endings.sh'
SERVER_ONLY = ['runtime-releases', 'deploy/docker-compose.override.yml', 'deploy/remote/.env',
               'services/web/board_channels.json']


@pytest.fixture(scope='module')
def bash():
    shell = shutil.which('bash') if os.name != 'nt' else 'C:/Program Files/Git/bin/bash.exe'
    if not shell or not Path(shell).exists():
        pytest.skip('No bash available')
    return shell


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


def snapshot(root: Path) -> dict[str, bytes | None]:
    """Every path under root: file contents, or None for a directory."""
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
            for p in sorted(root.rglob('*'))}


def run(bash, script: Path, *args: str):
    # Git Bash expands wildcards in arguments it receives from Windows; a Linux shell does not.
    return subprocess.run([bash, script.as_posix(), *args], capture_output=True, text=True,
                          env=dict(os.environ, MSYS='noglob'))


def install(bash, staging: Path, target: Path, *server_only: str):
    return run(bash, INSTALL, staging.as_posix(), target.as_posix(), *server_only)


@pytest.fixture
def server(tmp_path):
    """A live checkout as it looks on the production host."""
    target = tmp_path / 'wendy-v2'
    write(target, {
        'wendy/tasks.py': 'old tasks',
        'wendy/removed_module.py': 'stale',
        'config/system_prompt.txt': 'old prompt',
        'config/retired/hook.sh': 'stale',
        'services/web/static/assets/index-old.js': 'stale build',
        'services/web/main.py': 'old web',
        'runtime-releases/parallel-20261224/before/wendy/tasks.py': 'restore record',
        'runtime-releases/parallel-20261224/manifest.json': '{}',
        'deploy/docker-compose.yml': 'old compose',
        'deploy/docker-compose.override.yml': 'host overlay',
        'deploy/remote/.env': 'HOST_SETTING=1',
        'services/web/board_channels.json': '["server"]',
    })
    (target / 'runtime-releases' / 'empty-record').mkdir()
    return target


@pytest.fixture
def release(tmp_path):
    staging = tmp_path / 'wendy-v2.staging'
    write(staging, {
        'wendy/tasks.py': 'new tasks',
        'wendy/schema.py': 'new module',
        'config/system_prompt.txt': 'new prompt',
        'services/web/main.py': 'new web',
        'services/web/static/assets/index-new.js': 'new build',
        'deploy/docker-compose.yml': 'new compose',
        'deploy/remote/compose.yml': 'overlay',
        'deploy/install-tree.sh': 'installer',
    })
    (staging / 'placeholder').mkdir()
    return staging


def test_install_replaces_the_tree_but_keeps_server_only_paths(bash, server, release):
    kept = {name: data for name, data in snapshot(server).items()
            if any(name == p or name.startswith(p + '/') for p in SERVER_ONLY)}
    assert len(kept) > 8
    config_inode = (server / 'config').stat().st_ino
    write(release, {'services/web/board_channels.json': '["from the checkout"]'})

    result = install(bash, release, server, *SERVER_ONLY)

    assert result.returncode == 0, result.stderr
    after = snapshot(server)
    assert {name: after.get(name, 'missing') for name in kept} == kept
    assert "Keeping the server's services/web/board_channels.json" in result.stdout
    # Everything the release carries is installed, including an empty directory.
    for name, data in snapshot(release).items():
        assert after[name] == data
    assert after['wendy/tasks.py'] == b'new tasks' and after['placeholder'] is None
    # What the release dropped is gone, along with the directories that emptied.
    for stale in ('wendy/removed_module.py', 'config/retired/hook.sh', 'config/retired',
                  'services/web/static/assets/index-old.js'):
        assert stale not in after
    assert 'Pruned wendy/removed_module.py' in result.stdout
    assert set(after) == set(kept) | set(snapshot(release))
    # The directory mounted into the running container is the same directory.
    assert (server / 'config').stat().st_ino == config_inode


def test_install_without_server_only_paths_mirrors_the_release(bash, server, release):
    result = install(bash, release, server)
    assert result.returncode == 0, result.stderr
    assert snapshot(server) == snapshot(release)


def test_first_install_creates_the_checkout(bash, tmp_path, release):
    target = tmp_path / 'fresh' / 'wendy-v2'
    result = install(bash, release, target, *SERVER_ONLY)
    assert result.returncode == 0, result.stderr
    assert snapshot(target) == snapshot(release)


def test_install_handles_a_path_that_changes_kind(bash, server, release):
    write(server, {'docs/guide.md': 'a directory on the server', 'scripts': 'a file on the server'})
    write(release, {'docs': 'now a file', 'scripts/fleet.py': 'now a directory'})
    result = install(bash, release, server, *SERVER_ONLY)
    assert result.returncode == 0, result.stderr
    assert (server / 'docs').read_bytes() == b'now a file'
    assert (server / 'scripts' / 'fleet.py').read_bytes() == b'now a directory'


def test_install_refuses_a_release_that_would_swallow_a_server_only_path(bash, server, release):
    shutil.rmtree(release / 'deploy')
    write(release, {'deploy': 'a file where the server keeps its overlay'})
    before = snapshot(server)
    result = install(bash, release, server, *SERVER_ONLY)
    assert result.returncode == 2
    assert 'holds server-only deploy/docker-compose.override.yml' in result.stderr
    assert snapshot(server) == before


@pytest.mark.parametrize('path', ['../wendy-v2', '/etc', 'deploy/../config', 'services/*', '..', ''])
def test_install_rejects_unsafe_server_only_paths_before_changing_anything(bash, server, release, path):
    before = snapshot(server)
    result = install(bash, release, server, 'runtime-releases', path)
    assert result.returncode == 2
    assert 'bad server-only path' in result.stderr
    assert snapshot(server) == before


def test_deploy_script_protects_the_server_only_paths_and_never_wipes_the_tree():
    text = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
    declared = text.split('SERVER_ONLY=(', 1)[1].split('\n)', 1)[0]
    assert [line.split('#')[0].strip() for line in declared.splitlines() if line.strip()] == SERVER_ONLY
    assert '''KEEP_ON_SERVER="$(printf '%q ' "${SERVER_ONLY[@]}")"''' in text
    assert 'deploy/install-tree.sh \\$STAGING $REMOTE_DIR $KEEP_ON_SERVER' in text
    assert 'deploy/check-line-endings.sh' in text
    assert '-exec rm -rf' not in text and 'rm -rf $REMOTE_DIR' not in text


def test_line_ending_check_names_scripts_linux_cannot_run(bash, tmp_path):
    write(tmp_path, {
        'bin/wake': '#!/usr/bin/env python3\r\nprint(1)\r\n',
        'scripts/list.sh': '#!/bin/bash\nset -e\ncurl "$url"\r\n',
        'bin/msg': '#!/usr/bin/env python3\nprint(1)\n',
        'docs/notes.md': 'Windows text is fine here\r\n',
        'node_modules/tool/cli.js': '#!/usr/bin/env node\r\n',
        'image.png': '\x89PNG\r\n\x1a\n',
    })
    result = run(bash, LINE_ENDINGS, tmp_path.as_posix())
    assert result.returncode == 1
    listed = [line.strip() for line in result.stderr.splitlines() if line.startswith('    ')]
    assert sorted(listed) == ['bin/wake', 'scripts/list.sh']
    for name in listed:
        path = tmp_path / name
        path.write_bytes(path.read_bytes().replace(b'\r\n', b'\n'))
    result = run(bash, LINE_ENDINGS, tmp_path.as_posix())
    assert result.returncode == 0 and not result.stderr


def test_checkout_has_no_scripts_with_windows_line_endings(bash):
    result = run(bash, LINE_ENDINGS, ROOT.as_posix())
    assert result.returncode == 0, result.stderr
