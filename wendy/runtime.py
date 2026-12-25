"""One conversation runtime per installation, regardless of transport."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable

from . import config, task_auth
from .conversation import ConversationEngine, launch_turn
from .enrichment import build_enrichment_end_nudge
from .notifications import Notifications
from .platforms import OutboundChannel
from .profiles import Profile, Tool, after_enrichment
from .recovery import OutageRecovery
from .turns import SYNTHETIC, GenerationJob, TurnOutcome, TurnPhase, TurnStore

_LOG = logging.getLogger(__name__)
_MAX_TIMEOUT_CONTINUATIONS = 2


class Runtime:
    """Own channel jobs, recovery, inbox progress and the tool server.

    Adapters archive incoming events and supply an outbound channel. Optional
    presentation callbacks never decide which job owns a channel.
    """

    def __init__(
        self,
        state,
        configs: dict[int, dict],
        outbound: Callable[[int], OutboundChannel | None],
        profile: Profile,
        *,
        run_model=None,
        turn_hooks: Callable[[int], dict] | None = None,
        on_outage: Callable[[int, int], None] | None = None,
    ):
        self.profile = profile
        self.engine = ConversationEngine(
            TurnStore(state),
            build_prompt=profile.build_prompt,
            model_options=profile.model_options,
            **({"run_model": run_model} if run_model else {}),
        )
        self.state = state
        self.configs = configs
        self._outbound = outbound
        self.turn_hooks = turn_hooks
        self.on_outage = on_outage
        self.active_jobs: dict[int, GenerationJob] = {}
        self.recovery = OutageRecovery(asyncio.get_running_loop)
        self.paused = False
        self.ready = True
        self._closed = False
        self._runner = None
        self.task_runner = None
        self._services: list[asyncio.Task] = []
        self._identified = asyncio.Event()
        self._last_synthetic = 0
        self.bot_id = config.WENDY_BOT_ID

    def identify(self, bot_id: int):
        self.bot_id = config.WENDY_BOT_ID = bot_id
        os.environ["WENDY_BOT_USER_ID"] = str(bot_id)
        self._identified.set()

    async def start(self, *, prepare_route=None, report_failure=None):
        from . import api_server

        if self._runner or self._closed:
            raise RuntimeError("Runtime already started or closed")
        restored = self.engine.store.recover()
        self.state.rollback_all_delivered_synthetics()
        if restored:
            _LOG.warning("Recovered %d interrupted conversation turns", restored)
        tools = self.profile.tools
        if Tool.WORKERS in tools:
            from .task_store import TaskStore
            from .tasks import TaskRunner
            self.task_runner = TaskRunner(store=TaskStore(self.state), configs=self.configs)
        self._runner = await api_server.start_server(
            int(config.PROXY_PORT),
            self,
            task_runner=self.task_runner,
        )

        if self.task_runner:
            self._services.append(asyncio.create_task(self.task_runner.run(), name="workers"))
        if tools.intersection({Tool.WAKES, Tool.WORKERS, Tool.WEBHOOKS}):
            notifications = Notifications(self, prepare_route=prepare_route, report_failure=report_failure)
            self._services.append(asyncio.create_task(self._poll(notifications), name="notifications"))

    async def _poll(self, notifications: Notifications):
        await self._identified.wait()
        await notifications.run()

    def get_outbound(self, cid: int):
        return self._outbound(cid) if self.ready and cid in self.configs else None

    def synthetic(self, cid: int, author: str, content: str):
        self._last_synthetic = max(self._last_synthetic + 1, SYNTHETIC + time.time_ns() // 1000)
        self.state.insert_message(self._last_synthetic, cid, None, 0, author, False, content, int(time.time()))

    def suspend(self):
        """Stop new work while replaying. Running reads must roll back first."""
        self.ready = False
        for job in self.active_jobs.values():
            if job.phase != TurnPhase.QUEUED and job.task and not job.task.cancelling():
                task_auth.deactivate_turn(job.turn_id)
                job.task.cancel()

    def resume(self):
        if self.ready or self._closed:
            return
        self.ready = True
        # Include unread rows from before a restart even if replay deduplicated
        # every message. An interrupted job might still be draining sends.
        for cid in self.configs:
            self.trigger(cid)

    def receive(self, cid: int, text: str, author: str, *, author_id: int | None = None):
        """Handle a newly archived chat event. Replayed history uses trigger instead."""
        if not self.ready or self.paused or cid not in self.configs:
            return
        if author_id in self.configs[cid].get("ignore_user_ids", ()):
            return
        active = self.active_jobs.get(cid)
        if active and text.strip() == self.profile.bot_name.upper():
            self.interrupt(cid, author)
        elif active and active.is_enrichment:
            return active.enrichment_end_time
        else:
            self.trigger(cid, force=True)

    def trigger(self, cid: int, *, force: bool = False):
        """Coalesce signals. Only force for an already verified wake or event."""
        if not self.ready or self.paused or cid not in self.configs:
            return
        if job := self.active_jobs.get(cid):
            job.new_message_pending = True
            return
        if force or self.pending(cid):
            self.replace(cid, GenerationJob())

    def pending(self, cid: int) -> bool:
        ignored = tuple(self.configs[cid].get("ignore_user_ids", ()))
        return self.state.has_pending_messages(cid, self.bot_id, ignored)

    def replace(self, cid: int, job: GenerationJob):
        """Publish the replacement before cancelling its predecessor."""
        if not self.ready or self.paused or cid not in self.configs:
            return
        old = self.active_jobs.get(cid)
        launch_turn(self.active_jobs, cid, job, self._respond(cid, job))
        self.recovery.cancel(cid)
        if old and old.task:
            task_auth.deactivate_turn(old.turn_id)
            old.task.cancel()

    def interrupt(self, cid: int, author: str):
        if self.ready and not self.paused and cid in self.active_jobs:
            self.replace(cid, GenerationJob())
            self.synthetic(cid, "System", f"[{author} interrupted you. Whatever you were doing may not be finished.]")

    async def _respond(self, cid: int, job: GenerationJob):
        progressed = False
        try:
            if not self.ready or self.paused:
                return
            before = self.state.get_last_seen(cid)
            hooks = self.turn_hooks(cid) if self.turn_hooks else {}
            outcome = await self.engine.run(cid, self.configs[cid], job, **hooks)
            if outcome == TurnOutcome.SUCCEEDED:
                progressed = self.state.get_last_seen(cid) != before
        finally:
            self._finish(cid, job, progressed)

    def _finish(self, cid: int, job: GenerationJob, progressed: bool = False):
        if self.active_jobs.get(cid) is not job:
            return
        del self.active_jobs[cid]
        if job.outcome == TurnOutcome.SUCCEEDED:
            self.recovery.reset(cid)
        if not self.ready or self.paused:
            return
        if job.outcome == TurnOutcome.UNAVAILABLE:
            if not self.pending(cid):
                self.recovery.reset(cid)
                return
            delay = self.recovery.schedule(cid, self._retry)
            _LOG.warning("Model unavailable in %s, retrying in %ds", cid, delay)
            if self.on_outage and self.recovery.attempts(cid) == 1:
                self.on_outage(cid, delay)
            return
        if job.outcome != TurnOutcome.INTERRUPTED:
            if job.is_enrichment:
                continuation = after_enrichment(job)
                if continuation is None:
                    self.synthetic(cid, "System", build_enrichment_end_nudge())
                self.replace(cid, continuation or GenerationJob())
                return
            if job.outcome == TurnOutcome.TIMED_OUT and job.continuation_count < _MAX_TIMEOUT_CONTINUATIONS:
                self.synthetic(
                    cid,
                    "System",
                    "[Your CLI session was interrupted because it hit the time limit. "
                    "Pick up where you left off -- check messages first.]",
                )
                self.replace(cid, GenerationJob(continuation_count=job.continuation_count + 1))
                return
        # Drain a partial page, but never poll the model if it made no progress.
        if progressed or job.new_message_pending:
            self.trigger(cid)

    def _retry(self, cid: int):
        if self.paused or cid in self.active_jobs or not self.ready:
            return
        if not self.pending(cid) or self.get_outbound(cid) is None:
            self.recovery.reset(cid)
            return
        self.trigger(cid, force=True)

    async def close(self):
        self._closed = True
        self.ready = False
        self.recovery.cancel_all()
        tasks = self._services + [job.task for job in self.active_jobs.values() if job.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.active_jobs.clear()
        self._services.clear()
        self.task_runner = None
        from .conversation_clients import clients
        await clients.close()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
