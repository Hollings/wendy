"""Short-lived, owner-delivered SSH setup. This listener has no general tools API."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web

from . import project_sessions, tailnet
from . import remote_enrollment as enrollment
from . import remote_workspaces as links

_LOG = logging.getLogger(__name__)
BASE = 'https://wendy.monster/api/ssh'
SCRIPTS = {'windows': 'setup.ps1', 'unix': 'setup.sh'}
TIMEOUT = 600
EXPIRED = 'This setup has expired or was used. Ask Wendy for a new command.'


def script(name):
    return (Path(__file__).resolve().parents[1] / 'deploy' / 'remote' / name).read_bytes()


def setup_command(platform, token):
    """Only fixed strings, a digest and random hex go into the command, never model output."""
    name = SCRIPTS[platform]
    digest = hashlib.sha256(script(name)).hexdigest()
    if platform == 'windows':
        return ("& { $ErrorActionPreference='Stop'; "
                f"$b=(New-Object Net.WebClient).DownloadData('{BASE}/{name}'); "
                "if ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b))"
                f".Replace('-','') -ne '{digest}') {{ throw 'Wendy installer changed. Request a new command.' }}; "
                f"& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($b))) '{token}' }}")
    return ("(set -eu; f=$(mktemp); trap 'rm -f \"$f\"' EXIT; "
            f"curl -q -fsS --max-time 20 '{BASE}/{name}' -o \"$f\"; "
            "h=$(if command -v sha256sum >/dev/null; then sha256sum \"$f\"; else shasum -a 256 \"$f\"; fi); "
            f"[ \"${{h%% *}}\" = '{digest}' ] || {{ echo 'Wendy installer changed. Request a new command.'; exit 1; }}; "
            f"printf '%s\\n' '{token}' | /bin/sh \"$f\")")


@dataclass(frozen=True)
class Invite:
    queue: str
    channel: int
    owner: int
    message: int
    project: str
    alias: str
    host: str | None
    port: int
    via: str | None
    expires: float
    new_name: str | None = None

    def destination(self, runner):
        if time.monotonic() >= self.expires:
            raise ValueError(EXPIRED)
        if not runner.available or runner.channels.get(self.queue) != self.channel:
            raise ValueError('SSH controller unavailable.')
        conn = runner.store.conn
        if enrollment.human_message(conn, self.channel, self.message)['author_id'] != self.owner:
            raise ValueError('Original owner request no longer available.')
        project = enrollment.target_project(conn, self.queue, self.channel,
                                            dict(session=self.new_name or self.project, alias=self.alias),
                                            new_id=self.project[2:] if self.new_name else None)
        if project['id'] != self.project or (self.new_name and not project.get('pending')):
            raise ValueError('Project changed during setup. Request a new setup.')
        dest = links.private_root() / ('profile-' + self.project)
        if dest.exists() or project.get('remote'):
            raise ValueError('Project already has an SSH login. Use an unregistered project.')
        return dest, project


class Pairing:
    def __init__(self, runner, deliver, notify):
        self.runner = runner
        self.deliver = deliver
        self.notify = notify
        self.invites = {}
        self.staged = {}
        self.completed = set()
        self.cooldowns = {}
        self.server = None

    async def start(self, path):
        self.server = web.AppRunner(self.application(), access_log=None, handler_cancellation=False,
                                    shutdown_timeout=20)
        await self.server.setup()
        await web.UnixSite(self.server, path).start()
        os.chmod(path, 0o600)

    async def close(self):
        if self.server:
            await self.server.cleanup()
        for receipt in list(self.staged):
            self.discard(receipt)
        self.invites.clear()

    def application(self):
        app = web.Application(client_max_size=2048)
        for name in SCRIPTS.values():
            app.router.add_get('/' + name, self.get_script)
        app.router.add_post('/prepare', self.handle)
        app.router.add_post('/finish', self.handle)
        return app

    async def get_script(self, request):
        name = request.path[1:]
        if name not in SCRIPTS.values():
            raise web.HTTPNotFound()
        return web.Response(body=script(name), content_type='text/plain')

    async def handle(self, request):
        try:
            raw = (await request.read()).decode('ascii').rstrip('\r\n')
            fields = raw.splitlines()
            if not fields or not re.fullmatch('[a-f0-9]{64}', fields[0]):
                raise ValueError(EXPIRED)
            if request.path == '/prepare' and len(fields) == 5:
                text = await self.prepare(*fields)
            elif request.path == '/finish' and len(fields) == 1:
                text = await self.finish(fields[0])
            else:
                raise ValueError('Invalid setup request.')
        except UnicodeError:
            text = 'ERROR Unsupported account or machine name. Use manual SSH registration.'
        except ValueError as exc:
            text = 'ERROR ' + str(exc)
        except web.HTTPException:
            raise
        except Exception:
            _LOG.exception('SSH pairing service error')
            text = 'ERROR Setup failed. Ask Wendy to check the project before retrying.'
        return web.Response(text=text, headers={'Cache-Control':'no-store'})

    async def request(self, queue, channel, body):
        conn = self.runner.store.conn
        fresh = secrets.token_hex(5) if body.get('setup') is not None and body.get('reuse') is None else None
        project = enrollment.target_project(conn, queue, channel, body, new_id=fresh)
        sid = project['id']
        host, port = body.get('host'), body.get('port')
        via, platform = body.get('via'), body.get('platform')
        if body.get('reuse') is not None:
            if any(v is not None for v in (host, port, platform, body.get('setup'))):
                raise ValueError('Use --reuse by itself.')
            proposal = await self.runner._ssh_requests.propose(conn, queue, channel, body)
            command = proposal['approval']
            record = self.runner._ssh_requests.pending[command][2]
            owner = int(record['owner'])
            info = dict(record=record, command=command)
        else:
            if body.get('message') is not None or platform not in ('windows', 'unix'):
                raise ValueError('Use --setup REQUEST_MESSAGE_ID --platform windows|unix.')
            if host is not None and (not isinstance(host, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9.-]{0,251}', host)):
                raise ValueError('Use a DNS name or IPv4 as --host, without a username or port.')
            if port is not None and (type(port) is not int or not 1 <= port <= 65535):
                raise ValueError('Choose a valid SSH port.')
            if via is not None and (not isinstance(via, str) or not links.ALIAS.fullmatch(via)):
                raise ValueError('Use a configured route.')
            owner = enrollment.human_message(conn, channel, body['setup'])['author_id']
            host = host.lower() if host else None
            if via is None and host and tailnet.looks_private(host):
                via = 'tailnet'
            if via or not host:
                routes = links.routes(queue, channel)
                route = routes.get(via or 'tailnet')
                if not route or str(owner) not in route['owners']:
                    raise ValueError('No approved route for this owner. Public SSH needs an explicit public --host.')
                if not host and route.get('scope') != 'peers':
                    raise ValueError('Specify --host for the configured route.')
            invite = Invite(queue, channel, owner, body['setup'], sid, body['alias'], host, port or 22, via,
                            time.monotonic() + TIMEOUT, project['name'] if project.get('pending') else None)
            invite.destination(self.runner)
            command = None
            info = dict(invite=invite, platform=platform)
        now = time.monotonic()
        self.cooldowns = {k:v for k,v in self.cooldowns.items() if v > now}
        token = None
        try:
            if owner in self.cooldowns or len(self.invites) + len(self.staged) >= 64:
                raise ValueError('An SSH request was just sent. Wait before requesting another.')
            if command is None:
                token = secrets.token_hex(32)
                info['setup'] = setup_command(platform, token)
                self.invites[token] = invite
                asyncio.get_running_loop().call_later(TIMEOUT, self.invites.pop, token, None)
            self.cooldowns[owner] = now + 30
            try:
                await asyncio.wait_for(self.deliver(channel, owner, project, **info), timeout=12)
            except TimeoutError:
                raise ValueError('Discord delivery timed out. Request a new SSH setup.') from None
        except BaseException:
            if command:
                self.runner._ssh_requests.pending.pop(command, None)
            elif token:
                self.invites.pop(token, None)
            raise
        action = 'approval buttons' if command else 'one setup command to run on the destination'
        return dict(instruction=f'Sent the owner {action} by DM. Wait for the SSH notice. Never request the DM or key in chat.')

    def discard(self, receipt):
        if item := self.staged.pop(receipt, None):
            item[2].cleanup()

    async def prepare(self, token, user, machine, kind, key):
        invite = self.invites.pop(token, None)
        if not invite:
            raise ValueError(EXPIRED)
        dest, _ = invite.destination(self.runner)
        host = invite.host or machine
        if (kind != 'ssh-ed25519' or not re.fullmatch('[A-Za-z_][A-Za-z0-9_.-]{0,63}', user)
                or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9.-]{0,251}', host)
                or not re.fullmatch('[A-Za-z0-9+/]{68}', key)):
            raise ValueError('Unsupported SSH username, machine name or Ed25519 server key.')
        user, host, port, key = enrollment.details(f'{user}@{host}:{invite.port} ssh-ed25519 {key}')
        via = invite.via
        if not invite.host and not via:
            # A second tailnet may be attached to the host, independent of the
            # managed node. Only an exact operator-authorized login can select it.
            routes = links.routes(invite.queue, invite.channel)
            allowed = [name for name, route in routes.items()
                       if route.get('automatic') is True and route['network'] == 'direct'
                       and str(invite.owner) in route['owners']
                       and f'{user}@{host}:{port}' in route.get('destinations', [])]
            if len(allowed) > 1:
                raise ValueError('Multiple configured routes match. Specify --via and --host.')
            via = allowed[0] if allowed else 'tailnet'
        record = await enrollment.registration(invite.queue, invite.channel, invite.owner, invite.alias,
                                               via, user, host, port, key)
        tmp = tempfile.TemporaryDirectory(dir=dest.parent, prefix='pair-')
        try:
            profile = Path(tmp.name) / 'prepared'
            await enrollment.prepare_profile(profile, invite.project, record)
            public = (profile / 'identity.pub').read_text().strip()
            invite.destination(self.runner)
            receipt = secrets.token_hex(32)
            self.staged[receipt] = (invite, record, tmp)
            asyncio.get_running_loop().call_later(invite.expires - time.monotonic(), self.discard, receipt)
            return receipt + '\n' + public
        except BaseException:
            tmp.cleanup()
            raise

    async def finish(self, receipt):
        # Only successful results are repeatable, in case the HTTPS reply was lost.
        if receipt in self.completed:
            return 'OK'
        if not (item := self.staged.pop(receipt, None)):
            raise ValueError(EXPIRED)
        invite, record, tmp = item
        with tmp as name:
            profile = Path(name) / 'prepared'
            invite.destination(self.runner)
            route = enrollment.route_for(record)
            if not route:
                raise ValueError('SSH route has been revoked.')
            await tailnet.verify(record)
            await links.verify_login(profile, route)
            await tailnet.verify(record)
            async with self.runner._command_lock:
                dest, project = invite.destination(self.runner)
                if route != enrollment.route_for(record):
                    raise ValueError('SSH route changed. Request a new setup.')
                if invite.new_name:
                    from .task_store import timestamp
                    with self.runner.store.transaction() as conn:
                        project_sessions.reserve(conn, project, invite.queue, invite.channel, timestamp())
                profile.rename(dest)
        self.completed.add(receipt)
        asyncio.get_running_loop().call_later(120, self.completed.discard, receipt)
        self.notify(invite.channel, invite.project, invite.alias, 'SSH login verified')
        return 'OK'
