"""Validate an installation before importing anything that opens its database.

This module is also used by the offline provisioning tool. Keep it stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MARKER = ".wendy-installation.json"


@dataclass(frozen=True)
class Channel:
    id: str
    name: str


@dataclass(frozen=True)
class Installation:
    name: str
    platform: str
    space: str
    channels: tuple[Channel, ...]
    bot_name: str = "Wendy"
    persona: str = ""
    features: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, data: dict) -> Installation:
        required = {"name", "platform", "space", "channels"}
        if not isinstance(data, dict) or not required <= data.keys() <= required | {"bot_name", "persona", "features"}:
            raise ValueError("Expected name, platform, space and channels in installation manifest")
        name, platform, space = data["name"], data["platform"], data["space"]
        bot_name, persona = data.get("bot_name", "Wendy"), data.get("persona", "")
        if not isinstance(bot_name, str) or not bot_name.strip() or not bot_name.isprintable() or len(bot_name) > 64:
            raise ValueError("Invalid bot name")
        if not isinstance(persona, str) or "\0" in persona or len(persona.encode()) > 32768:
            raise ValueError("Persona must be plain text up to 32 KiB")
        if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9-]{0,47}", name):
            raise ValueError("Invalid installation name")
        if not isinstance(platform, str) or platform not in CONNECTORS:
            raise ValueError("Unknown installation platform")
        if not isinstance(space, str) or not space:
            raise ValueError("Expected a space identifier")
        if not isinstance(data["channels"], list) or not data["channels"]:
            raise ValueError("At least one allowed channel is required")
        channels = []
        for cfg in data["channels"]:
            if not isinstance(cfg, dict) or cfg.keys() != {"name", "id"}:
                raise ValueError("Expected a name and id for each channel")
            channel = Channel(**cfg)
            if not isinstance(channel.name, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", channel.name):
                raise ValueError("Invalid channel folder")
            if not isinstance(channel.id, str) or not channel.id:
                raise ValueError("Invalid channel ID")
            if any(c.name.casefold() == channel.name.casefold() or c.id == channel.id for c in channels):
                raise ValueError("Duplicate channel or folder")
            channels.append(channel)
        features = data.get("features", [])
        if not isinstance(features, list) or any(item != "wakes" for item in features):
            raise ValueError("Unsupported isolated feature. Allowed features: wakes")
        instance = cls(name, platform, space, tuple(channels), bot_name.strip(), persona.strip(), frozenset(features))
        CONNECTORS[platform].validate(instance)
        return instance


@dataclass(frozen=True)
class ConnectorSpec:
    command: tuple[str, ...]
    environment: tuple[str, ...]
    store: str
    max_bytes: int
    validate: Callable[[Installation], None]
    image_endpoint: str | None = None


def _validate_colibri(instance: Installation) -> None:
    if not re.fullmatch(r"did:(plc|web):[A-Za-z0-9.:%_-]+", instance.space):
        raise ValueError("Expected a Colibri space DID")
    prefix = f"at:space/{instance.space}/social.colibri.beta.channel.text/"
    for channel in instance.channels:
        if not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9_~:-][A-Za-z0-9._~:-]{0,511}", channel.id):
            raise ValueError("Expected a Colibri text channel in the configured space")


# Only reviewed, built-in connectors can launch executables or read credentials.
CONNECTORS = {
    "colibri": ConnectorSpec(
        command=("node", str(Path(__file__).resolve().parents[1] / "services/colibri/host.mjs")),
        environment=("COLIBRI_IDENTIFIER", "COLIBRI_PASSWORD", "COLIBRI_SERVICE"),
        store="COLIBRI_STORE_DIR", max_bytes=2048, validate=_validate_colibri,
        image_endpoint="https://api.colibri.social/xrpc/social.colibri.beta.blob.get?",
    ),
}


def load_installation() -> Installation:
    path = os.environ.get("WENDY_INSTALLATION_FILE", "")
    if not Path(path).is_absolute():
        raise ValueError("WENDY_INSTALLATION_FILE must be an absolute path")
    instance = Installation.parse(json.loads(Path(path).read_text(encoding="utf-8")))
    if instance.platform != os.environ.get("WENDY_PLATFORM"):
        raise ValueError("Platform and installation manifest disagree")
    forbidden = ("DISCORD_TOKEN", "WENDY_CHANNEL_CONFIG", "WENDY_DEPLOY_TOKEN", "WENDY_DB_PATH",
                 "WENDY_GAMES_TOKEN", "CLAUDE_SYNC_KEY", "WENDY_CHATGPT_AUTH_FILE",
                 "WEBHOOK_URL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    if (any(os.getenv(key) for key in forbidden)
            or any(os.getenv(key, "0") != "0" for key in ("WENDY_CHATGPT_FALLBACK", "WENDY_DEV_MODE"))):
        raise ValueError("Remove inherited platform, deployment and fallback credentials")
    return instance


def bind_storage(instance: Installation, *, check_only: bool = False) -> None:
    """An empty set of roots can be claimed once. Reject unmarked or mixed data."""
    roots = {}
    tags = []
    identity = {"name": instance.name, "platform": instance.platform, "space": instance.space}
    for key in ("WENDY_BASE_DIR", "CLAUDE_CONFIG_DIR", CONNECTORS[instance.platform].store):
        raw = Path(os.getenv(key, ""))
        if not raw.is_absolute() or raw.is_symlink():
            raise ValueError(f"{key} must be an absolute directory, not a symlink")
        root = raw.resolve()
        if root == root.parent or any(root.is_relative_to(r) or r.is_relative_to(root) for r in roots.values()):
            raise ValueError("Storage directories must be separate")
        roots[key] = root
        marker = root / MARKER
        if marker.is_symlink():
            raise ValueError("Invalid storage marker")
        if marker.exists():
            tag = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(tag, dict) or tag.get("identity") != identity or tag.get("role") != key or not tag.get("id"):
                raise ValueError(f"{key} belongs to a different installation or role")
            tags.append(tag["id"])
        elif root.exists() and any(p.name != "lost+found" for p in root.iterdir()):
            raise ValueError(f"Refusing to adopt nonempty, unmarked {key}")
    if tags and (len(tags) != len(roots) or any(tag != tags[0] for tag in tags)):
        raise ValueError("Mismatched installation volumes. Restore the complete set")
    base = roots["WENDY_BASE_DIR"]
    for part in ("channels", "shared", "shared/wendy.db", "tmp", "claude_fragments",
                 *(f"channels/{channel.name}" for channel in instance.channels)):
        if (base / part).is_symlink():
            raise ValueError("Refusing a linked workspace or database")
    if check_only:
        return
    if not tags:
        identifier = uuid.uuid4().hex
        for key, root in roots.items():
            root.mkdir(parents=True, exist_ok=True)
            with (root / MARKER).open("x", encoding="utf-8") as stream:
                json.dump({"identity": identity, "role": key, "id": identifier}, stream)
    if os.name == "posix" and os.getuid() == 0:
        roots[CONNECTORS[instance.platform].store].chmod(0o700)
        os.chown(roots["CLAUDE_CONFIG_DIR"], 1000, 1000)
        temp = roots["WENDY_BASE_DIR"] / "tmp"
        temp.mkdir(exist_ok=True)
        os.chown(temp, 1000, 1000)
