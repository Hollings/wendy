"""SSH grants. Only an alias, never credentials, belongs in task state."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import tempfile
from pathlib import Path

ALIAS = re.compile(r'[a-z][a-z0-9-]{0,47}')
_REGISTRY = '/run/wendy-remotes/registry.json'
SOCKET_ROOT = Path('/run/wendy-links')
CONTROL_DIR = '/run/wendy-link'


def policy():
    """Read on demand so removing a grant stops new launches without a bot restart."""
    path = Path(os.environ.get('WENDY_REMOTE_REGISTRY', _REGISTRY))
    try:
        config = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(config, dict):
            raise ValueError
        return config
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ValueError('Remote workspace registry unavailable') from None


def routes(queue, channel):
    """Names select trusted profiles. User messages cannot specify proxy commands."""
    rows = policy().get('routes', [])
    result = {}
    if not isinstance(rows, list):
        raise ValueError('Invalid route registry')
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not ALIAS.fullmatch(row['name']):
            raise ValueError('Invalid SSH route name')
        if row.get('queue') != queue or row.get('channel_id') != str(channel):
            continue
        # Only the existing managed socket supports peer-backed enrollment.
        # Named jump profiles still require individual destinations.
        peer_route = row.get('scope') == 'peers'
        if (row.get('scope') not in (None, 'peers')
                or (peer_route and (row['name'] != 'tailnet' or row.get('network') != 'host-tailnet'
                                    or 'destinations' in row))
                or row['name'] in result or row.get('network') not in ('direct', 'tailnet', 'host-tailnet')
                or any(not isinstance(row.get(k), list) or not row[k] or not all(isinstance(x, str) for x in row[k])
                       for k in (('owners',) if peer_route else ('owners', 'destinations')))):
            raise ValueError('Invalid SSH route policy')
        result[row['name']] = row
    return result


def operator_grants(queue: str, channel: int) -> list[dict]:
    try:
        rows = policy().get('workspaces', [])
        if not isinstance(rows, list):
            raise ValueError
        bindings = set()
        result = []
        for row in rows:
            if set(row) != {'queue', 'channel_id', 'project', 'remote', 'endpoint', 'network'}:
                raise ValueError
            if not all(isinstance(v, str) and v and v == v.strip() for v in row.values()):
                raise ValueError
            if (not ALIAS.fullmatch(row['remote']) or not ALIAS.fullmatch(row['endpoint'])
                    or row['network'] not in ('direct', 'tailnet', 'host-tailnet')):
                raise ValueError
            binding = (row['queue'], row['channel_id'], row['project'].casefold())
            if binding in bindings:
                raise ValueError
            bindings.add(binding)
            if binding[:2] == (queue, str(channel)):
                result.append(row)
        return result
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('Invalid remote workspace registry. Ask the operator to check the grants.') from None


def grants(queue, channel):
    from .remote_enrollment import registrations
    return operator_grants(queue, channel) + registrations(queue, channel)


def available(queue, channel):
    return [{'remote': g['remote'], 'project': g['project']} for g in grants(queue, channel)]


def endpoint(queue, channel, project):
    """Never use a caller-supplied address, command, path, or SSH option."""
    names = {project['id'], (project.get('name') or '').casefold()}
    matches = [g for g in grants(queue, channel) if g['project'].casefold() in names]
    if len(matches) != 1 or matches[0]['remote'] != project['remote']:
        raise ValueError('Remote workspace not authorized for this project and channel. See wtask remotes.')
    return matches[0]


def bind(queue, channel, project, remote):
    saved = project.get('remote')
    if remote is not None and (not isinstance(remote, str) or not ALIAS.fullmatch(remote)):
        raise ValueError('Choose a configured remote from wtask remotes')
    if saved and remote and remote != saved:
        raise ValueError('A project cannot change remote workspace')
    project['remote'] = saved or remote
    if project['remote']:
        endpoint(queue, channel, project)


def volume_name():
    volume = os.environ.get('WENDY_LINK_VOLUME', 'wendy_remote_links')
    if not ALIAS.fullmatch(volume.replace('_', '-')):
        raise ValueError('Invalid remote link volume name')
    return volume


def socket_mount(directory, *, readonly):
    return (f'type=volume,src={volume_name()},dst={CONTROL_DIR},volume-subpath={directory.name},volume-nocopy'
            + (',readonly' if readonly else ''))


def connector_container(grant):
    # Only the isolated OpenSSH process gets the approved profile. Neither
    # the chat shell nor the project gets its keys or the Tailscale daemon.
    profile = 'type=bind,src=/srv/secrets/wendy-remotes/targets/' + grant['endpoint'] + ',dst=/target,readonly'
    if grant.get('enrolled'):
        profile = f"type=volume,src={volume_name()},dst=/target,volume-subpath={grant['endpoint']},volume-nocopy,readonly"
    route = []
    if grant.get('via'):
        route = ['--mount', f"type=bind,src=/srv/secrets/wendy-remotes/routes/{grant['via']},dst=/route,readonly"]
    network = {'direct': 'bridge', 'tailnet': 'container:wendy-tailnet', 'host-tailnet': 'host'}[grant['network']]
    return [
        'docker', 'run', '--rm', '--init', '-i', '--pull=never', '--user', '1000:1000',
        '--network', network, '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
        '--pids-limit=24', '--memory=128m',
        '--mount', profile, *route,
    ]


def connector_command(grant, directory, image):
    return [*connector_container(grant), '--mount', socket_mount(directory, readonly=False),
            '--entrypoint', '/bin/sh', image, '/app/deploy/remote/connect.sh', grant['network']]


def private_root():
    # This exact path is a dedicated Docker volume. Shared Claude workers
    # cannot traverse the parent. Only a single child goes into a project.
    try:
        s = SOCKET_ROOT.lstat()
    except OSError:
        raise ValueError('Remote connection directory is not mounted') from None
    mounted = any(line.split()[4] == str(SOCKET_ROOT) for line in Path('/proc/self/mountinfo').read_text().splitlines())
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or not mounted:
        raise ValueError('Remote connection directory needs a private root-owned mount')
    if s.st_mode & 0o077:
        SOCKET_ROOT.chmod(0o700)
    return SOCKET_ROOT


def allocate():
    private_root()
    directory = Path(tempfile.mkdtemp(dir=SOCKET_ROOT))
    try:
        os.chown(directory, 1000, 1000)
    except BaseException:
        directory.rmdir()
        raise
    return directory


async def verify_login(profile, route):
    """Authenticate a staged profile with the actual connector. EOF closes it without a shell."""
    control = allocate()
    process = None
    try:
        grant = dict(route, enrolled=True, endpoint=profile.relative_to(private_root()).as_posix())
        image = os.environ.get('WENDY_PROJECT_IMAGE', 'deploy-wendy:latest')
        process = await asyncio.create_subprocess_exec(
            *connector_command(grant, control, image), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        process.stdin.close()
        if await asyncio.wait_for(process.wait(), timeout=22):
            raise ValueError('SSH verification failed. Check the SSH service, route, account and key permissions.')
    except TimeoutError:
        raise ValueError('SSH verification timed out. Check that the server is reachable.') from None
    finally:
        await disconnect(process, control)


async def disconnect(connector, directory):
    """EOF releases the SSH master, including when the controller exits unexpectedly."""
    if connector:
        connector.stdin.close()
        try:
            await asyncio.wait_for(connector.wait(), 5)
        except TimeoutError:
            if connector.returncode is None:
                try:
                    connector.kill()
                except ProcessLookupError:
                    pass
            await connector.wait()
    if directory:
        # Only the connector can write here. Never recurse over project files.
        try:
            for entry in directory.iterdir():
                if entry.name == 'status' or stat.S_ISSOCK(entry.lstat().st_mode):
                    entry.unlink(missing_ok=True)
            directory.rmdir()
        except OSError:
            logging.getLogger(__name__).warning('Could not clean up temporary SSH control directory')
