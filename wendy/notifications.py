"""Deliver durable wakes, task results and webhooks through the shared inbox."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING

from .profiles import Tool

if TYPE_CHECKING:
    from .runtime import Runtime

_LOG = logging.getLogger(__name__)


def _report(notice) -> str:
    data = notice.payload or {}
    status = data.get("status", "completed")
    duration = f" in {data['duration']}" if data.get("duration") else ""
    summary = (data.get("summary") or "").strip()
    if project := data.get("project"):
        task = data.get('task_id', 'unknown')
        text = f"[Project {project} · task {task} · {status}{duration}]"
        if summary:
            text += f"\n{summary}"
        if data.get("verified") and status == "succeeded":
            return text + f"\nChecks passed and listed paths exist. Trust this result. Relay briefly. For fixes use wtask send {project!r}."
        if status == "needs_input":
            return text + f"\nAnswer with wtask tell {task} 'answer', then wtask resume {task}."
        return text + f"\nRelay limits. For fixes use wtask send {project!r}. Record the tested build with wtask record {task}."
    text = f"[Task System] Background task {data.get('task_id', 'unknown')} ({notice.title}) {status}{duration}."
    if summary:
        text += f"\nAgent report: {summary}"
    return (text + "\nRelay the result and untested parts briefly. Use wtask result for detail. "
            "Send iterative fixes back to the project. Use wtask record for installed or accepted builds.")


class Notifications:
    def __init__(self, runtime: Runtime, *, prepare_route=None, report_failure=None):
        self.runtime = runtime
        self.prepare_route = prepare_route
        self.report_failure = report_failure
        self.dispatched: set[int] = set()
        self.primary = tuple(runtime.configs)

    async def run(self):
        while True:
            try:
                await self.poll()
            except Exception:
                _LOG.exception("Notification delivery failed")
            await asyncio.sleep(5)

    async def poll(self):
        rt = self.runtime
        if not rt.ready or rt.paused or not rt.configs:
            return
        state = rt.state
        tools = rt.profile.tools
        if Tool.WAKES in tools:
            self.dispatched.difference_update(state.queue_due_wakes(int(time.time())))
        unseen = state.get_unseen_notifications_for_wendy()
        self.dispatched.intersection_update(n.id for n in unseen)
        seen = []
        for notice in unseen:
            cid = notice.channel_id
            payload = notice.payload or {}
            if notice.type == "scheduled_wake" and Tool.WAKES in tools and cid:
                if not await self._routable(cid):
                    continue
                if (payload.get("failed") and not payload.get("reported")
                        and cid not in rt.active_jobs and self.report_failure):
                    if await self.report_failure(cid, notice.title):
                        state.mark_wake_failure_reported(notice.id)
                if notice.id in self.dispatched or rt.recovery.pending(cid) or not rt.ready or rt.paused:
                    continue
                text = f"[Scheduled wake: {notice.title}] {payload['message']}"
                if state.materialize_task_notification(notice.id, cid, text, author="Self-Wake"):
                    rt.trigger(cid)
                    self.dispatched.add(notice.id)
            elif notice.type in ("task_completion", "task_started") and Tool.WORKERS in tools:
                # Only unaddressed legacy events can use a default channel.
                if cid is None:
                    cid = next((c for c in self.primary if rt.configs[c].get("mode") == "full"),
                               next(iter(self.primary), None))
                if not cid or not await self._routable(cid):
                    continue
                if notice.type == "task_started":
                    state.materialize_task_notification(notice.id, cid,
                        f"[Task System] Task {payload.get('task_id', 'unknown')} ({notice.title}) "
                        f"{payload.get('status', 'started')}. {payload.get('summary', '')}")
                    seen.append(notice.id)
                elif not rt.recovery.pending(cid) and state.materialize_task_notification(notice.id, cid, _report(notice)):
                    rt.trigger(cid)
            elif notice.type == "webhook" and Tool.WEBHOOKS in tools and cid in self.primary:
                raw = payload.get("raw", payload)
                body = json.dumps(raw, indent=2) if isinstance(raw, dict) else str(raw)
                author = f"Webhook: {notice.source.title()}"
                rt.synthetic(cid, author, f"[{author}] {notice.title}" + ("\n" + body if raw else ""))
                seen.append(notice.id)
        if seen:
            state.mark_notifications_seen_by_wendy(seen)

    async def _routable(self, cid):
        if self.prepare_route:
            await self.prepare_route(cid)
        return not self.runtime.paused and self.runtime.get_outbound(cid) is not None
