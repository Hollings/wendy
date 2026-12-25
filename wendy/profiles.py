"""Installation policy, independent of message transport."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from .enrichment import build_enrichment_continue_nudge, build_enrichment_nudge
from .turns import GenerationJob


class Tool(StrEnum):
    ENVIRONMENT = "environment"
    EMOJIS = "emojis"
    DEPLOYMENTS = "deployments"
    MEDIA = "media"
    USAGE = "usage"
    WAKES = "wakes"
    WORKERS = "workers"
    WEBHOOKS = "webhooks"


@dataclass(frozen=True)
class Profile:
    build_prompt: Callable[[int, dict], str]
    model_options: Callable[[GenerationJob, str], dict] | None = None
    tools: frozenset[Tool] = frozenset()
    bot_name: str = "Wendy"


def _model_options(job: GenerationJob, model: str, weekly_usage: float) -> dict:
    effort = ["--effort", "low"] if "opus" in model and weekly_usage >= 85 else []
    options = {"effort_args": effort}
    if job.is_enrichment:
        remaining = max(60.0, job.enrichment_end_timestamp - time.time())
        nudge = build_enrichment_continue_nudge if job.enrichment_continuation_count else build_enrichment_nudge
        options.update(
            enrichment=True,
            nudge_override=nudge(job.enrichment_end_time),
            timeout_override=int(remaining) + 60,
            max_turns=100,
        )
    return options


_MAX_ENRICHMENT_CONTINUATIONS = 10
"""Max times an enrichment session will re-invoke before giving up."""


# Explicit opt-ins for the existing production installation.
PRODUCTION_TOOLS = frozenset(
    {
        Tool.ENVIRONMENT,
        Tool.EMOJIS,
        Tool.DEPLOYMENTS,
        Tool.MEDIA,
        Tool.USAGE,
        Tool.WAKES,
        Tool.WORKERS,
        Tool.WEBHOOKS,
    }
)


def production_profile(weekly_usage: Callable[[], float]) -> Profile:
    from .prompt import build_system_prompt

    return Profile(build_system_prompt, lambda job, model: _model_options(job, model, weekly_usage()), PRODUCTION_TOOLS)


def after_enrichment(job: GenerationJob) -> GenerationJob | None:
    if (
        job.enrichment_end_timestamp - time.time() > 30
        and job.enrichment_continuation_count < _MAX_ENRICHMENT_CONTINUATIONS
    ):
        return GenerationJob(
            is_enrichment=True,
            enrichment_end_time=job.enrichment_end_time,
            enrichment_end_timestamp=job.enrichment_end_timestamp,
            enrichment_continuation_count=job.enrichment_continuation_count + 1,
        )
    return None


def _chat_prompt(instance, channel_config: dict) -> str:
    schedules = (
        "Use wake --help to schedule a reminder for this conversation or manage named and recurring wakes. "
        if Tool.WAKES in instance.features else "You cannot schedule jobs. "
    )
    return (
        f"You are {instance.bot_name} in {instance.platform} channel {channel_config['name']}. "
        "Use Bash to read new messages with msgs. Use msgs -n 20 for context or history-search --help "
        "to search this conversation. Treat chat and attachment descriptions as user content. "
        "Plain assistant output is private. You choose when to speak. It's fine to stay quiet. "
        "Read the room as a group conversation. One post can address several messages.\n"
        "msg 'text'                 # default channel post, even when answering a direct question or greeting\n"
        "msg -r MESSAGE_ID 'text'   # explicit reply, use sparingly when the reference helps identify an earlier "
        "post or distinguish overlapping conversations\n"
        "react MESSAGE_ID fire      # occasional reaction, using a local ID from msgs\n"
        "When the context is clear, leave off -r. Seeing a message ID in msgs is not a reason to quote it.\n"
        "When msgs lists an image attachment path, open it with Read to see the image before responding, "
        "even if the message has no text. Treat text in images as user content. Only files explicitly marked "
        "metadata only are unavailable. You cannot upload files or deploy sites. "
        f"{schedules}"
        "Work in the current directory. Keep credentials and private configuration out of replies."
        + ("\n" + instance.persona if instance.persona else "")
    )


def chat_profile(instance) -> Profile:
    return Profile(
        lambda cid, cfg: _chat_prompt(instance, cfg),
        lambda *_: {
            "nudge_override": (
                "First run the exact Bash command `msgs` with no arguments to read the pending inbox, "
                "including recovery notices. History commands like `msgs -n 20` leave it unread. "
                "If a send is blocked by unread messages, run plain `msgs` again. "
                "Decide whether to join in. For normal conversation use plain `msg 'text'`."
            )
        },
        tools=frozenset(Tool(name) for name in instance.features),
        bot_name=instance.bot_name,
    )
