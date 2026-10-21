"""``HTTPS_PROXY`` front end for the cache proxy.

Why not ``ANTHROPIC_BASE_URL``: with a custom base URL the CLI switches to
"gateway" behaviour. Tested 2026-10-21 on CLI 2.1.280: it reported a 200k
context window for Opus 5.5 (1M direct) and sent a different 30k-token prompt
that missed the cache. Wendy's ~870k-token sessions would be force-compacted.
Through an HTTPS proxy the CLI still believes it talks to api.anthropic.com
and sends exactly what it sends direct.

CONNECT to an intercepted host (api.anthropic.com) is answered with our own
certificate (see ``proxy_tls.py``) and the decrypted HTTP/1.1 stream is piped
into the cache proxy's internal app. Every other host is relayed as raw bytes,
so tools the CLI runs (curl, git, pip) still work and see the real servers.
The proxy-auth username in ``HTTPS_PROXY`` (``http://ch-<id>:x@...``) names the
conversation; the internal app looks it up by the pipe's local port.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
import ssl

_LOG = logging.getLogger(__name__)
TAG_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
CONNECTED = b"HTTP/1.1 200 Connection Established\r\n\r\n"


def tag_from_headers(lines: list[str]) -> str | None:
    """Conversation tag from a ``Proxy-Authorization: Basic`` header (the username)."""
    for line in lines:
        name, _, value = line.partition(":")
        if name.strip().lower() != "proxy-authorization":
            continue
        scheme, _, token = value.strip().partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            user = base64.b64decode(token.strip()).decode("utf-8").partition(":")[0]
        except (ValueError, UnicodeDecodeError):
            return None
        return user if TAG_RE.match(user) else None
    return None


async def _pipe(r1, w1, r2, w2) -> None:
    async def copy(src, dst):
        try:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
        except (ConnectionError, OSError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                dst.close()
            except Exception:   # already closed / transport gone
                pass

    await asyncio.gather(copy(r1, w2), copy(r2, w1))


class TunnelFront:
    def __init__(self, *, intercept_hosts: tuple[str, ...], internal_port: int, ssl_ctx: ssl.SSLContext,
                 tunnel_tags: dict[int, str]) -> None:
        self.intercept_hosts = {h.lower() for h in intercept_hosts}
        self.internal_port = internal_port
        self.ssl_ctx = ssl_ctx
        self.tunnel_tags = tunnel_tags

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) >= 2 and parts[0].upper() != "CONNECT" and parts[1].startswith("/"):
            # Plain origin-form HTTP (the /_keepwarm admin endpoints): hand the
            # whole connection to the internal app.
            await self._to_internal(reader, writer, head)
            return
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            await self._refuse(writer, b"405 Method Not Allowed")
            return
        host, sep, port_text = parts[1].rpartition(":")
        if not sep:
            host, port_text = parts[1], "443"
        host = host.strip("[]").lower()
        try:
            port = int(port_text)
        except ValueError:
            await self._refuse(writer, b"400 Bad Request")
            return
        if host in self.intercept_hosts and port == 443:
            await self._intercept(reader, writer, tag_from_headers(lines[1:]))
        else:
            await self._relay(reader, writer, host, port)

    async def _refuse(self, writer, status: bytes) -> None:
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        try:
            await writer.drain()
        finally:
            writer.close()

    async def _intercept(self, reader, writer, tag: str | None) -> None:
        writer.write(CONNECTED)
        await writer.drain()
        try:
            await writer.start_tls(self.ssl_ctx, ssl_handshake_timeout=30)
        except (ssl.SSLError, OSError, TimeoutError) as exc:
            _LOG.warning("cache proxy: TLS handshake with CLI failed: %s", exc)
            writer.close()
            return
        inner_reader, inner_writer = await asyncio.open_connection("127.0.0.1", self.internal_port)
        local_port = inner_writer.get_extra_info("sockname")[1]
        self.tunnel_tags[local_port] = tag or ""
        try:
            await _pipe(reader, writer, inner_reader, inner_writer)
        finally:
            self.tunnel_tags.pop(local_port, None)

    async def _to_internal(self, reader, writer, head: bytes) -> None:
        inner_reader, inner_writer = await asyncio.open_connection("127.0.0.1", self.internal_port)
        inner_writer.write(head)
        await inner_writer.drain()
        await _pipe(reader, writer, inner_reader, inner_writer)

    async def _relay(self, reader, writer, host: str, port: int) -> None:
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, port), 30)
        except (OSError, TimeoutError):
            await self._refuse(writer, b"502 Bad Gateway")
            return
        writer.write(CONNECTED)
        await writer.drain()
        await _pipe(reader, writer, up_reader, up_writer)
