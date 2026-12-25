"""Download connector image attachments without exposing signed URLs to tools."""
import asyncio
import logging
import os
import tempfile
from pathlib import Path

import aiohttp
from yarl import URL

from ..paths import attachments_dir

_LOG = logging.getLogger(__name__)
_LIMIT = 5_000_000
_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def _valid(data, ext):
    return (
        (ext == "png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
        or (ext == "jpg" and data.startswith(b"\xff\xd8\xff"))
        or (ext == "gif" and data.startswith((b"GIF87a", b"GIF89a")))
        or (ext == "webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )


async def _fetch(session, link, ext):
    async with session.get(URL(link, encoded=True), allow_redirects=False) as response:
        if response.status != 200 or (response.content_length or 0) > _LIMIT:
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(data) + len(chunk) > _LIMIT:
                return None
            data.extend(chunk)
        if _valid(data, ext):
            return ext, data
    return None


async def download_images(event, endpoint: str):
    candidates = {}
    for index, file in enumerate(event.get("attachments", ())):
        link = file.get("download")
        ext = _TYPES.get(file.get("content_type"))
        if (ext and isinstance(link, str) and link.startswith(endpoint)
                and 0 <= (file.get("size") or 0) <= _LIMIT):
            candidates[index] = (link, ext)
            if len(candidates) == 4:
                break
    if not candidates:
        return {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), auto_decompress=False,
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        results = await asyncio.gather(*(_fetch(session, *item) for item in candidates.values()),
                                       return_exceptions=True)
    images = {i: result for i, result in zip(candidates, results, strict=True) if isinstance(result, tuple)}
    if len(images) < len(candidates):
        _LOG.warning("Could not retrieve %d image(s), retaining metadata", len(candidates) - len(images))
    return images


def save_images(folder: str, mid: int, images: dict) -> list[str]:
    """Publish complete files before the inbox commit. Never use sender filenames."""
    directory = attachments_dir(folder)
    directory.mkdir(parents=True, exist_ok=True)
    files = []
    for index, (ext, data) in images.items():
        target = directory / f"msg_{mid}_{index + 1}.{ext}"
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                temp.chmod(0o644)
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        files.append(target.as_uri())
    return files
