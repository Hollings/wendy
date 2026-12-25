"""Claude CLI subprocess manager.

Spawns and streams the ``claude`` CLI subprocess, manages session
resolution and forking, and writes stream/debug logs.  Wendy's
responses flow through the internal HTTP API, not stdout.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path

from . import cache_proxy, sessions, task_auth
from .config import (
    CLAUDE_CLI_IDLE_TIMEOUT,
    CLAUDE_CLI_MAX_RUNTIME,
    CLI_SUBPROCESS_UID,
    DEV_MODE,
    PROXY_PORT,
    SENSITIVE_ENV_VARS,
    resolve_model,
)
from .conversation_clients import Client, clients
from .installation import CONNECTORS
from .model_stream import (
    ClaudeCliError,
    _stream_cli_output,
    is_transient_api_failure,
    rejected_quota_reset,
    save_debug_log,
    trim_stream_log,
    usage_limited,
)
from .paths import (
    WENDY_BASE,
    beads_dir,
    channel_dir,
    current_session_file,
    ensure_channel_dirs,
    ensure_shared_dirs,
    folder_for_config,
    journal_dir,
    session_dir,
)
from .prompt import turn_prompt

_LOG = logging.getLogger(__name__)


def find_cli_path() -> str:
    """Find the claude CLI executable."""
    cli_path = os.getenv("CLAUDE_CLI_PATH")
    if cli_path and Path(cli_path).exists():
        return cli_path

    candidates = [
        str(Path.home() / ".local" / "bin" / "claude"),
        str(Path.home() / ".claude" / "local" / "claude"),
        shutil.which("claude"),
    ]

    for path in candidates:
        if path and Path(path).exists():
            return path

    raise ClaudeCliError("Claude CLI not found. Install it or set CLAUDE_CLI_PATH env var.")


def get_permissions_for_channel(channel_config: dict) -> tuple[str, str]:
    """Return (allowedTools, disallowedTools) strings for the CLI invocation.

    Permissions are channel-scoped: the bot can only write inside its own
    channel directory and the shared fragments directory.  In dev mode the
    write restrictions are relaxed.
    """
    channel_name = folder_for_config(channel_config)

    allowed = (
        f"Read,WebSearch,WebFetch,Bash,"
        f"Edit(//data/wendy/channels/{channel_name}/**),Write(//data/wendy/channels/{channel_name}/**),"
        f"Edit(//data/wendy/claude_fragments/people/**),Write(//data/wendy/claude_fragments/people/**),"
        f"Write(//data/wendy/tmp/**),Write(//tmp/**)"
    )
    disallowed = "Edit(//app/**),Write(//app/**),Skill,TodoWrite,TodoRead"

    if DEV_MODE:
        allowed += ",Edit(//data/wendy/dev-repo/**),Write(//data/wendy/dev-repo/**)"
        disallowed = ""

    return allowed, disallowed


def build_cli_command(
    cli_path: str,
    session_id: str,
    is_new_session: bool,
    system_prompt: str,
    channel_config: dict,
    model: str,
    fork_mode: bool = False,
    effort_args: list[str] | None = None,
    max_turns: int | None = None,
) -> list[str]:
    """Build the full ``claude`` CLI argv list.

    Handles session-id vs resume vs fork flags, model selection,
    system prompt injection, and tool permission flags.
    """
    cmd = [
        cli_path,
        "-p",
        "--output-format", "stream-json",
        "--verbose",
        "--model", model,
        "--strict-mcp-config",
        # Without this, thinking blocks arrive with an empty `thinking` field on
        # 5-generation models and the brain feed has no thoughts to show. The
        # CLI only defaults to "summarized" in interactive mode; headless (-p)
        # leaves it at the API default of "omitted". Costs nothing extra --
        # the model thinks and is billed the same either way, this only
        # controls whether a readable summary comes back with it.
        "--thinking-display", "summarized",
    ]
    if effort_args:
        cmd.extend(effort_args)

    if fork_mode:
        cmd.extend(["--resume", session_id, "--fork-session"])
    elif is_new_session:
        cmd.extend(["--session-id", session_id])
    else:
        cmd.extend(["--resume", session_id])

    if max_turns is not None:
        cmd.extend(["--max-turns", str(max_turns)])

    if system_prompt:
        cmd.extend(["--append-system-prompt", system_prompt])

    allowed_tools, disallowed_tools = get_permissions_for_channel(channel_config)
    cmd.extend(["--allowedTools", allowed_tools, "--disallowedTools", disallowed_tools])

    return cmd


def timed_prompt(prompt: str, token: str, max_runtime: int) -> str:
    """Refresh timing on every submission, including reused controller processes."""
    scope = task_auth.lookup(token)
    if scope is not None:
        scope["turn_clock"] = (time.monotonic(), max_runtime)
    deadline = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(time.time() + max_runtime))
    return f"[Turn deadline: {deadline}]\n{prompt}"


def setup_channel_folder(channel_name: str, beads_enabled: bool = False) -> None:
    """Create channel workspace and sync Claude Code settings from the app config."""
    ensure_channel_dirs(channel_name, beads_enabled=beads_enabled)
    chan_dir = channel_dir(channel_name)

    claude_settings_src = Path("/app/config/claude_settings.json")
    claude_dir = chan_dir / ".claude"
    claude_dir.mkdir(exist_ok=True)
    settings_dest = claude_dir / "settings.json"
    if claude_settings_src.exists():
        if not settings_dest.exists() or settings_dest.stat().st_mtime < claude_settings_src.stat().st_mtime:
            shutil.copy2(claude_settings_src, settings_dest)


def _sync_scripts(src_dir: Path, dest_dir: Path, pattern: str, *, make_executable: bool = False) -> None:
    """Copy scripts from *src_dir* to *dest_dir* when the source is newer."""
    for script in src_dir.glob(pattern):
        if not script.is_file():  # skip stray dirs like bin/__pycache__/
            continue
        dest = dest_dir / script.name
        if script.name == 'bd' or not dest.exists() or dest.stat().st_mtime < script.stat().st_mtime:
            # npm exposes commands as symlinks. Replace the public link itself,
            # never follow it and overwrite the controller's real BD backend.
            if dest.is_symlink():
                dest.unlink()
            shutil.copy2(script, dest)
            if make_executable:
                dest.chmod(0o755)


def setup_wendy_scripts() -> None:
    """Sync helper scripts to the data volume and ensure shared dirs exist."""
    scripts_src = Path("/app/scripts")
    if scripts_src.exists():
        _sync_scripts(scripts_src, WENDY_BASE, "*.sh", make_executable=True)
        _sync_scripts(scripts_src, WENDY_BASE, "*.py")

    # Install CLI helper scripts (msg, react) to PATH
    bin_src = Path("/app/bin")
    if bin_src.exists():
        _sync_scripts(bin_src, Path("/usr/local/bin"), "*", make_executable=True)

    ensure_shared_dirs()

    secrets_dir = WENDY_BASE / "secrets"
    secrets_dir.mkdir(exist_ok=True, mode=0o700)


def get_recent_cli_error() -> str | None:
    """Parse the most recent Claude CLI debug log for a human-readable error.

    Checks for known patterns (OAuth expiry, authentication errors) first,
    then falls back to the last ``[ERROR]`` line in the file.  Returns
    ``None`` if no debug files exist or no error is found.
    """
    debug_dir = Path.home() / ".claude" / "debug"
    if not debug_dir.exists():
        return None
    try:
        debug_files = sorted(debug_dir.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not debug_files:
            return None

        content = debug_files[0].read_text(errors="replace")

        if "OAuth token has expired" in content:
            return "OAuth token has expired"
        if "authentication_error" in content:
            import re
            match = re.search(r'"message":\s*"([^"]+)"', content)
            return match.group(1) if match else "authentication error"

        for line in reversed(content.strip().split("\n")[-20:]):
            if "[ERROR]" in line:
                if "Error:" in line:
                    return line.split("Error:", 1)[-1].strip()[:200]
                return line.split("[ERROR]", 1)[-1].strip()[:200]

    except Exception as e:
        _LOG.warning("Failed to read CLI debug files: %s", e)
    return None


def extract_forked_session_id(events: list[dict], session_cwd_folder: str) -> str | None:
    """Extract the forked session ID from stream-json events.

    Checks (in priority order): ``result`` events, ``system`` events,
    then falls back to the ``sessions-index.json`` file on disk.
    """
    for event in reversed(events):
        if event.get("type") == "result" and event.get("session_id"):
            return event["session_id"]
    for event in events:
        if event.get("type") == "system" and event.get("session_id"):
            return event["session_id"]

    try:
        index_path = session_dir(session_cwd_folder) / "sessions-index.json"
        if index_path.exists():
            index = json.loads(index_path.read_text())
            entries = index.get("entries", [])
            if entries:
                entries.sort(key=lambda e: e.get("modified", ""), reverse=True)
                return entries[0].get("sessionId")
    except Exception as e:
        _LOG.warning("Failed to read sessions-index.json: %s", e)

    return None


def _write_current_session_file(channel_name: str, session_id: str) -> None:
    """Atomically write *session_id* to the channel's current-session file.

    Used by the beads orchestrator to know which session to fork from.
    Writes to a temp file first, then renames for atomicity.
    """
    cs_file = current_session_file(channel_name)
    try:
        temp_file = cs_file.with_suffix(".tmp")
        temp_file.write_text(session_id)
        temp_file.replace(cs_file)
    except Exception as e:
        _LOG.warning("Failed to write current session file: %s", e)


def _resolve_session(
    channel_id: int,
    channel_config: dict,
    session_cwd_folder: str,
    force_new_session: bool,
) -> tuple[str, bool, bool]:
    """Determine the session ID and whether to create/resume/fork.

    Returns:
        (session_id, is_new_session, fork_mode)
    """
    is_thread = channel_config.get("_is_thread", False)
    parent_folder = channel_config.get("_parent_folder")

    session_info = sessions.get_session(channel_id)

    channel_changed = (
        session_info is not None
        and session_info.folder != session_cwd_folder
    )
    if channel_changed:
        _LOG.warning(
            "Channel folder changed for %d: %s -> %s",
            channel_id, session_info.folder, session_cwd_folder,
        )

    is_new_session = session_info is None or force_new_session or channel_changed

    # If session exists in DB but JSONL is missing on disk (e.g. after !clear),
    # treat as new so we use --session-id instead of --resume.
    if not is_new_session and session_info:
        sess_file = session_dir(session_cwd_folder) / f"{session_info.session_id}.jsonl"
        if not sess_file.exists():
            _LOG.info("Session %s has no JSONL on disk, treating as new", session_info.session_id[:8])
            is_new_session = True

    # For new thread sessions, try to fork from parent.
    fork_mode = False
    session_id = ""
    if is_new_session and is_thread and parent_folder:
        parent_channel_id = int(channel_config.get("_parent_channel_id", 0))
        parent_session = sessions.get_session(parent_channel_id)
        if parent_session:
            parent_sess_file = session_dir(session_cwd_folder) / f"{parent_session.session_id}.jsonl"
            if parent_sess_file.exists():
                session_id = parent_session.session_id
                fork_mode = True
                _LOG.info(
                    "Thread fork: --resume %s --fork-session from parent %s",
                    session_id[:8], parent_folder,
                )

    if is_new_session and not fork_mode:
        session_id = sessions.create_session(channel_id, session_cwd_folder)
    elif not is_new_session:
        session_id = session_info.session_id

    return session_id, is_new_session, fork_mode


def _build_cli_env(
    channel_name: str,
    channel_id: int,
    beads_enabled: bool,
    enrichment: bool = False,
    beads_folder: str | None = None,
) -> dict[str, str]:
    """Build the environment dict for the CLI subprocess.

    Strips sensitive variables, optionally sets BEADS_DIR, and points
    HOME at the wendy user when running with privilege separation.
    ``beads_folder`` overrides which channel's .beads BEADS_DIR points at
    (threads use their parent channel's queue).
    """
    hidden = SENSITIVE_ENV_VARS.union({"WENDY_INSTALLATION_FILE"})
    for spec in CONNECTORS.values():
        hidden.update(spec.environment, (spec.store,))
    cli_env = {k: v for k, v in os.environ.items() if k not in hidden}
    if beads_enabled:
        cli_env["BEADS_DIR"] = str(beads_dir(beads_folder or channel_name))
    # Channel context for helper scripts (msg, react)
    cli_env["WENDY_CHANNEL_ID"] = str(channel_id)
    cli_env["WENDY_PROXY_PORT"] = str(PROXY_PORT)
    if enrichment:
        # Lets hooks skip checks that conflict with lunch mode (the unread
        # stop hook would demand `msgs`, which the API 403s during lunch).
        cli_env["WENDY_ENRICHMENT"] = "1"
    # Pass auth and sync tokens explicitly so the CLI can authenticate even though
    # they're stripped from the general env (to keep them out of `env` output).
    if oauth_token := os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        cli_env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
    if sync_key := os.environ.get("CLAUDE_SYNC_KEY"):
        cli_env["CLAUDE_SYNC_KEY"] = sync_key
    # Point HOME at the wendy user's home directory for CLI isolation
    if CLI_SUBPROCESS_UID is not None:
        cli_env["HOME"] = "/home/wendy"
    return cli_env


def _is_session_resume_error(cmd: list[str], error_text: str) -> bool:
    """Return True if the CLI failure looks like a stale/missing session."""
    if "--resume" not in cmd:
        return False
    lower = error_text.lower()
    return "session" in lower or "no conversation found" in lower


async def run_cli(
    channel_id: int,
    channel_config: dict,
    system_prompt: str,
    model_override: str | None = None,
    force_new_session: bool = False,
    effort_args: list[str] | None = None,
    nudge_override: str | None = None,
    timeout_override: int | None = None,
    max_turns: int | None = None,
    enrichment: bool = False,
) -> None:
    """Spawn the Claude CLI subprocess and stream its output.

    This is the main entry point for running the Claude CLI.  Wendy's
    user-visible responses are sent through the internal HTTP API; stdout
    is consumed only for session tracking and debug logging.

    On a session-resume failure the call retries once with a fresh session.
    """
    cli_path = find_cli_path()
    channel_name = folder_for_config(channel_config)
    beads_enabled = channel_config.get("beads_enabled", False)

    is_thread = channel_config.get("_is_thread", False)
    parent_folder = channel_config.get("_parent_folder")
    thread_name = channel_config.get("_thread_name")

    # For threads, sessions live in the parent's project directory.
    session_cwd_folder = parent_folder if (is_thread and parent_folder) else channel_name

    # Beads are per-CHANNEL, never per-thread: the task runner only polls
    # configured channels, so a thread must point BEADS_DIR (and the fork
    # pointer) at its parent's queue or its tasks would sit in an
    # uninitialized .beads/ nobody ever reads.
    beads_folder = session_cwd_folder

    session_id, is_new_session, fork_mode = _resolve_session(
        channel_id, channel_config, session_cwd_folder, force_new_session,
    )

    effective_model = resolve_model(
        model_override or channel_config.get("model"),
        allow_env_override=model_override is None,
    )

    cmd = build_cli_command(
        cli_path, session_id, is_new_session, system_prompt,
        channel_config, effective_model, fork_mode=fork_mode,
        effort_args=effort_args, max_turns=max_turns,
    )

    nudge_prompt = nudge_override
    if nudge_prompt is None:
        nudge_prompt = await turn_prompt(channel_id, channel_name, session_cwd_folder, session_id,
                                         is_thread=is_thread, thread_name=thread_name, beads_enabled=beads_enabled)

    # Ensure filesystem prerequisites.
    WENDY_BASE.mkdir(parents=True, exist_ok=True)
    if channel_config.get("_isolated"):
        # Only the tools packaged in the isolated image are on PATH. Do not
        # seed it from the original installation's settings, hooks or scripts.
        workspace = channel_dir(channel_name)
        workspace.mkdir(parents=True, exist_ok=True)
        if CLI_SUBPROCESS_UID:
            os.chown(workspace, CLI_SUBPROCESS_UID, CLI_SUBPROCESS_UID, follow_symlinks=False)
    else:
        setup_wendy_scripts()
        # Threads never get their own .beads dir -- they use the parent's queue.
        setup_channel_folder(channel_name, beads_enabled=beads_enabled and not is_thread)

    session_action = "starting new" if is_new_session else "resuming"
    _LOG.info("CLI: %s session %s for channel %d (model=%s)", session_action, session_id[:8], channel_id, effective_model)

    if beads_enabled:
        # The fork pointer tracks the most recent session in the channel's
        # workspace (thread sessions included -- they share the parent cwd, so
        # their JSONLs are forkable from the same project dir). A bead created
        # in a thread forks the thread's own context.
        _write_current_session_file(beads_folder, session_id)

    proc = None
    client = None
    healthy = False
    # Claude may emit a result for a background notification before handling
    # the submitted user turn. Reuse is opt-in until results can be correlated
    # with inputs; otherwise we revoke messaging while tools are still running.
    use_persistent = not enrichment and os.getenv('WENDY_PERSISTENT_CLIENTS', '0') != '0'
    idle_timeout = CLAUDE_CLI_IDLE_TIMEOUT
    max_runtime = timeout_override if timeout_override is not None else CLAUDE_CLI_MAX_RUNTIME
    api_token = ''
    if not use_persistent:
        # Enrichment may append to this saved session in a separate process.
        # Discard the older in-memory conversation before that happens.
        await clients.close_channel(channel_id)
    try:
        user_kwargs = {"user": CLI_SUBPROCESS_UID} if CLI_SUBPROCESS_UID else {}
        if CLI_SUBPROCESS_UID and channel_config.get("_isolated"):
            user_kwargs.update(group=CLI_SUBPROCESS_UID, extra_groups=())
        env = _build_cli_env(channel_name, channel_id, beads_enabled, enrichment=enrichment, beads_folder=beads_folder)
        # Conversation turns go through the local cache proxy so idle pings can
        # keep their prompt cache warm ({} = proxy off or down: call the API directly).
        env.update(await asyncio.to_thread(cache_proxy.cli_env, channel_id))

        async def launch():
            token = task_auth.issue(role='controller', channel_id=channel_id,
                                    queue=beads_folder, session_id=session_id, active=True)
            try:
                child = await asyncio.create_subprocess_exec(
                    *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT, limit=10 * 1024 * 1024,
                    cwd=channel_dir(session_cwd_folder), env={**env, 'WENDY_API_TOKEN': token, 'WENDY_MEMORY_JOURNAL': str(journal_dir(channel_name))},
                    start_new_session=os.name == 'posix', **user_kwargs)
            except BaseException:
                task_auth.revoke(token)
                raise
            return Client(child, token, task_auth.lookup(token), signature, session_id)

        signature_parts = []
        skip = False
        for part in cmd:
            if skip:
                skip = False
            elif part in ('--resume', '--session-id'):
                skip = True
            elif part != '--fork-session':
                signature_parts.append(part)
        # Configuration changes replace the process while preserving the session.
        settings = channel_dir(channel_name) / '.claude/settings.json'
        signature = (*signature_parts, settings.stat().st_mtime_ns if settings.exists() else 0)
        launch_start = time.monotonic()
        if use_persistent:
            cmd.extend(['--input-format', 'stream-json'])
            client, reused = await clients.acquire(channel_id, session_id, signature, launch)
            proc, api_token = client.process, client.token
            nudge_prompt = timed_prompt(nudge_prompt, api_token, max_runtime)
            envelope = {'type': 'user', 'message': {'role': 'user', 'content': nudge_prompt},
                        'session_id': client.session_id, 'parent_tool_use_id': None}
            proc.stdin.write((json.dumps(envelope) + '\n').encode())
            await proc.stdin.drain()
            _LOG.info('CLI transport ready: warm=%s setup_ms=%.1f', reused, (time.monotonic() - launch_start) * 1000)
        else:
            ephemeral = await launch()
            proc, api_token = ephemeral.process, ephemeral.token
            if not enrichment:
                nudge_prompt = timed_prompt(nudge_prompt, api_token, max_runtime)
            proc.stdin.write(nudge_prompt.encode('utf-8'))
            await proc.stdin.drain()
            proc.stdin.close()
            await proc.stdin.wait_closed()

        session_jsonl = session_dir(session_cwd_folder) / f"{session_id}.jsonl"
        events, usage = await _stream_cli_output(
            proc, channel_id, idle_timeout, max_runtime,
            session_jsonl=session_jsonl,
            controller_token=api_token,
            stop_on_result=use_persistent,
        )

        if not use_persistent:
            await proc.wait()

        result = next((event for event in reversed(events) if event.get('type') == 'result'), None)
        if use_persistent and result is None:
            raise ClaudeCliError('CLI closed before completing the turn; saved session retained')
        if proc.returncode == 0 and not events:
            _LOG.warning("CLI exited 0 but produced no events")

        # Claude can report an API failure with subtype='success' and either
        # exit code. Prefer this turn's structured error over shared debug logs.
        result_failed = result and (result.get('is_error') or result.get('subtype', 'success') != 'success')
        if result_failed or (not use_persistent and proc.returncode != 0):
            result = result if result_failed else {}
            detail = str(result.get('result') or result.get('errors') or get_recent_cli_error()
                         or result.get('subtype') or 'unknown error')
            error = ClaudeCliError(f'CLI turn failed: {detail}', overloaded=is_transient_api_failure(detail),
                                   quota_reset_at=rejected_quota_reset(events, result))
            if (not use_persistent and not force_new_session and not result.get('api_error_status')
                    and not usage_limited(error) and _is_session_resume_error(cmd, detail)):
                _LOG.warning("Session resume failed, retrying with fresh session for channel %d", channel_id)
                return await run_cli(
                    channel_id, channel_config, system_prompt,
                    model_override=model_override, force_new_session=True,
                    effort_args=effort_args,
                    nudge_override=nudge_override,
                    timeout_override=timeout_override,
                    max_turns=max_turns,
                    enrichment=enrichment,
                )
            raise error

        save_debug_log(events, channel_id)
        trim_stream_log()

        # Register the forked session for thread channels.
        if fork_mode:
            forked_id = extract_forked_session_id(events, session_cwd_folder)
            if forked_id:
                sessions.create_session(channel_id, session_cwd_folder, session_id=forked_id)
                _LOG.info("Thread fork complete: parent=%s -> forked=%s", session_id[:8], forked_id[:8])
                if beads_enabled:
                    _write_current_session_file(beads_folder, forked_id)

        if usage:
            sessions.update_stats(channel_id, usage)

        _LOG.info("CLI: completed, events_streamed=%d", len(events))
        healthy = True

    except TimeoutError as exc:
        raise ClaudeCliError(f"Timed out: {exc}") from None

    except asyncio.CancelledError:
        raise
    finally:
        if client:
            from .environment import preferences
            from .state import state
            keep_warm = False
            try:
                keep_warm = preferences(state, channel_id)['client'] == 'warm'
            except Exception:
                _LOG.exception('Cannot read client preference; discarding client for %s', channel_id)
            finally:
                await clients.release(channel_id, client, healthy=healthy, keep_warm=keep_warm)
        else:
            task_auth.revoke(api_token)
            if proc:
                from .worker_runtime import stop_process
                await stop_process(proc)
