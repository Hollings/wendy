"""Outbound interface shared by native gateways and subprocess connectors."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from ..profiles import Profile
from ..turns import GenerationJob

if TYPE_CHECKING:
    from ..state import StateManager


@dataclass(frozen=True)
class Receipt:
    id: int
    content: str
    attachments: list[dict] = field(default_factory=list)


class OutboundChannel(Protocol):
    """Prepare every action before starting the first send in a batch."""

    def prepare_send(self, body: dict) -> dict: ...
    def prepare_reaction(self, message_id: int, emoji: str) -> dict: ...
    async def send(self, **kwargs) -> Receipt: ...
    async def react(self, still_active: Callable[[], bool], **kwargs) -> None: ...


class Gateway(Protocol):
    state: StateManager
    bot_id: int
    profile: Profile
    active_jobs: dict[int, GenerationJob]
    configs: dict[int, dict]

    def get_outbound(self, channel_id: int) -> OutboundChannel | None: ...
