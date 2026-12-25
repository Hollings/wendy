"""Match an owner-supplied host against the existing node's local peer map."""
from __future__ import annotations

import asyncio
import ipaddress
import json
from contextlib import suppress

_CGNAT = ipaddress.ip_network('100.64.0.0/10')


def looks_private(host):
    try:
        return ipaddress.IPv4Address(host) in _CGNAT
    except ValueError:
        return '.' not in host or host.endswith('.ts.net')


def match_peer(status, host):
    """Never resolve tailnet names using system DNS or accept subnet routes."""
    if not isinstance(status, dict) or status.get('BackendState') != 'Running' or not isinstance(status.get('Peer'), dict):
        raise ValueError('The existing Tailscale node is unavailable. Check it before retrying.')
    matches = []
    for peer in status['Peer'].values():
        if not isinstance(peer, dict) or not peer.get('ID') or peer.get('Expired'):
            continue
        name = (peer.get('DNSName') or '').lower().rstrip('.')
        addresses = []
        for raw in peer.get('TailscaleIPs') or ():
            with suppress(ValueError):
                ip = ipaddress.IPv4Address(raw)
                if ip in _CGNAT:
                    addresses.append(str(ip))
        if addresses and (host in addresses or (name and host in (name, name.partition('.')[0]))):
            matches.append({'id': peer['ID'], 'address': host if host in addresses else addresses[0]})
    if len(matches) != 1:
        raise ValueError('No unique Tailscale peer matches this host. Use its exact MagicDNS name or Tailscale IPv4.')
    return matches[0]


async def resolve_peer(host):
    # The fixed command reads local status only. No hostnames from chat go into it.
    try:
        child = await asyncio.create_subprocess_exec(
            'docker', 'exec', 'wendy-managed-tailnet', 'tailscale', '--socket=/node/tailscaled.sock',
            'status', '--json', stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            raw, _ = await asyncio.wait_for(child.communicate(), 5)
        finally:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()
        if child.returncode:
            raise OSError
        status = json.loads(raw)
    except (OSError, TimeoutError, ValueError):
        raise ValueError('Could not verify the existing Tailscale node. No direct connection attempted.') from None
    return match_peer(status, host)


async def verify(grant):
    if 'peer' in grant:
        current = await resolve_peer(grant['peer']['address'])
        if current != grant['peer']:
            raise ValueError('Tailscale peer identity changed. Verify the machine before reconnecting.')
