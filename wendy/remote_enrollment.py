"""Owner-approved SSH registrations with pinned servers and scoped login reuse."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
import time
from pathlib import Path

from . import project_sessions, remote_workspaces, tailnet

_LOGIN = re.compile(r'(?<![\w@:/.-])([A-Za-z_][A-Za-z0-9_.-]{0,63})@([a-zA-Z0-9][a-zA-Z0-9.-]{0,251})(?::([0-9]{1,5}))?(?=$|[\s,;])')
_PUBLIC = re.compile(r'(?<!\S)ssh-ed25519[ \t]+([A-Za-z0-9+/]{68})(?=$|[\s;])')
_PREFIX = b'\0\0\0\x0bssh-ed25519\0\0\0\x20'


def enabled():
    return os.environ.get('WENDY_REMOTE_ENROLLMENT') == '1'


def route_for(record):
    via = record.get('via')
    if via is None:
        return {'network': 'direct'}
    row = remote_workspaces.routes(record['queue'], record['channel_id']).get(via)
    destination = f"{record['user']}@{record['hostname']}:{record['port']}"
    if not row or record['owner'] not in row['owners']:
        return None
    if row.get('scope') == 'peers':
        if 'peer' not in record:
            return None
        # Use the built-in proxy. No per-machine /route mount or command.
        return {'network': row['network'], 'peer': record['peer']}
    if 'peer' in record or destination not in row['destinations']:
        return None
    return {'network': row['network'], 'via': via}


def registrations(queue, channel):
    if not enabled():
        return []
    result = []
    for directory in remote_workspaces.private_root().glob('profile-s-*'):
        if not re.fullmatch(r'profile-s-[0-9a-f]{10}', directory.name):
            continue
        try:
            record = json.loads((directory / 'registration.json').read_text())
        except (OSError, ValueError):
            raise ValueError('Unreadable SSH project registration') from None
        if record['queue'] == queue and record['channel_id'] == str(channel):
            route = route_for(record)
            endpoint = directory.name
            if source := record.get('source'):
                # Reuse references the original profile. Revoking that profile
                # must also disable every dependent project.
                original = _original(queue, channel, source)
                if not original or record != dict(original, alias=record['alias'], source=source):
                    continue
                endpoint = 'profile-' + source
            if route:
                result.append(dict(remote=record['alias'], project=directory.name[8:],
                                   endpoint=endpoint, enrolled=True, **route))
    return result


def _original(queue, channel, sid):
    if not project_sessions.ID.fullmatch(sid):
        return None
    path = remote_workspaces.private_root() / ('profile-' + sid) / 'registration.json'
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if record.get('source') or record['queue'] != queue or record['channel_id'] != str(channel):
        return None
    return record


def details(content):
    text = content.replace(chr(96), ' ')
    if 'PRIVATE KEY' in text.upper():
        raise ValueError('Never send passwords or private keys. Use only the public server key.')
    public = _PUBLIC.search(text)
    if not public or len(re.findall(r'(?<!\S)ssh-ed25519\b', text)) != 1:
        raise ValueError('Need exactly one complete public SSH server key (ssh-ed25519 …).')
    # A public key comment often looks just like a login. Never infer an account from it.
    logins = _LOGIN.findall(text[:public.start()] + '\n' + text[public.end():].partition('\n')[2])
    if not logins:
        raise ValueError('Put user@host[:port] before the server key or on its own line. Key comments are ignored.')
    if len(logins) != 1:
        raise ValueError('Multiple SSH logins found. Give just one user@host[:port].')
    user, host, port = logins[0]
    if (not base64.b64decode(public[1], validate=True).startswith(_PREFIX)
            or not 1 <= int(port or 22) <= 65535):
        raise ValueError('Invalid SSH server key or port')
    return user, host.lower(), int(port or 22), public[1]


async def public_address(host, port):
    # Pin a numeric address so DNS changes cannot redirect a connection to a private network.
    try:
        answers = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_STREAM), 5)
    except (OSError, TimeoutError, UnicodeError):
        raise ValueError('Cannot resolve this public SSH host') from None
    addresses = [ipaddress.IPv4Address(row[4][0]) for row in answers]
    if not addresses or any(not a.is_global or a.is_multicast or a.is_reserved for a in addresses):
        raise ValueError('Private machines require an operator-approved profile')
    return str(addresses[0])


async def prepare_profile(profile, sid, record):
    if 'peer' in record:
        address = record['peer']['address']
    elif record.get('via'):
        address = record['hostname']
    else:
        address = await public_address(record['hostname'], record['port'])
    profile.mkdir(mode=0o700)
    process = await asyncio.create_subprocess_exec(
        'ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'wendy-' + sid, '-f', str(profile / 'identity'),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    if await process.wait():
        raise ValueError('Could not generate the project SSH identity')
    (profile / 'config').write_text(
        f"Host wendy-remote\n  HostName {address}\n  HostKeyAlias {sid}\n  User {record['user']}\n  Port {record['port']}\n")
    (profile / 'known_hosts').write_text(f"{sid} ssh-ed25519 {record['host_key']}\n")
    (profile / 'registration.json').write_text(json.dumps(record))
    for path in profile.iterdir():
        path.chmod(0o600)
        os.chown(path, 1000, 1000)
    os.chown(profile, 1000, 1000)


async def create_profile(dest, record):
    # The controller owns the parent. Only the connector mounts this directory.
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        profile = Path(tmp) / 'prepared'
        await prepare_profile(profile, dest.name[8:], record)
        profile.rename(dest)


def _share_profile(dest, record):
    # The connector mounts only the original profile. Never duplicate private keys.
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        profile = Path(tmp) / 'prepared'
        profile.mkdir(mode=0o700)
        (profile / 'registration.json').write_text(json.dumps(record))
        profile.rename(dest)


def target_project(conn, queue, channel, body, *, new_id=None):
    if not enabled():
        raise ValueError('SSH registration is disabled here')
    alias, session = body.get('alias'), body.get('session')
    if not isinstance(alias, str) or not remote_workspaces.ALIAS.fullmatch(alias) or not isinstance(session, str):
        raise ValueError('Choose a project and a short lowercase SSH alias')
    project = project_sessions.find(conn, queue, channel, session)
    if project is None:
        if not new_id:
            raise ValueError('Unknown session here. Search with wtask sessions KEYWORD.')
        from .paths import channel_dir
        project = project_sessions.prepare(conn, queue, channel, channel_dir(queue).resolve(),
                                           dict(command='new', name=session), new_id)
        project['pending'] = True
    sid = project['id']
    if not re.fullmatch(r's-[0-9a-f]{10}', sid):
        raise ValueError('Invalid project identifier')
    if any(g['project'].casefold() in {sid, (project['name'] or '').casefold()}
           for g in remote_workspaces.operator_grants(queue, channel)):
        raise ValueError('This session already has a managed SSH profile')
    return project


def human_message(conn, channel, message):
    if type(message) is not int or not 0 < message < 2**63:
        raise ValueError('A recent user message ID is required')
    row = conn.execute("""SELECT content, author_id FROM message_history
        WHERE channel_id=? AND message_id=? AND timestamp BETWEEN ? AND ?
          AND is_bot=0 AND is_webhook=0 AND author_id>0""",
                       (channel, message, time.time()-1800, time.time()+30)).fetchone()
    if not row:
        raise ValueError('Use a human message from this channel in the last 30 minutes')
    return row


async def _request(conn, queue, channel, body):
    project = target_project(conn, queue, channel, body)
    alias, sid = body['alias'], project['id']
    if body.get('reuse') is not None:
        if body.get('message') is not None or body.get('via') is not None or not isinstance(body['reuse'], str):
            raise ValueError('Reuse an existing project login without --message or --via')
        source = project_sessions.lookup(conn, queue, channel, body['reuse'])['id']
        original = _original(queue, channel, source)
        if source == sid or not original or not route_for(original):
            raise ValueError('Choose another original, owner-registered project in this channel')
        await tailnet.verify(original)
        return project, dict(original, alias=alias, source=source)
    row = human_message(conn, channel, body.get('message'))
    user, host, port, key = details(row['content'] or '')
    record = await registration(queue, channel, row['author_id'], alias, body.get('via'), user, host, port, key)
    return project, record


async def registration(queue, channel, owner, alias, via, user, host, port, key):
    if via is not None and (not isinstance(via, str) or not remote_workspaces.ALIAS.fullmatch(via)):
        raise ValueError('Use a route name from wtask routes')
    routes = remote_workspaces.routes(queue, channel)
    if via is None and tailnet.looks_private(host) and routes.get('tailnet', {}).get('scope') == 'peers':
        via = 'tailnet'
    route = routes.get(via, {})
    record = dict(queue=queue, channel_id=str(channel), owner=str(owner), alias=alias, via=via,
                  hostname=host, user=user, port=port, host_key=key)
    if route.get('scope') == 'peers':
        if record['owner'] not in route['owners']:
            raise ValueError('The message author is not approved for Tailscale registration here')
        record['peer'] = await tailnet.resolve_peer(host)
    if not route_for(record):
        raise ValueError('No matching SSH route for this owner, channel and destination')
    return record


def _destination(project, record):
    dest = remote_workspaces.private_root() / ('profile-' + project['id'])
    if dest.exists():
        if json.loads((dest / 'registration.json').read_text()) != record:
            raise ValueError('Existing registrations cannot be replaced from chat')
    elif project.get('remote'):
        raise ValueError('This project already has an SSH binding')
    return dest


class ApprovalRequests:
    """Only a live chat adapter can redeem a request. A tool call can only propose one."""

    def __init__(self):
        self.pending = {}

    async def propose(self, conn, queue, channel, body):
        project, record = await _request(conn, queue, channel, body)
        _destination(project, record)
        name = project['name'] or project['id']
        label = project['id'] if ' ' in name else name
        login = f"{record['user']}@{record['hostname']}"
        if record['port'] != 22:
            login += f":{record['port']}"
        source = f" from {record['source']}" if 'source' in record else ''
        command = (f"!ssh {label} {login} as {record['alias']} via {record['via'] or 'public'}"
                   f"{source} {secrets.token_hex(4)}")
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        if len(self.pending) >= 64:
            raise ValueError('Too many pending SSH approvals. Try again later.')
        inputs = {k: body.get(k) for k in ('session', 'alias', 'message', 'reuse', 'via')}
        self.pending[command] = (now + 600, project['id'], record, inputs)
        return dict(approval=command, instruction=(
            f"Ask the account owner to send this exact command here within 10 minutes for project {name}. "
            "Explain that Wendy can administer this account directly and project workers can also use it. "
            "Anyone in this channel can steer Wendy. "
            "Wait for the SSH registration notice."))

    async def approve(self, conn, queue, channel, author, command):
        request = self.pending.get(command)
        if not request or request[0] <= time.monotonic():
            raise ValueError('Unknown or expired SSH request. Ask Wendy for a fresh command.')
        _, sid, expected, body = request
        if (queue, str(channel), str(author)) != (expected['queue'], expected['channel_id'], expected['owner']):
            raise ValueError('Only the original owner can approve this request in its original channel.')
        # Recheck edits, channel policy, peer identity and project binding under the task lock.
        project, record = await _request(conn, queue, channel, body)
        if project['id'] != sid or record != expected:
            raise ValueError('SSH details changed. Ask Wendy for a fresh command.')
        dest = _destination(project, record)
        if not dest.exists():
            if 'source' in record:
                _share_profile(dest, record)
            else:
                await create_profile(dest, record)
        public_key = None if 'source' in record else (dest / 'identity.pub').read_text().strip()
        del self.pending[command]
        return dict(session=sid, alias=record['alias'], public_key=public_key)
