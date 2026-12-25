"""Wendy v2 entry point.

Usage: python -m wendy
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .installation import MARKER, bind_storage, load_installation


def main() -> None:
    # Configure logging
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    platform = os.environ.get("WENDY_PLATFORM", "discord")
    check = sys.argv[1:] == ["--check"]
    if platform != "discord":
        import asyncio

        try:
            instance = load_installation()
            if not check and sys.argv[1:]:
                raise ValueError("Expected no arguments or --check")
            bind_storage(instance, check_only=check)
            from .platforms.remote import run
            if check:
                logging.info("Validated %s (%s, %d channels) offline", instance.name, platform, len(instance.channels))
                return
            asyncio.run(run(instance))
        except (ValueError, OSError, RuntimeError) as exc:
            raise SystemExit(f"Installation error: {exc}") from None
        return

    roots = [Path(os.getenv("WENDY_BASE_DIR", "/data/wendy")),
             Path(os.getenv("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))]
    if db_path := os.getenv("WENDY_DB_PATH"):
        roots.extend(Path(db_path).resolve().parents)
    if os.getenv("WENDY_INSTALLATION_FILE") or any((root / MARKER).exists() for root in roots):
        raise SystemExit("Refusing to start Discord with isolated installation settings or storage")
    if check:
        raise SystemExit("--check requires an isolated installation")
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        logging.error("DISCORD_TOKEN environment variable is required")
        sys.exit(1)

    from .discord_client import WendyBot

    bot = WendyBot()
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
