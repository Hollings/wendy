"""Discord command registration and version reporting."""
from __future__ import annotations

import asyncio
import datetime
import io
import logging
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from . import project_sessions, sessions
from .config import ENRICHMENT_ENABLED
from .paths import folder_for_config, session_dir
from .state import state as state_manager

if TYPE_CHECKING:
    from .discord_client import WendyBot

_LOG = logging.getLogger(__name__)

# Running-version presence (mirrors gt-bridge): process start time + the source
# dir whose git SHA we surface, so the Discord presence shows which commit is
# live. A deploy recreates the container, so on_ready fires fresh each time.
_START_TIME = time.time()
_SRC_DIR = str(Path(__file__).resolve().parent.parent)
# deploy.sh tars the tree WITHOUT .git, so the container can't run git — it stamps
# the SHA into this file at deploy time. We read it first, then fall back to live
# git (local dev runs from the repo).
_VERSION_FILE = Path(__file__).resolve().parent / "_version.txt"


def _git_short_sha(cwd: str) -> str | None:
    """Short git SHA of the repo at *cwd*, or None if it can't be resolved.

    A trailing ``+`` marks a dirty working tree (uncommitted edits), so the
    presence distinguishes a clean deployed commit from a hand-edited one.
    """
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                           cwd=cwd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = (r.stdout or "").strip()
    if r.returncode != 0 or not sha:
        return None
    try:
        d = subprocess.run(["git", "status", "--porcelain"],
                           cwd=cwd, capture_output=True, text=True, timeout=10)
        if d.returncode == 0 and (d.stdout or "").strip():
            sha += "+"
    except (OSError, subprocess.SubprocessError):
        pass
    return sha


def _running_sha() -> str:
    """The running commit SHA: the deploy-stamped file if present, else live git."""
    try:
        stamped = _VERSION_FILE.read_text().strip()
        if stamped:
            return stamped
    except OSError:
        pass
    return _git_short_sha(_SRC_DIR) or "unknown"


def version_presence_text() -> str:
    """Presence string ``v<sha> · up <start time>`` (sha ``unknown`` if no git)."""
    start = time.strftime("%b %d %H:%M", time.localtime(_START_TIME))
    return f"v{_running_sha()} · up {start}"


def register_commands(bot: WendyBot) -> None:
    """Register all ``!`` prefixed bot commands."""

    @bot.command(name="worker")
    async def cmd_worker(ctx: commands.Context, *, model: str = "") -> None:
        """!worker [MODEL|auto] -- project model across all channels."""
        if (not ctx.guild or ctx.author.bot or ctx.message.webhook_id or ctx.message.edited_at
                or ctx.channel.id not in bot.whitelist_channels):
            return
        runner = bot.runtime.task_runner
        if not runner or not runner.available:
            await ctx.send("Task controller unavailable. Try again when ready.")
            return
        model = model.strip().lower()
        if not model:
            current = runner.store.project_target() or 'auto (saved project choices)'
            await ctx.send(f"Project workers use **{current}** across all channels. "
                           f"Choose `!worker MODEL` with {', '.join(sorted(project_sessions.MODELS))} or auto.")
            return
        if not ctx.author.guild_permissions.administrator and not await bot.is_owner(ctx.author):
            await ctx.send("Only a server administrator or the bot owner can switch workers across channels.")
            return
        try:
            count = await runner.set_project_target(model)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        current = runner.store.project_target() or 'auto (saved project choices)'
        await ctx.send(f"Project workers across all channels now use **{current}**. "
                       f"{count} queued tasks changed. Running tasks keep their model.")

    @bot.command(name="ssh")
    async def cmd_ssh(ctx: commands.Context, *, approval: str = "") -> None:
        """!ssh -- paste Wendy's exact command to approve a project login."""
        if not ctx.guild or ctx.author.bot or ctx.message.webhook_id or ctx.message.edited_at:
            return
        if not approval:
            await ctx.send("Ask Wendy to connect your machine. Check your DMs for setup or an approval button. "
                           "Use `!ssh` here only for manual approval. Never post setup codes, passwords or private keys.")
            return
        cid = ctx.channel.id
        runner = bot.runtime.task_runner
        if cid not in bot.whitelist_channels or not runner:
            await ctx.send("SSH approval is unavailable in this channel.")
            return
        try:
            result = await runner.approve_ssh(folder_for_config(bot.channel_configs[cid]), cid,
                                              ctx.author.id, ctx.message.content.strip())
        except ValueError as exc:
            await ctx.send(str(exc), allowed_mentions=discord.AllowedMentions.none())
            return
        except Exception:
            _LOG.exception("SSH approval failed in channel %s", cid)
            await ctx.send("Couldn't finish SSH registration. Ask Wendy to check the project before retrying.")
            return
        sid, alias, key = result['session'], result['alias'], result['public_key']
        reply = f"Registered `{alias}` for Wendy here and project `{sid}`."
        if key:
            reply += (" Authorize this public key on the SSH account once, then tell me when it's ready.\n"
                      f"```\n{key}\n```")
        else:
            reply += " The project now shares the existing login."
        bot.runtime.synthetic(cid, "SSH registration",
                              f"[SSH approved by {ctx.author.id} for {sid} --remote {alias}. "
                              + ("Wait for the owner to confirm the key is installed.]" if key else
                                 f"Existing login shared. Use wssh run {sid} for requested operations.]"))
        await ctx.send(reply, allowed_mentions=discord.AllowedMentions.none())
        if not key:
            bot.runtime.trigger(cid)

    @bot.command(name="version")
    async def cmd_version(ctx: commands.Context) -> None:
        """!version -- show the running git commit."""
        sha = await asyncio.to_thread(_running_sha)
        await ctx.send(f"`{sha}`" if sha != "unknown" else "version unknown")

    @bot.command(name="system")
    async def cmd_system(ctx: commands.Context) -> None:
        """!system -- upload the assembled system prompt as a text file."""
        channel_config = bot.channel_configs.get(ctx.channel.id)
        if channel_config is None:
            await ctx.send("no config for this channel")
            return
        try:
            from .prompt import build_system_prompt
            prompt = build_system_prompt(ctx.channel.id, channel_config)
            buf = io.BytesIO(prompt.encode("utf-8"))
            await ctx.send(file=discord.File(buf, filename="system_prompt.txt"))
        except Exception as e:
            await ctx.send(f"error: {e}")

    @bot.command(name="clear")
    async def cmd_clear(ctx: commands.Context) -> None:
        """!clear -- reset the current Claude session."""
        channel_config = bot.channel_configs.get(ctx.channel.id)
        if channel_config is None:
            await ctx.send("not a configured channel")
            return
        folder = folder_for_config(channel_config)
        old_id, new_id = sessions.reset_session(ctx.channel.id, folder)
        if old_id:
            await ctx.send(f"session cleared. old: `{old_id[:8]}` new: `{new_id[:8]}`")
        else:
            await ctx.send(f"new session started: `{new_id[:8]}`")

    @bot.command(name="resume")
    async def cmd_resume(ctx: commands.Context, *, session_id_prefix: str = "") -> None:
        """!resume <session_id> -- resume a previous session by ID or prefix."""
        if not session_id_prefix:
            await ctx.send("usage: `!resume <session_id>`")
            return
        channel_config = bot.channel_configs.get(ctx.channel.id)
        if channel_config is None:
            await ctx.send("not a configured channel")
            return
        folder = folder_for_config(channel_config)
        row = state_manager.get_session_by_id(session_id_prefix)
        if not row:
            await ctx.send("session not found")
            return
        full_id = row["session_id"]
        sess_file = session_dir(folder) / f"{full_id}.jsonl"
        if not sess_file.exists():
            await ctx.send(
                f"warning: session file not found for `{full_id[:8]}`, resuming anyway"
            )
        sessions.resume_session(ctx.channel.id, full_id, folder)
        await ctx.send(f"resumed session `{full_id[:8]}`")

    @bot.command(name="lunchtime")
    async def cmd_lunchtime(ctx: commands.Context) -> None:
        """!lunchtime -- start Wendy's personal free-time session."""
        if not ENRICHMENT_ENABLED:
            await ctx.send("free-time/enrichment is disabled")
            return
        channel_config = bot.channel_configs.get(ctx.channel.id)
        if channel_config is None:
            await ctx.send("not a configured channel")
            return
        existing_job = bot.runtime.active_jobs.get(ctx.channel.id)
        if existing_job and existing_job.is_enrichment:
            await ctx.send("already on lunch break!")
            return
        bot._start_enrichment(ctx.channel, channel_config, manual=True)

    @bot.command(name="endlunch")
    async def cmd_endlunch(ctx: commands.Context) -> None:
        """!endlunch -- end Wendy's lunch break early."""
        existing_job = bot.runtime.active_jobs.get(ctx.channel.id)
        if not (existing_job and existing_job.is_enrichment):
            await ctx.send("no lunch break active")
            return
        # Cancellation ends the current break without a continuation.
        existing_job.enrichment_end_timestamp = 0.0
        bot._enrichment_notified.discard(ctx.channel.id)
        existing_job.task.cancel()
        await ctx.send("lunch break ended")

    @bot.command(name="pause")
    async def cmd_pause(ctx: commands.Context) -> None:
        """!pause -- stop routing to Claude; messages keep being logged."""
        bot.runtime.paused = True
        _LOG.info("Paused by %s in channel %s", ctx.author.display_name, ctx.channel.id)
        try:
            await bot.change_presence(
                status=discord.Status.idle,
                activity=discord.CustomActivity(name="paused"),
            )
        except Exception:
            _LOG.exception("Failed to set paused presence")
        await ctx.send(
            "paused. messages are still logged, but i won't respond. `!unpause` to wake me up."
        )

    @bot.command(name="unpause")
    async def cmd_unpause(ctx: commands.Context) -> None:
        """!unpause -- resume routing messages to Claude."""
        was_paused = bot.runtime.paused
        bot.runtime.paused = False
        _LOG.info("Unpaused by %s in channel %s", ctx.author.display_name, ctx.channel.id)
        try:
            await bot.change_presence(
                status=discord.Status.online,
                activity=discord.CustomActivity(name=await asyncio.to_thread(version_presence_text)),
            )
        except Exception:
            _LOG.exception("Failed to restore presence on unpause")
        await ctx.send("back online." if was_paused else "wasn't paused, but ok.")

    @bot.command(name="session")
    async def cmd_session(ctx: commands.Context) -> None:
        """!session -- show current session info."""
        sess = sessions.get_session(ctx.channel.id)
        if not sess:
            await ctx.send("no active session")
            return
        started = datetime.datetime.fromtimestamp(
            sess.created_at, tz=datetime.UTC
        )
        started_str = started.strftime("%Y-%m-%d %H:%M UTC")
        total_tokens = sess.total_input_tokens + sess.total_output_tokens
        total_in_with_cache = sess.total_input_tokens + sess.total_cache_read_tokens
        cache_rate = (
            f"{sess.total_cache_read_tokens / total_in_with_cache:.0%}"
            if total_in_with_cache else "n/a"
        )
        lines = [
            f"session: `{sess.session_id[:8]}`",
            f"started: {started_str}",
            f"turns: {sess.message_count}",
            f"tokens: {total_tokens:,} (cache hit: {cache_rate})",
        ]
        await ctx.send("\n".join(lines))
