"""Shared conversation filtering for Discord events and the cached inbox."""
from __future__ import annotations

import re

# Other bots use !commands too. Require a complete command name, not just
# punctuation: !!, !?, ! hello and /text are ordinary conversation.
_COMMAND = re.compile(r"^![A-Za-z][A-Za-z0-9_-]*(?=\s|$)")


def ignores_conversation(content: str | None) -> bool:
    """Reserve a leading '-' for opt-out and !name [args] for bot commands."""
    return bool(content and (content.startswith("-") or _COMMAND.match(content)))
