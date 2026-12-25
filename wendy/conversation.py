"""Run a conversation against one installation's store and model.

The host maps its own room IDs, keeps the active job for tool authorization,
and decides when to start another turn. No gateway client is needed here.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine

from . import task_auth
from .config import resolve_model
from .model_stream import ClaudeCliError
from .turns import GenerationJob, TurnOutcome, TurnPhase, TurnStore, current_turn

_LOG = logging.getLogger(__name__)


def launch_turn(
    active: dict[int, GenerationJob],
    channel_id: int,
    job: GenerationJob,
    response: Coroutine,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Publish the owner before scheduling it. A failed launch keeps the old owner."""
    previous = active.get(channel_id)
    active[channel_id] = job
    try:
        job.task = (loop or asyncio.get_running_loop()).create_task(response)
    except BaseException:
        if asyncio.iscoroutine(response):
            response.close()
        if previous is None:
            active.pop(channel_id, None)
        else:
            active[channel_id] = previous
        raise


async def _run_model(**kwargs) -> None:
    # Load the process-scoped CLI and its subscription routing only when used.
    from .cli import run_cli
    from .provider_fallback import run_with_fallback

    await run_with_fallback(run_cli, **kwargs)


class ConversationEngine:
    """One engine per host. Locks span retries, rollback and accepted sends."""

    def __init__(
        self,
        store: TurnStore,
        *,
        build_prompt: Callable[[int, dict], str],
        run_model: Callable[..., Awaitable[None]] = _run_model,
        model_options: Callable[[GenerationJob, str], dict] | None = None,
    ) -> None:
        self.store = store
        self.build_prompt = build_prompt
        self.run_model = run_model
        self.model_options = model_options
        self._locks: dict[int, asyncio.Lock] = {}

    async def run(
        self,
        channel_id: int,
        channel_config: dict,
        job: GenerationJob,
        *,
        model_override: str | None = None,
        on_provider: Callable[[str], Awaitable[None]] | None = None,
        on_error: Callable[[ClaudeCliError], None] | None = None,
    ) -> TurnOutcome:
        """Process one job. Cancellation propagates after durable cleanup."""
        lock = self._locks.setdefault(channel_id, asyncio.Lock())
        try:
            async with lock:
                while True:
                    job.transition(TurnPhase.RUNNING)
                    job.outcome = None
                    retry = await self._attempt(
                        channel_id, channel_config, job, model_override, on_provider, on_error,
                    )
                    if retry is None:
                        break
                    job.transition(TurnPhase.RETRYING)
                    delay, model_override = retry
                    await asyncio.sleep(delay)
                    job.turn_id = uuid.uuid4().hex
        except asyncio.CancelledError:
            job.outcome = TurnOutcome.INTERRUPTED
            raise
        except Exception:
            job.outcome = TurnOutcome.FAILED
            _LOG.exception("Conversation failed for channel %s", channel_id)
        finally:
            job.transition(TurnPhase.FINISHED)
            _LOG.info("Conversation turn finished: channel=%s turn=%s outcome=%s",
                      channel_id, job.turn_id, job.outcome)
        assert job.outcome is not None
        return job.outcome

    async def _attempt(
        self,
        channel_id: int,
        channel_config: dict,
        job: GenerationJob,
        model_override: str | None,
        on_provider: Callable[[str], Awaitable[None]] | None,
        on_error: Callable[[ClaudeCliError], None] | None,
    ) -> tuple[int, str] | None:
        resolved = resolve_model(channel_config.get("model") or "sonnet")
        begun = False
        context = current_turn.set(job.turn_id)
        try:
            prompt = self.build_prompt(channel_id, channel_config)
            options = self.model_options(job, resolved) if self.model_options else {}
            self.store.begin(channel_id, job.turn_id)
            begun = True
            await self.run_model(
                channel_id=channel_id,
                channel_config=channel_config,
                system_prompt=prompt,
                model_override=model_override,
                on_provider=on_provider,
                **options,
            )
            job.outcome = TurnOutcome.SUCCEEDED
        except ClaudeCliError as error:
            job.outcome = TurnOutcome.TIMED_OUT if "timed out" in str(error).lower() else TurnOutcome.FAILED
            if error.overloaded:
                if model_override is None:
                    _LOG.warning("Channel %s overloaded, retrying %s in 10s", channel_id, resolved)
                    return 10, resolved
                if not job.overload_retried:
                    job.overload_retried = True
                    _LOG.warning("Channel %s still overloaded, retrying %s in 60s", channel_id, model_override)
                    return 60, model_override
                job.outcome = TurnOutcome.UNAVAILABLE
            if on_error:
                on_error(error)
            else:
                _LOG.error("Model error for channel %s: %s", channel_id, error)
        except asyncio.CancelledError:
            job.outcome = TurnOutcome.INTERRUPTED
            raise
        except Exception:
            job.outcome = TurnOutcome.FAILED
            raise
        finally:
            job.transition(TurnPhase.SETTLING)
            task_auth.deactivate_turn(job.turn_id)
            try:
                await _drain_sends(job)
            finally:
                current_turn.reset(context)
                if begun:
                    self.store.finish(job.turn_id, job.outcome or TurnOutcome.INTERRUPTED)
        return None


async def _drain_sends(job: GenerationJob) -> None:
    """A replacement must see the outcome of sends accepted before cancellation."""
    if not job.pending_sends:
        return
    draining = asyncio.gather(*job.pending_sends, return_exceptions=True)
    cancelled = False
    while not draining.done():
        try:
            await asyncio.shield(draining)
        except asyncio.CancelledError:
            job.outcome = TurnOutcome.INTERRUPTED
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
