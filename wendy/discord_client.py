"""Discord gateway -- message handling, attachment saving and channel policy.

Bridges Discord events to Claude CLI sessions. Each whitelisted channel gets
a persistent Claude CLI session; incoming messages trigger CLI invocations
that respond via the internal HTTP API.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import shutil
import time
from pathlib import Path

import aiohttp
import discord
from discord.ext import commands, tasks

from .cli import ClaudeCliError, setup_wendy_scripts
from .config import (
    ENRICHMENT_DURATION,
    ENRICHMENT_ENABLED,
    ENRICHMENT_HOUR_UTC,
    ENRICHMENT_MINUTE_UTC,
    MESSAGE_LOGGER_GUILDS,
    USAGE_BUDGET_FACTOR,
    parse_channel_configs,
)
from .discord_commands import register_commands, version_presence_text
from .forwards import all_attachments, has_visible_payload, render_forwarded_content
from .message_routing import ignores_conversation
from .paths import (
    attachments_dir,
    claude_md_path,
    ensure_channel_dirs,
    ensure_shared_dirs,
    folder_for_config,
)
from .platforms.discord import DiscordChannel
from .profiles import production_profile
from .runtime import Runtime
from .state import state as state_manager
from .turns import GenerationJob

_LOG = logging.getLogger(__name__)
_HISTORY_CHECKPOINT = 'discord_history_catchup:'

_cached_usage: dict = {}
"""Latest parsed usage data from get_usage.sh (updated by _maybe_update_presence)."""

# Minimum seconds between presence updates (15 minutes).
_PRESENCE_INTERVAL = 900


class WendyBot(commands.Bot):
    """Main Wendy Discord bot.

    Handles message listening, caching, attachment downloads, and
    coordinating with Claude CLI for response generation. Also runs
    the internal HTTP server that Claude CLI curls.
    """

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        super().__init__(command_prefix="!", intents=intents)

        self.channel_configs: dict[int, dict] = parse_channel_configs()
        self.whitelist_channels: set[int] = set(self.channel_configs.keys())
        profile = production_profile(lambda: _cached_usage.get("week_all_percent", 0))
        self.runtime = Runtime(state_manager, self.channel_configs, self._outbound, profile,
                               turn_hooks=self._turn_hooks, on_outage=self._outage_notice)
        self.runtime.paused = os.getenv("WENDY_PAUSED", "") not in ("", "0", "false", "False")
        self._notification_routes = {}
        self._presence_updated_at: float = 0.0
        self._enrichment_last_run_date: dict[int, datetime.date] = {}
        self._enrichment_notified: set[int] = set()
        self._provider_role_lock = asyncio.Lock()
        self._provider_roles: dict[int, bool] = {}
        self._startup_catchup_done: bool = False
        self._history_catchup_task: asyncio.Task | None = None
        self._history_catchup_requested = False

        ensure_shared_dirs()
        register_commands(self)

        _LOG.info("WendyBot initialized with %d channels", len(self.whitelist_channels))

    # ------------------------------------------------------------------
    # Gateway startup and shutdown
    # ------------------------------------------------------------------

    async def setup_hook(self) -> None:
        """Pre-ready initialization: scripts, API server, background loops."""
        # Seed before the gateway can deliver new messages. The latest archive
        # ID after reconnect could already be newer than the missing messages.
        now = discord.utils.utcnow()
        for channel_id in self.whitelist_channels:
            key = _HISTORY_CHECKPOINT + str(channel_id)
            if state_manager.memory_get(key) is None:
                latest = state_manager.memory_latest_id(channel_id)
                anchor = discord.utils.snowflake_time(latest) if latest else now
                state_manager.memory_set(key, discord.utils.time_snowflake(min(anchor, now) - datetime.timedelta(days=1)))
        setup_wendy_scripts()

        try:
            from .fragment_setup import setup_fragments_dir
            setup_fragments_dir()
        except ImportError:
            _LOG.info("fragment_setup not available yet, skipping seeding")

        await self.runtime.start(prepare_route=self._ensure_task_notification_channel,
                                 report_failure=self._report_failed_wake)
        from . import discord_ssh
        await discord_ssh.install(self)
        if self.whitelist_channels:
            self.check_enrichment_schedule.start()

        self._cache_emojis_task = self.loop.create_task(self._cache_emojis())

    async def close(self) -> None:
        """Cleanup on shutdown: cancel the task runner so agents are killed cleanly."""
        self.check_enrichment_schedule.cancel()
        self.runtime.paused = True
        if pairing := getattr(self.runtime.task_runner, "ssh_pairing", None):
            await pairing.close()
        if self._history_catchup_task:
            self._history_catchup_task.cancel()
            await asyncio.gather(self._history_catchup_task, return_exceptions=True)
        await self.runtime.close()
        presence_task = getattr(self, '_presence_refresh_task', None)
        if presence_task and not presence_task.done():
            presence_task.cancel()
            await asyncio.gather(presence_task, return_exceptions=True)
        await super().close()

    async def on_ready(self) -> None:
        """Publish bot ID and ensure workspace directories for every channel."""
        _LOG.info("Logged in as %s (id=%d)", self.user.name, self.user.id)
        self.runtime.identify(self.user.id)
        self._provider_roles.clear()

        # Surface the running version in the presence right away (gt-bridge style),
        # so a fresh deploy is visible even before any message triggers a refresh.
        await self._maybe_update_presence(force=True)

        from .cli import setup_channel_folder
        for cfg in self.channel_configs.values():
            folder = folder_for_config(cfg)
            beads = cfg.get("beads_enabled", False)
            ensure_channel_dirs(folder, beads_enabled=beads)
            setup_channel_folder(folder, beads_enabled=beads)

        # Run crash cleanup once, but fetch missed Discord history on every
        # READY (including a new session after a failed gateway resume).
        if not self._startup_catchup_done:
            self._startup_catchup_done = True
            await self._recover_attachment_downloads()
        self._request_history_catchup()

    async def on_resumed(self) -> None:
        """Check for archive gaps after a successful gateway resume too."""
        self._request_history_catchup()

    def _request_history_catchup(self) -> None:
        self._history_catchup_requested = True
        if not self._history_catchup_task or self._history_catchup_task.done():
            self._history_catchup_task = asyncio.create_task(self._run_history_catchup())

    async def _run_history_catchup(self) -> None:
        while self._history_catchup_requested:
            self._history_catchup_requested = False
            pending = set(self.whitelist_channels)
            for delay in (0, 15, 45):
                if delay:
                    await asyncio.sleep(delay)
                cutoff = discord.utils.time_snowflake(discord.utils.utcnow(), high=True)
                retry = set()
                for channel_id in sorted(pending):
                    try:
                        await self._fetch_missed_history(channel_id, cutoff)
                    except (discord.Forbidden, discord.NotFound) as exc:
                        _LOG.warning('History catchup unavailable for channel %s: %s', channel_id, type(exc).__name__)
                    except (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError) as exc:
                        retry.add(channel_id)
                        _LOG.warning('History catchup delayed for channel %s: %s', channel_id, type(exc).__name__)
                    except Exception:
                        _LOG.exception('History catchup failed for channel %s', channel_id)
                pending = retry
                if not pending:
                    break
            await self._startup_catchup()

    async def _fetch_missed_history(self, channel_id: int, cutoff: int) -> None:
        key = _HISTORY_CHECKPOINT + str(channel_id)
        checkpoint = state_manager.memory_get(key)
        if checkpoint is None or checkpoint >= cutoff:
            return
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        # Small overlap handles messages near the snapshot boundary. Insert
        # only missing rows and never replay commands or touch read cursors.
        after = discord.utils.snowflake_time(checkpoint) - datetime.timedelta(minutes=5)
        restored = 0
        async for message in channel.history(limit=None, after=after, before=discord.Object(id=cutoff + 1), oldest_first=True):
            if (ignores_conversation(message.content) or not has_visible_payload(message)
                    or state_manager.has_archived_message(message.id)):
                continue
            self._cache_message(message)
            restored += 1
        # Only advance after Discord returns the entire window. A partial
        # import is safe to retry even after a process restart.
        state_manager.memory_set(key, cutoff)
        _LOG.info('History catchup: channel=%s restored=%d', channel_id, restored)

    async def _recover_attachment_downloads(self) -> None:
        """Retry downloads interrupted by shutdown before opening their inbox fence."""
        for pending in state_manager.pending_attachment_downloads():
            channel_id, message_id = pending['channel_id'], pending['message_id']
            channel = self.get_channel(channel_id)
            if channel is None:
                # Keep the fence until the channel is available again.
                _LOG.warning('Cannot recover attachment %s: channel unavailable', message_id)
                continue
            try:
                message = await channel.fetch_message(message_id)
                self._cache_message(message, refresh=True)
                cfg = self.channel_configs.get(channel_id, {})
                await self._save_attachments(message, folder_for_config(cfg))
            except Exception:
                _LOG.exception('Could not recover attachments for message %s', message_id)
            # A failed download is delivered with its URLs and an explicit note.
            state_manager.finish_attachment_download(message_id)

    async def _startup_catchup(self) -> None:
        """Check established channels after history replay without consuming the inbox."""
        for cid in self.whitelist_channels:
            if self.get_channel(cid) is None:
                continue
            try:
                if self.runtime.state.get_last_seen(cid) is not None:
                    self.runtime.trigger(cid)
            except Exception:
                _LOG.exception("Cannot schedule catchup for channel %s", cid)

    async def on_message(self, message: discord.Message) -> None:
        """Route an incoming Discord message to caching, commands, or CLI generation."""
        if message.author.id == self.user.id or not message.guild:
            return

        # Guild-wide message logging (before any whitelist filtering).
        if MESSAGE_LOGGER_GUILDS and message.guild.id in MESSAGE_LOGGER_GUILDS:
            self._cache_message(message)

        if not self._channel_allowed(message):
            return

        self._ensure_thread_config(message)

        cid = message.channel.id
        channel_config = self.channel_configs.get(cid, {"name": f"mention_{cid}", "mode": "chat"})
        channel_name = folder_for_config(channel_config)

        # '-' explicitly opts out; !name commands belong to Wendy or another bot.
        # Bare punctuation and slash-prefixed text remain normal conversation.
        if ignores_conversation(message.content):
            if message.content.startswith("!") and not message.author.bot:
                ctx = await self.get_context(message)
                if ctx.valid:
                    await self.invoke(ctx)
            return

        # Forwards carry their text/files in snapshots, not content/attachments.
        if not has_visible_payload(message):
            return

        # Cache to SQLite if not already logged by guild-wide logging above.
        if not MESSAGE_LOGGER_GUILDS or message.guild.id not in MESSAGE_LOGGER_GUILDS:
            self._cache_message(message)

        if all_attachments(message):
            state_manager.begin_attachment_download(message.channel.id, message.id)
            # Cancellation keeps the durable fence for startup recovery.
            try:
                await self._save_attachments(message, channel_name)
            except Exception:
                _LOG.exception('Attachment ingestion failed for message %s', message.id)
            state_manager.finish_attachment_download(message.id)
        else:
            await self._save_attachments(message, channel_name)

        # A direct mention can open a chat-only workspace without expanding
        # the whitelist for subsequent ordinary messages.
        self.channel_configs.setdefault(cid, channel_config)
        until = self.runtime.receive(cid, message.content, message.author.display_name, author_id=message.author.id)
        if until and cid not in self._enrichment_notified:
            self._enrichment_notified.add(cid)
            asyncio.ensure_future(message.channel.send(
                f"<@{message.author.id}> Wendy's on her lunch break until {until} UTC! She'll be back soon."
            ))

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Propagate message edits to SQLite so check_messages sees fresh content."""
        if not payload.guild_id:
            return
        in_logger_guild = bool(MESSAGE_LOGGER_GUILDS and payload.guild_id in MESSAGE_LOGGER_GUILDS)
        if (not in_logger_guild and payload.channel_id not in self.whitelist_channels
                and state_manager.get_thread_parent(payload.channel_id) not in self.whitelist_channels):
            return
        if "content" not in payload.data and "attachments" not in payload.data:
            return
        try:
            if 'content' in payload.data:
                state_manager.update_message_content(payload.message_id, payload.data['content'])
            if 'attachments' in payload.data:
                urls = [a['url'] for a in payload.data['attachments'] if a.get('url')]
                state_manager.update_message_attachments(payload.message_id, json.dumps(urls) if urls else None)
        except Exception as e:
            _LOG.error("Failed to update edited message %s: %s", payload.message_id, e)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        state_manager.delete_messages([payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        state_manager.delete_messages(list(payload.message_ids))

    # ------------------------------------------------------------------
    # Channel / thread helpers
    # ------------------------------------------------------------------

    def _channel_allowed(self, message: discord.Message) -> bool:
        """Return True if the message is from a whitelisted channel or mentions the bot."""
        if self.user in message.mentions:
            return True
        if message.channel.id in self.whitelist_channels:
            return True
        if isinstance(message.channel, discord.Thread):
            return message.channel.parent_id in self.whitelist_channels
        return False

    def _ensure_thread_config(self, message: discord.Message) -> None:
        """Lazily create a channel config entry for new threads."""
        if message.channel.id in self.channel_configs:
            return
        thread_config = self._resolve_thread_config(message)
        if thread_config:
            self.channel_configs[message.channel.id] = thread_config
            self._setup_thread_directory(thread_config)

    @staticmethod
    def _resolve_mentions(message: discord.Message) -> str:
        """Replace <@USER_ID> mention tokens with @display_name (id) in message content."""
        content = message.content
        for member in message.mentions:
            display = member.display_name
            replacement = f"@{display} (id:{member.id})"
            content = content.replace(f"<@{member.id}>", replacement)
            content = content.replace(f"<@!{member.id}>", replacement)
        return content

    def _cache_message(self, message: discord.Message, *, refresh: bool = False) -> None:
        """Persist a Discord message to SQLite for later retrieval by check_messages."""
        attachments = all_attachments(message)
        attachment_urls = json.dumps([a.url for a in attachments]) if attachments else None
        reply_to_id = (
            message.reference.message_id
            if message.reference and message.reference.message_id else None
        )

        state_manager.insert_message(
            message_id=message.id,
            channel_id=message.channel.id,
            guild_id=message.guild.id if message.guild else None,
            author_id=message.author.id,
            author_nickname=message.author.display_name,
            is_bot=message.author.bot,
            content=render_forwarded_content(message, self._resolve_mentions(message)),
            timestamp=int(message.created_at.timestamp()),
            attachment_urls=attachment_urls,
            reply_to_id=reply_to_id,
            is_webhook=bool(message.webhook_id),
            refresh=refresh,
        )

    async def _save_attachments(self, message: discord.Message, channel_name: str) -> list[str]:
        """Download message attachments to the channel's attachments directory.

        Includes attachments carried by forwarded-message snapshots, indexed
        after the message's own so ``find_attachments_for_message`` sees them.
        Returns a list of saved file paths. Retries existence checks to handle
        filesystem flush delays on network mounts.
        """
        attachments = all_attachments(message)
        if not attachments:
            return []

        att_dir = attachments_dir(channel_name)
        att_dir.mkdir(parents=True, exist_ok=True)
        saved: list[str] = []

        for i, attachment in enumerate(attachments):
            try:
                filepath = att_dir / f"msg_{message.id}_{i}_{attachment.filename}"
                data = await asyncio.wait_for(attachment.read(), timeout=60)
                filepath.write_bytes(data)
                saved.append(str(filepath))
                _LOG.info("Saved attachment: %s (%d bytes)", filepath, len(data))
            except Exception as e:
                _LOG.error("Failed to save attachment %s: %s", attachment.filename, e)

        for path_str in saved:
            p = Path(path_str)
            for _ in range(3):
                if p.exists():
                    break
                await asyncio.sleep(0.1)

        return saved

    def _resolve_thread_config(self, message: discord.Message) -> dict | None:
        """Build a channel config dict for a thread, inheriting from its parent.

        Returns ``None`` if the message is not in a thread or the parent channel
        is not whitelisted.
        """
        if not isinstance(message.channel, discord.Thread):
            return None

        parent_config = self.channel_configs.get(message.channel.parent_id)
        if not parent_config:
            return None

        parent_folder = folder_for_config(parent_config)
        thread_id = message.channel.id
        folder_name = f"{parent_folder}_t_{thread_id}"
        thread_name = message.channel.name or "unknown-thread"

        config = {
            "id": str(thread_id),
            "name": thread_name,
            "mode": parent_config.get("mode", "chat"),
            "model": parent_config.get("model"),
            "beads_enabled": parent_config.get("beads_enabled", False),
            "_folder": folder_name,
            "_is_thread": True,
            "_parent_folder": parent_folder,
            "_parent_channel_id": message.channel.parent_id,
            "_thread_name": thread_name,
        }

        state_manager.register_thread(thread_id, message.channel.parent_id, folder_name, thread_name)
        _LOG.info("Resolved thread config: thread=%d parent=%d folder=%s",
                   thread_id, message.channel.parent_id, folder_name)
        return config

    def _setup_thread_directory(self, thread_config: dict) -> None:
        """Create workspace dirs for a thread, copying the parent CLAUDE.md if new."""
        from .paths import channel_dir

        folder_name = thread_config["_folder"]
        thread_dir = channel_dir(folder_name)
        is_new = not thread_dir.exists()

        ensure_channel_dirs(folder_name, beads_enabled=thread_config.get("beads_enabled", False))

        if is_new:
            parent_md = claude_md_path(thread_config["_parent_folder"])
            thread_md = claude_md_path(folder_name)
            if parent_md.exists() and not thread_md.exists():
                shutil.copy2(parent_md, thread_md)

    # ------------------------------------------------------------------
    # Discord presentation
    # ------------------------------------------------------------------

    def _route(self, cid: int):
        return self.get_channel(cid) or self._notification_routes.get(cid)

    def _outbound(self, cid: int):
        channel = self._route(cid)
        return DiscordChannel(channel, cid, self.runtime.state) if channel and not getattr(channel, "archived", False) else None

    def _turn_hooks(self, cid: int) -> dict:
        presence_task = getattr(self, "_presence_refresh_task", None)
        if presence_task is None or presence_task.done():
            self._presence_refresh_task = asyncio.create_task(self._maybe_update_presence())
        channel = self._route(cid)
        if not channel:
            return {}
        return {
            "on_provider": lambda provider: self._sync_provider_color(channel, provider),
            "on_error": lambda error: self._handle_cli_error(channel, error),
        }

    async def _maybe_update_presence(self, force: bool = False) -> None:
        """Set the bot's Discord presence to the running version (mirrors gt-bridge).

        Presence shows ``v<sha> · up <start>`` so the live commit is visible at a
        glance. Usage stats are still refreshed here (side effect) because
        ``_get_current_effort`` reads ``_cached_usage`` to throttle Opus effort.
        Throttled to once per ``_PRESENCE_INTERVAL`` unless *force* (e.g. on_ready).
        """
        if not force and time.monotonic() - self._presence_updated_at < _PRESENCE_INTERVAL:
            return
        try:
            # Keep _cached_usage fresh for the Opus effort/budget guard.
            try:
                await self._fetch_usage_stats()
            except Exception as e:
                _LOG.warning("usage refresh failed: %s", e)
            await self.change_presence(
                activity=discord.CustomActivity(name=await asyncio.to_thread(version_presence_text))
            )
            self._presence_updated_at = time.monotonic()
        except Exception as e:
            _LOG.error("Failed to update presence: %s", e)

    async def _fetch_usage_stats(self) -> tuple[str, str, str]:
        """Read cached usage data and return (week_pct_str, pace_str, resets_str).

        Reads from the usage_data.json file maintained by the TaskRunner's
        ``_check_usage`` loop.  Falls back to running get_usage.sh directly
        if the cached file is missing.

        pace = floor(elapsed_week_pct) - week_all_percent: positive means budget
        ahead of pace, negative means deficit. Updates ``_cached_usage`` on success.
        Returns ``("N/A", "N/A", "")`` on any failure.
        """
        global _cached_usage

        from .paths import WENDY_BASE
        usage_file = WENDY_BASE / "usage_data.json"

        data = None
        if usage_file.exists():
            try:
                data = json.loads(usage_file.read_text())
            except (json.JSONDecodeError, OSError):
                pass

        if data is None:
            # Fallback: try running the script directly
            proc = await asyncio.create_subprocess_exec(
                "/app/scripts/get_usage.sh",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                _LOG.error("get_usage.sh failed: %s", stderr.decode("utf-8", errors="replace").strip())
                return "N/A", "N/A", ""
            try:
                data = json.loads(stdout.decode())
            except json.JSONDecodeError:
                return "N/A", "N/A", ""

        if USAGE_BUDGET_FACTOR < 1.0:
            for key in ("week_all_percent", "week_sonnet_percent", "session_percent"):
                if key in data:
                    data[key] = min(100, int(data[key] / USAGE_BUDGET_FACTOR))
        _cached_usage = data
        week_pct = data.get("week_all_percent")
        week_resets_str = data.get("week_all_resets", "")

        week_pct_str = f"{week_pct}%" if week_pct is not None else "N/A"
        pace_str = "N/A"
        resets_str = ""

        if week_pct is not None and week_resets_str:
            try:
                resets_at = datetime.datetime.fromisoformat(
                    week_resets_str.replace("Z", "+00:00")
                )
                now = datetime.datetime.now(datetime.UTC)
                # If resets_at is in the past, the cached percentage is from a
                # previous billing week.  Project the date forward and treat
                # usage as 0% for the new week.
                week_secs = 7 * 24 * 3600
                week_rolled = False
                while resets_at <= now:
                    resets_at += datetime.timedelta(seconds=week_secs)
                    week_rolled = True
                if week_rolled:
                    week_pct = 0
                    week_pct_str = "0%"
                    _cached_usage["week_all_percent"] = 0
                secs_remaining = (resets_at - now).total_seconds()
                elapsed_pct = int((1 - secs_remaining / week_secs) * 100)
                elapsed_pct = max(0, min(100, elapsed_pct))
                surplus = elapsed_pct - week_pct
                if surplus >= 0:
                    pace_str = f"+{surplus}% surplus"
                else:
                    pace_str = f"{abs(surplus)}% deficit"
                resets_str = resets_at.strftime("%b %-d")
            except Exception as e:
                _LOG.warning("Failed to compute surplus: %s", e)

        return week_pct_str, pace_str, resets_str

    async def _sync_provider_color(self, channel, provider: str) -> None:
        """Show the conversation provider using only Wendy's cosmetic roles."""
        guild = getattr(channel, "guild", None)
        if guild is None or not guild.me:
            return
        async with self._provider_role_lock:
            member = guild.me
            # Add the selected label first, then retire the previous one.
            try:
                async with asyncio.timeout(3):
                    for family in sorted(("claude", "chatgpt"), key=lambda name: name != provider):
                        role_id = os.getenv(f"WENDY_{family.upper()}_ROLE_ID", "")
                        if not role_id.isdecimal():
                            continue
                        role = guild.get_role(int(role_id))
                        if role is None or role.managed or role.permissions.value:
                            continue
                        active = self._provider_roles.setdefault(role.id, member.get_role(role.id) is not None)
                        wanted = family == provider
                        if active != wanted:
                            update = member.add_roles if wanted else member.remove_roles
                            await update(role, reason=f"Wendy conversation provider: {provider}")
                            self._provider_roles[role.id] = wanted
            except (discord.DiscordException, OSError):
                self._provider_roles.clear()
                _LOG.warning("Failed to set Wendy's provider color", exc_info=True)

    def _handle_cli_error(
        self,
        channel: discord.TextChannel | discord.Thread,
        error: ClaudeCliError,
    ) -> None:
        """Log or report a CLI error; notify the channel on OAuth expiry."""
        error_str = str(error).lower()
        if "oauth" in error_str and "expired" in error_str:
            asyncio.ensure_future(self._send_oauth_notice(channel))
        else:
            _LOG.error("Claude CLI error: %s", error)

    async def _send_oauth_notice(self, channel: discord.TextChannel | discord.Thread) -> None:
        """Send an OAuth-expiration message to the channel, swallowing errors."""
        try:
            await channel.send(
                "my claude cli token expired - someone needs to run "
                "`docker exec -it wendy claude login` to fix me"
            )
        except Exception:
            _LOG.exception("Failed to send OAuth expiration notice")

    def _outage_notice(self, cid: int, delay: int):
        if channel := self._route(cid):
            self.loop.create_task(self._send_outage_notice(channel, delay))

    async def _send_outage_notice(
        self, channel: discord.TextChannel | discord.Thread, delay: int,
    ) -> None:
        """Tell the channel the API is down and that retries are scheduled."""
        minutes = max(1, round(delay / 60))
        unit = "minute" if minutes == 1 else "minutes"
        try:
            await channel.send(
                "anthropic's api is erroring on my end so i can't respond right now. "
                f"i'll keep retrying (next try in about {minutes} {unit}) and pick up "
                "everything in the queue once it recovers."
            )
        except Exception:
            _LOG.exception("Failed to send outage notice")

    # ------------------------------------------------------------------
    # Notification polling
    # ------------------------------------------------------------------

    async def _report_failed_wake(self, cid: int, name: str) -> bool:
        channel = self._route(cid)
        if not channel:
            return False
        try:
            await channel.send(f"My scheduled wake `{name}` hit an error. Its reminder is still in my inbox.",
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            _LOG.warning("Could not post failure notice for wake %s", name)
            return False
        return True

    @tasks.loop(minutes=1)
    async def check_enrichment_schedule(self) -> None:
        """Trigger enrichment for eligible channels when the scheduled time arrives."""
        if not ENRICHMENT_ENABLED:
            return
        now = datetime.datetime.now(datetime.UTC)
        if now.hour != ENRICHMENT_HOUR_UTC or now.minute != ENRICHMENT_MINUTE_UTC:
            return
        today = now.date()
        for channel_id, channel_config in self._enrichment_channels():
            if channel_id in self.runtime.active_jobs:
                continue
            if self._enrichment_last_run_date.get(channel_id) == today:
                continue
            channel = self.get_channel(channel_id)
            if channel:
                self._start_enrichment(channel, channel_config)

    @check_enrichment_schedule.before_loop
    async def before_check_enrichment_schedule(self) -> None:
        """Delay enrichment scheduling until the bot is connected."""
        await self.wait_until_ready()

    def _enrichment_channels(self):
        """Yield (channel_id, config) pairs for channels with enrichment_enabled."""
        for channel_id, config in self.channel_configs.items():
            if config.get("enrichment_enabled"):
                yield channel_id, config

    def _start_enrichment(
        self,
        channel: discord.TextChannel | discord.Thread,
        channel_config: dict,
        *,
        manual: bool = False,
    ) -> None:
        """Start an enrichment turn."""
        if self.runtime.paused:
            _LOG.info("Paused: skipping enrichment for channel %s", channel.id)
            return
        channel_id = channel.id
        today = datetime.datetime.now(datetime.UTC).date()

        if not manual and self._enrichment_last_run_date.get(channel_id) == today:
            return

        self._enrichment_last_run_date[channel_id] = today
        self._enrichment_notified.discard(channel_id)


        # Tell her she has 8 hours so she scopes ambitious projects
        fake_end_dt = (
            datetime.datetime.now(datetime.UTC).replace(microsecond=0)
            + datetime.timedelta(hours=8)
        )
        end_time_str = fake_end_dt.strftime("%H:%M")

        self.runtime.replace(channel_id, GenerationJob(
            is_enrichment=True,
            enrichment_end_time=end_time_str,
            enrichment_end_timestamp=time.time() + ENRICHMENT_DURATION,
        ))
        _LOG.info("Enrichment started for channel %d (manual=%s, until=%s UTC)", channel_id, manual, end_time_str)

    async def _ensure_task_notification_channel(self, channel_id: int | None) -> None:
        """Rehydrate a thread route after restart; never fall back to its parent."""
        if not channel_id:
            return
        if channel_id in self.channel_configs and self._route(channel_id):
            return
        parent_id = state_manager.get_thread_parent(channel_id)
        parent = self.channel_configs.get(parent_id)
        if not parent:
            return
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        except discord.HTTPException:
            return  # Notification stays unacknowledged and can be retried.
        if not isinstance(channel, discord.Thread):
            return
        from types import SimpleNamespace
        cfg = self._resolve_thread_config(SimpleNamespace(channel=channel))
        if cfg:
            self.channel_configs[channel_id] = cfg
            self._notification_routes[channel_id] = channel
            self._setup_thread_directory(cfg)

    async def _cache_emojis(self) -> None:
        """Write all guild emojis to a JSON file for the ``/api/emojis`` endpoint."""
        await self.wait_until_ready()
        try:
            all_emojis = [
                {
                    "name": emoji.name,
                    "id": str(emoji.id),
                    "animated": emoji.animated,
                    "usage": f"<{'a' if emoji.animated else ''}:{emoji.name}:{emoji.id}>",
                }
                for guild in self.guilds
                for emoji in guild.emojis
            ]

            from .paths import SHARED_DIR
            (SHARED_DIR / "emojis.json").write_text(json.dumps(all_emojis))
            _LOG.info("Cached %d emojis", len(all_emojis))
        except Exception as e:
            _LOG.error("Failed to cache emojis: %s", e)
