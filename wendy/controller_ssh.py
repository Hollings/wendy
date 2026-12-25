"""One-shot controller SSH using the same approved endpoints as project workers."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path

from aiohttp import web

from . import project_sessions, tailnet
from . import remote_workspaces as links

_LOG = logging.getLogger(__name__)
MAX_FILE = 512 * 1024 * 1024
MAX_OUTPUT = 128 * 1024
CHUNK = 64 * 1024


def targets(runner, scope):
    queue, channel = scope.get('queue'), scope['channel_id']
    if not runner.available or not queue or runner.channels.get(queue) != channel:
        raise ValueError('Use SSH in the original enabled channel when the controller is ready.')
    rows = []
    for grant in links.grants(queue, channel):
        project = project_sessions.find(runner.store.conn, queue, channel, grant['project'])
        if not project:
            continue
        if project['remote'] and project['remote'] != grant['remote']:
            continue
        rows.append((dict(alias=grant['remote'], project=project['id'], name=project['name']), grant))
    return rows


def resolve(runner, scope, target):
    rows = targets(runner, scope)
    matches = [(row, grant) for row, grant in rows if target in (row['alias'], row['project'], row['name'])]
    if len(matches) != 1:
        raise ValueError('Unknown or ambiguous SSH target here. Use wssh list and choose the exact project ID.')
    row, grant = matches[0]
    if sum(r['project'] == row['project'] for r, _ in rows) != 1:
        raise ValueError('Conflicting SSH grants for this project. Check the registration.')
    return grant


def command(grant, action, arg, directory):
    """SSH interprets the command only on the remote. No local shell, user SSH flags or paths."""
    config = 'client' if grant['network'] == 'direct' else 'tailnet'
    flags = ['-F', f'/app/deploy/remote/{config}.conf']
    image = os.environ.get('WENDY_PROJECT_IMAGE', 'deploy-wendy:latest')
    container = links.connector_container(grant)
    if action == 'run':
        client = ['/usr/bin/ssh', *flags, '-nT', '--', 'wendy-remote', arg]
    else:
        container += ['--mount', links.socket_mount(directory, readonly=action == 'put'),
                      '--ulimit', f'fsize={MAX_FILE}:{MAX_FILE}']
        local = links.CONTROL_DIR + '/payload'
        remote = 'wendy-remote:' + arg
        paths = [local, remote] if action == 'put' else [remote, local]
        client = ['/usr/bin/scp', *flags, '-B', '-s', '-q', '--', *paths]
    return [*container, '--entrypoint', '/usr/bin/timeout', image, '-k', '3', '90', *client]


async def execute(argv):
    proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    output = bytearray()
    truncated = False
    try:
        async with asyncio.timeout(100):
            while part := await proc.stdout.read(CHUNK):
                room = MAX_OUTPUT - len(output)
                output.extend(part[:room])
                truncated |= len(part) > room
            code = await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()
    text = output.decode('utf-8', 'replace')
    if truncated:
        text += '\n[output truncated]'
    if code in (124, 137, 255):
        text += '\nConnection interrupted or timed out. Check remote state before retrying.'
    return code, text


async def handle(request, runner, scope, authorized):
    # The first line contains the operation, target and remote argument. The
    # remaining bytes are an optional upload. Local paths never reach the API.
    try:
        async with asyncio.timeout(120):
            header = await request.content.readline()
            if len(header) > 32768:
                raise ValueError('Command too long.')
            values = json.loads(header)
            if not isinstance(values, list) or len(values) != 3 or not all(isinstance(v, str) for v in values):
                raise ValueError('Invalid SSH request.')
            action, target, arg = values
            if not authorized():
                raise web.HTTPForbidden()
            if action == 'list':
                return web.json_response({'targets': [row for row, _ in targets(runner, scope)]})
            if action not in ('run', 'put', 'get') or not arg.strip() or '\x00' in arg:
                raise ValueError('Expected run, put or get with one command or remote path.')
            if action != 'run' and any(c in arg for c in '\r\n*?[]'):
                raise ValueError('Use one literal remote file path without wildcards.')
            grant = resolve(runner, scope, target)
            with tempfile.TemporaryDirectory(dir=links.private_root(), prefix='transfer-') as temp:
                directory = Path(temp)
                payload = directory / 'payload'
                if action == 'put':
                    size = 0
                    with payload.open('xb') as f:
                        async for chunk in request.content.iter_chunked(CHUNK):
                            size += len(chunk)
                            if size > MAX_FILE:
                                raise ValueError('File exceeds the 512 MiB transfer limit.')
                            f.write(chunk)
                    payload.chmod(0o600)
                    os.chown(payload, 1000, 1000)
                if action != 'run':
                    os.chown(directory, 1000, 1000)
                await tailnet.verify(grant)
                if not authorized() or grant != resolve(runner, scope, target):
                    raise web.HTTPForbidden()
                code, output = await execute(command(grant, action, arg, directory))
                _LOG.info('Controller SSH %s channel=%s project=%s exit=%d',
                          action, scope['channel_id'], grant['project'], code)
                if code or action != 'get':
                    return web.json_response({'exit': code, 'output': output})
                if payload.is_symlink() or not payload.is_file() or payload.stat().st_size > MAX_FILE:
                    raise ValueError('Expected a single file up to 512 MiB.')
                response = web.StreamResponse(headers={'Content-Type': 'application/octet-stream'})
                response.content_length = payload.stat().st_size
                await response.prepare(request)
                with payload.open('rb') as f:
                    while chunk := f.read(CHUNK):
                        await response.write(chunk)
                await response.write_eof()
                return response
    except ValueError as exc:
        return web.json_response({'error': str(exc)}, status=400)
    except TimeoutError:
        return web.json_response({'error': 'SSH timed out. Check the remote state before retrying.'}, status=504)
    except OSError:
        return web.json_response({'error': 'SSH connector unavailable. Check the remote state before retrying.'}, status=503)
