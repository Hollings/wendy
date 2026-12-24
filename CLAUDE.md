# CLAUDE.md

## Shared runtime

Treat Discord and Colibri as transport adapters for one Wendy. Implement
conversation behavior once in `wendy/runtime.py` and `wendy/conversation.py`.
Keep SDK details in adapters and feature selection in `wendy/profiles.py`.
Exercise both adapters with `python -m pytest tests/test_shared_runtime.py`.
Use `python scripts/fleet.py` to check the running Python source on both hosts.
Keep one process per installation, with separate databases, sessions, workspace
roots, chat credentials and network boundaries. Never import Discord memory or
personal fragments into a new installation by default.

## Live production

On startup and Discord reconnect, Wendy checks configured channels for missed
messages using Discord history. Successful scans checkpoint locally in SQLite;
partial scans retry without overwriting archived messages or advancing read
cursors. Attachments retain their Discord references. Normal unread handling
runs afterward; archived messages older than the read cursor are not replayed.

Paid memory research/indexing was retired on October 23, 2026 after unbounded
quota-failure retries. The bot no longer registers its memory MCP/API or starts
export/backfill jobs. Normal deployments must not include the retired memory
Compose overlay. Both supporting containers stay stopped with restart disabled;
their volumes are retained. History search uses read-only SQLite against the
original message_history archive; see config/docs/history_queries.md. Archived
memory modules remain solely for inspecting/recovering old data and tests.

Attachment messages have a durable inbox fence while downloads run. Readers cannot consume them or advance past them until ready; startup retries interrupted downloads. Failed downloads retain their URLs and an explicit missing-download note. `msgs -n N` and `msgs --all` inspect history without consuming unread messages.

Persistent CLI process reuse is disabled (`WENDY_PERSISTENT_CLIENTS=0`). A background notification can emit its own result before the submitted conversation turn, causing the reusable transport to revoke the controller capability too early. Fresh processes still resume the same saved Claude conversation; keep reuse disabled until input/result correlation is supported.

Claude usage limits can temporarily route conversations to GPT-6 Luna through the existing ChatGPT subscription. The minimal host is `services/chatgpt-fallback/host.mjs`; it reuses OAuth and file/shell tools, with no Connectome scheduler or context manager. `wendy/provider_fallback.py` persists the reset deadline and keeps Claude sessions intact. On the next real turn after reset, Claude receives a bounded transcript of recent fallback conversation. Queued Claude workers wait during coverage; Luna cannot launch/resume them. Keep both v3 services stopped. The auth directory remains owned by the server; never overwrite it with an old local copy.

Discord runs in container `wendy` at `/srv/wendy-v2`. Colibri runs in a
local isolated Compose project configured under `~/wendy-colibri`. The two
installations share Claude subscription usage. Their chat data stays separate.
See `docs/isolated-installations.md` for the independent Colibri volumes and
login flow. The production Discord rollout and the isolated Compose rollout
must both use the same tested runtime revision.

Keep `wendy-v3` and `wendy-v3-web` stopped with restart disabled unless the user explicitly requests another v3 experiment. The public `wendy-web` remains live. Restore records are under `/srv/wendy-v2/runtime-releases/restore-v2-20261014T011251Z`. Do not replace the current database with the October 6 cutover snapshot.


This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# Wendy v2

Discord bot where each channel gets a persistent Claude CLI session. A single Python process replaces the old bot + proxy + orchestrator trio.

**GitHub:** github.com/Hollings/wendy

---

## Development Commands

```bash
# Run all tests
python3 -m pytest tests/ -v

# Run a single test file
python3 -m pytest tests/test_fragments.py -v

# Run a single test
python3 -m pytest tests/test_fragments.py::test_sticky_parsing -v

# Lint
ruff check .
ruff check --fix .
```

### Dev Container (`./dev-rebuild.sh`)

The source directory is live-mounted into the container — code changes take effect on restart without rebuilding the image.

```bash
./dev-rebuild.sh              # Restart wendy (picks up code changes instantly)
./dev-rebuild.sh web          # Restart web service
./dev-rebuild.sh all          # Restart both

./dev-rebuild.sh --build      # Full image rebuild + recreate (after Dockerfile/dep changes)
./dev-rebuild.sh --build web
./dev-rebuild.sh --build all
```

---

## Architecture: Core Request Flow

```
Incoming chat event
  → WendyBot.on_message() or Host.handle()
  → adapter archives message
  → Runtime.receive() or Runtime.trigger()     [runtime.py]
  → ConversationEngine.run()                   [conversation.py]
  → run_cli()                       [cli.py]
  → claude CLI subprocess (-p, --resume SESSION_ID, --output-format stream-json)
      ↑ stdin: nudge prompt ("you have new messages, call check_messages first")
      ↓ stdout: stream-json events (parsed but mostly ignored -- Wendy responds via API)
  → Claude uses shell helper commands that hit the internal HTTP API on localhost:8945
      msg "hello"                   → POST /api/send_message → adapter sends channel message
      react MSG_ID fire             → POST /api/send_message → bot adds reaction
      curl .../check_messages/:id   → GET  → bot returns recent messages from SQLite
```

Claude CLI runs **headless** (`-p`). Wendy's responses are never captured from stdout — she must use the `msg` command (which hits the internal API). The nudge prompt injected via stdin is the only user input Claude CLI receives each turn.

---

## Session Model

Each channel has a persistent Claude CLI session (a JSONL file under `/root/.claude/projects/...`). Sessions are tracked in SQLite (`channel_sessions` table).

- **New session**: `claude --session-id UUID` — creates a fresh JSONL
- **Resume**: `claude --resume UUID` — continues existing conversation
- **Thread fork**: `claude --resume PARENT_UUID --fork-session` — copies parent context into a new session for the thread

Session lifecycle: `sessions.py` manages create/resume/reset. `state.py` handles SQLite persistence. On `!clear`, a new UUID is created; the old one is archived in `session_history`.

---

## Prompt Assembly

Built fresh each invocation in `prompt.py:build_system_prompt()`:

1. `config/system_prompt.txt` — identity, boundaries, operating principles and specialist reference paths. `FULL_ONLY` blocks are stripped in `chat` mode.
2. Common and channel fragments, selected by frontmatter type and channel ID.
3. `TOOL_INSTRUCTIONS_TEMPLATE` — compact messaging, wake and `wenv` guide. Detailed examples live in `config/docs/conversation_tools.md`; environment semantics in `config/docs/environment.md`.
4. The `wtask` guide, only when tasks are enabled. Runtime model limits come from `wtask models` and the nudge, not a hardcoded prompt quota.
5. One static memory policy for journals and people profiles. Optional reminders ride on natural turns, never blocking Stop.
7. Thread context, then matching behavioral topic fragments.
8. Anchor fragments, always last. **Preserve the personality text in `common_10_behavior.md` (type: anchor) and the override/headless anchors when simplifying operational instructions.**

The per-turn nudge separately carries the people/topic roster, journal filenames,
task status/quota feedback and optional compaction notice. In manual delivery mode,
reading messages is optional even after compaction. `msgs` is the instructed route
for message retrieval; this is a behavioral rule, not a database access restriction.

Claude workers receive `config/agent_claude_md.txt` with the task contract and recovery
instructions. Website/game examples are loaded on demand from
`config/docs/project_templates.md`.

This repository's CLAUDE.md is a developer guide, not a section explicitly appended
by `build_system_prompt`. Existing channel CLAUDE.md files may still exist, and
thread setup copies a parent's file when creating a new thread. Audit those files
and native CLI memory loading before changing that behavior; do not delete them
or overwrite runtime fragments as part of a prompt cleanup.

---

## Fragment System (`wendy/fragments.py`)

Fragments are `.md` files in `/data/wendy/claude_fragments/` with YAML frontmatter:

| Type | Loaded when |
|------|-------------|
| `common` | Always, all channels |
| `anchor` | Always, always last in prompt |
| `channel` | When `channel` field matches current channel ID |
| `person` | When `user_ids` matches message authors, or `keywords`/`match_authors` matches |
| `topic` | Keyword match in recent messages; stays loaded for `sticky` turns after keywords stop |

**`people/` subdir**: `.md` files auto-loaded as `person` fragments. If a file has no valid frontmatter, the filename stem becomes the keyword and `match_authors: true` is set automatically. Wendy writes new person files here.

**Topic stickiness**: once a topic fragment's keywords match, it stays loaded for `TOPIC_STICKY_TURNS` (default 8) more turns. Per-topic state tracked in `.topic_state.json` in the channel dir. The `sticky` frontmatter field overrides per-fragment.

**`select` field**: arbitrary Python expression evaluated against recent messages for conditional loading.

**Seeding vs runtime**: `fragment_setup.py` copies `config/claude_fragments/` to `/data/wendy/claude_fragments/` on startup but **never overwrites** existing files. Runtime copies can differ from repository seeds. Wendy can write people profiles; the other fragments are protected. Repo updates to existing fragments won't propagate automatically. Use `scripts/sync-fragments.sh` to compare and resolve differences between repo and server, preserving runtime instructions.

---

## Internal API (`wendy/api_server.py`, port 8945)

Wendy calls this from inside the CLI subprocess. For sending messages and reactions, shell helper scripts (`bin/msg`, `bin/react`) wrap the HTTP calls -- Wendy uses those instead of raw curl. The helpers read `WENDY_CHANNEL_ID` and `WENDY_PROXY_PORT` from the subprocess environment (set by `_build_cli_env()` in `cli.py`).

| Command / Endpoint | Purpose |
|---------------------|---------|
| `msg "text"` | Send Discord message (wraps POST `/api/send_message`) |
| `react MSG_ID emoji` | Add reaction (wraps POST `/api/send_message` with actions) |
| `GET /api/check_messages/:channel_id` | Fetch recent messages from SQLite |
| `POST /api/deploy_site` | Deploy static site tarball to wendy-web |
| `POST /api/deploy_game` | Deploy Deno game server tarball |
| `POST /api/analyze_media` | Controller-only audio questions via Astra 6.3. See `services/media/README.md`. |
| `GET /api/emojis` | Search custom server emojis |

The `wendy-web` service (port 8910) hosts static sites, game containers, and the brain feed. It shares the `wendy_data` Docker volume (same SQLite DB and stream log).

The private dashboard, API and WebSocket live exclusively at
`https://brain.wendy.monster/`. Keep its host routing outside public CORS.
Use one web worker for in-memory sessions. See
`services/web/brain-ui/README.md` for the production UI mount and release steps.

---

## Bot Commands (in Discord)

| Command | Description |
|---------|-------------|
| `!clear` | Reset the current Claude session (archives old, starts fresh UUID) |
| `!resume <id>` | Resume a previous session by ID prefix |
| `!session` | Show current session ID, start time, turn count, and token usage |
| `!version` | Show the running git commit |
| `!system` | Upload the assembled system prompt as a text file (useful for debugging) |

---

## Runtime module map

| Change | Start here |
|---|---|
| Discord events, reconnects and delivery | `discord_client.py`, `platforms/discord.py` |
| Connector events, local ID mapping and delivery | `platforms/remote.py`, `platforms/archive.py` |
| Scheduling, recovery, notifications and service lifetime | `runtime.py`, `notifications.py` |
| Tool access and prompt policy | `profiles.py` |
| Discord commands and version reporting | `discord_commands.py` |
| Turn ownership, transitions, inbox rollback and send receipts | `turns.py` |
| Stable system prompt, per-turn context and compaction notices | `prompt.py` |
| Claude process launch, session selection and client reuse | `cli.py`, `conversation_clients.py` |
| Model output, overload detection and logs shared by both providers | `model_stream.py` |
| Quota routing, ChatGPT execution and handoffs | `provider_fallback.py` |
| HTTP endpoints and controller authorization | `api_server.py` |
| Message pages, read-only history, attachment presentation and acknowledgment | `inbox.py` |
| Database setup and legacy upgrades | `schema.py` |
| SQLite connections and conversation queries | `state.py` |
| Worker scheduling, task state and subprocesses | `tasks.py`, `task_store.py`, `worker_runtime.py` |

Signal the runtime through `receive` or `trigger`. Only `Runtime.replace` should publish a new owner via `launch_turn`. Retries within a turn keep the same job.
Keep transport details out of `inbox.py`. Manual reads consume a page immediately. Automatic
delivery stages a preview until the hook acknowledges it. Both remain provisional until
the turn succeeds. History queries never advance the cursor.


---

## Concurrency Model

Each runtime tracks a single active owner per channel. New arrivals during a turn
set `new_message_pending`. Once the turn settles, the runtime rechecks unread
work if new messages arrived or the cursor advanced. It stops when a successful
turn makes no progress and no new messages arrived.

**WENDY interrupt**: typing `WENDY` (all caps) cancels the current task (which kills the CLI subprocess via `CancelledError` → `proc.kill()`), inserts a synthetic system message, and starts a fresh CLI invocation on the same session. The active job dict entry is replaced *before* `task.cancel()` so the old task's `finally` doesn't restart itself.

**Synthetic messages**: notifications (task completions, webhooks) are inserted into SQLite with IDs starting at `9_000_000_000_000_000_000` so they appear in `check_messages` responses and Wendy sees them naturally.

**API outage recovery**: a turn that dies on a transient API error (529 overloaded or any 5xx, see `is_transient_api_failure` in `model_stream.py`) first walks the in-turn ladder (retry on the resolved model after 10s, once more after 60s). If that gives up, `Runtime._finish` hands the channel to `OutageRecovery` (`recovery.py`): a per-channel timer with doubling backoff (`WENDY_RECOVERY_BASE_DELAY`, default 120s, capped at `WENDY_RECOVERY_MAX_DELAY`, default 1800s) re-runs the queue once unread messages still exist. The Discord adapter posts a short notice on the first retry of an outage. A successful turn resets the backoff; a human-triggered turn cancels the armed timer but keeps the attempt count so repeated failures keep backing off. The failed turn's watermark rollback is what makes the retry re-read the queued messages.

---

## Background Tasks (`wtask` + BD)

`bin/wtask` calls the scoped `/api/tasks` endpoint. `wendy/tasks.py` schedules work,
`beads.py` wraps pinned BD 0.63.3 subprocesses, `task_store.py` owns durable attempts,
mailboxes, quotas and notifications in the existing SQLite DB, and `worker_runtime.py`
launches Claude workers or the ChatGPT project driver. One worker runs per channel
workspace by default. Restarts hold interrupted work for explicit resume.

Parallel workers are opt-in per task: `--parallel` on `wtask new`, `send` or `start`
sets `agent_tasks.parallel`. `TaskStore._blocker` lets flagged tasks share a channel
only with other flagged tasks, and a project never has two workers at once. An
unflagged task waiting for the channel holds its place (`awaits_workspace`), so
parallel work cannot starve it. `ORCHESTRATOR_CONCURRENCY` caps workers across all
channels; each project worker container may use up to 3 CPUs and 3 GB.

- `wtask new` and `send` use a project directory and a bounded history of decisions.
  `project_sessions.py` tracks the session, per-request task IDs and model preference.
  Astra handles coding by default. Choose Sol for setup and terminal work.
- General Claude tasks use `wtask start`, a shared channel workspace and a recent
  conversation excerpt. WENDY_TASK_DEFAULT_MODEL defaults to Sonnet.
- Worker models are independent of WENDY_MODEL_OVERRIDE. See `wtask models`
  for current quotas and `GET /health` for the scheduler status under `tasks`.

Worker completion requires a structured result. Only success closes BD; other
outcomes keep dependencies blocked. Notifications remain pending until consumed by
a successful Wendy turn. Read config/docs/bd_usage.md for commands and recovery.

Controller API helpers carry WENDY_API_TOKEN. Workers carry WENDY_TASK_TOKEN and may
only report/checkpoint/read/ack their own mailbox. Protected messaging/deploy/wake
endpoints reject worker and anonymous calls. These capabilities are not an OS sandbox.

---

## Hooks (`config/claude_settings.json` → copied to each channel's `.claude/settings.json`)

Active hooks:
- **PreToolUse `Task` / `Agent`**: blocked — Wendy must use `wtask` instead. Public `bd` prints a deprecation warning without executing; the controller uses `/usr/local/libexec/wendy-bd` internally (`WENDY_BD_BINARY` can override it for development).
- **PostToolUse `Bash`** (async): `log_bash_tool.sh` (logs commands to SQLite)
- **PreCompact**: `pre_compact.sh` (writes a session-scoped `.compacted_<id>` flag for the next nudge)
- **Conversation delivery**: `conversation_delivery.py` runs on UserPromptSubmit, PostToolUse, and Stop. `wenv messages manual` is the default: notices contain no contents, and Stop permits leaving messages unread. Opt-in `auto` delivers observations with acknowledgment and turn rollback. Send responses never include incoming message bodies.
- **Stop bookkeeping**: `journal_stop_check.sh` (15 turns + 3h min interval, skipped if a journal write happened within the interval), `prompt_bookkeeping.sh` (25 turns + 2h min interval).

`stop_hook_active = true` prevents infinite block loops. The Stop hooks and
counters are main-session only — they bail when `WENDY_CHANNEL_ID` is unset,
which is how beads agents (same cwd, same settings.json) are excluded.

---

## Key Paths (runtime, inside Docker)

| Path | Contents |
|------|----------|
| `/data/wendy/channels/{name}/` | Channel workspace (Wendy's files, attachments, journal) |
| `/data/wendy/claude_fragments/` | All fragment files including `people/` subdir |
| `/data/wendy/shared/wendy.db` | SQLite: `message_history`, `channel_sessions`, `notifications` |
| `/root/.claude/projects/` | Claude CLI session JSONL files |
| `/app/config/` | System prompt, hooks, settings (read-only at runtime) |
| `/data/wendy/cache_proxy.jsonl` | Cache proxy log: every proxied conversation call and every keep-warm ping |
| `/data/wendy/shared/keepwarm.json` | Runtime switch, `{"pings": false}` pauses pings (no restart) |
| `/run/wendy-cache-proxy/` | Cache proxy CA + api.anthropic.com cert (root-only keys, recreated per container start) |

---

## Server Access

`DEPLOY_HOST` is defined in `.env` (e.g. `root@100.x.x.x`). Always read it from there -- do NOT go hunting through SSH keys or `~/.ssh/config` to find the server.

See `config/docs/infrastructure.md` for architecture details.

Secrets live on the server at `/srv/secrets/wendy/` (mounted read-only, never overwritten by deploys):

| File | Contents |
|------|----------|
| `bot.env` | `DISCORD_TOKEN`, `WENDY_CHANNEL_CONFIG`, deploy tokens |
| `sites.env` | `DEPLOY_TOKEN`, `BRAIN_ACCESS_CODE` |

A local copy with actual values is in `.env` (gitignored). See `.env.example` for the template.

---

## Deployment

```bash
./deploy.sh               # Deploy bot (most common)
./deploy.sh web            # Deploy web service only
./deploy.sh all            # Deploy both
./deploy.sh --restart-only # Restart without uploading/rebuilding
./deploy.sh --logs         # Tail production logs
```

The script packs the checkout with `tar`, uploads it with `scp` (no `rsync`; it runs under Git Bash on Windows) and runs `docker compose up -d --build`. It ships the whole working tree, so check `python scripts/fleet.py` and the diff against the server first.

The upload is installed by `deploy/install-tree.sh`, which syncs the new tree over `/srv/wendy-v2` in place and prunes files the repo no longer carries. Nothing is removed wholesale: the bind-mounted `config/` keeps its inode, and the paths in `SERVER_ONLY` at the top of `deploy.sh` are never deleted or replaced. Those exist only on the server: `runtime-releases/` (restore snapshots of targeted releases), `deploy/docker-compose.override.yml`, `deploy/remote/.env` and `services/web/board_channels.json`. Add any new server-only file to that list before it is created on the server. `deploy/check-line-endings.sh` stops the deploy if a script in the checkout has CRLF line endings. Both scripts are covered by `tests/test_deploy_scripts.py`.

Each service is deployed with the compose files its running container was created from, read from the container's Compose label by `deploy/compose-files.sh`. That keeps overlays applied on the server: the SSH overlay (`deploy/remote/compose.yml`) on both services, and on `wendy-web` the brain viewer's `/srv/wendy-v3/deploy/docker-compose.brain-viewer.yml`. The script prints the files it will use and stops before changing anything if one of them is missing. The retired memory overlay is always left out. To deploy a service with a different set of files, recreate its container by hand once; later deploys follow.

After the restart, `deploy/wait-healthy.sh` polls each deployed service's `/health` for up to `DEPLOY_HEALTH_TIMEOUT` seconds (default 120; the bot needs about 20). The deploy exits non-zero if a service does not come up. These two scripts are covered by `tests/test_deploy_compose.py`.

A full build on the Pi that misses the layer cache rebuilds from the base image and picks up newer unpinned packages (Node, Playwright, Python packages outside `requirements.txt`).

Small production changes have been shipped as targeted releases instead: the replaced files are snapshotted under `/srv/wendy-v2/runtime-releases/<name>/before`, a thin image is built on `deploy-wendy:<name>-before`, and each release keeps a `manifest.json` with its rollback command.

**Fragment sync**: after deploying code, run `scripts/sync-fragments.sh` to diff repo fragments against the server's live copies and resolve conflicts interactively. Wendy edits fragments at runtime, so repo and server can diverge.

---

## Services

| Container | Port | Purpose |
|-----------|------|---------|
| `wendy` | host | Discord bot + internal API (port 8945) |
| `wendy-web` | 8910 | Static sites + game servers + brain feed |
| `wendy-game-{name}` | 8921+ | Individual game containers (spawned by wendy-web) |

---

## Local Development Setup

1. Copy `.env.example` to `.env` and fill in credentials.

2. Create the games bind mount directory (required — named volumes don't work for game mounts in Docker Desktop):
   ```bash
   mkdir -p /tmp/wendy-games-dev
   ```

3. Build the Deno game runtime image (once):
   ```bash
   docker compose -f deploy/docker-compose.dev.yml --profile build up runtime-builder
   ```

4. Start services:
   ```bash
   docker compose -f deploy/docker-compose.dev.yml up --build
   ```

5. Log in to Claude CLI inside the bot container (once):
   ```bash
   docker compose -f deploy/docker-compose.dev.yml exec wendy claude login
   ```

Note: `/tmp/wendy-games-dev` is not persistent across reboots. For a permanent dev location, edit `docker-compose.dev.yml` and change the bind mount source.

---

## Adding a Discord Channel

Edit `WENDY_CHANNEL_CONFIG` in `bot.env` on the server, then restart.

```json
[
  {"id":"123...","name":"chat","mode":"chat"},
  {"id":"456...","name":"coding","mode":"full","model":"sonnet","beads_enabled":true}
]
```

Modes: `"chat"` (limited file access) or `"full"` (full coding tools). Models: `"fable"`, `"opus"`, `"sonnet"`, `"haiku"`. `sonnet`/`haiku` pass the CLI alias through and track the latest release of that family; `fable` and `opus` are pinned to explicit IDs (see `MODEL_MAP` in `wendy/config.py`) because the CLI alias lagged a release when Opus 5.5 shipped. New models are also gated on a minimum CLI version, which is pinned in `deploy/Dockerfile`; bump both together.

A global override `WENDY_MODEL_OVERRIDE` (in `bot.env`) forces every channel to one model regardless of per-channel config — e.g. `WENDY_MODEL_OVERRIDE=fable`. Unset it to return channels to their configured models.

---

## Personal Pack

Instance-specific files (person profiles, channel-specific fragments, deployment docs) are managed separately from the repo via a tarball.

```bash
# Download personal pack from server
./scripts/pack-export.sh [user@server] [output.tar.gz]

# Upload personal pack to a (fresh) server
./scripts/pack-import.sh [pack.tar.gz] [user@server]
```

Contains: `claude_fragments/people/*.md`, `claude_fragments/<channel_id>_*.md`, `docs/deployment.md`. These are gitignored and live on the data volume.

---

## Troubleshooting

### CLI auth failing silently

The CLI uses `CLAUDE_CODE_OAUTH_TOKEN` from the env. **Do NOT use `claude login`** — it writes `.credentials.json` which takes priority over the env var and expires after ~2 days, causing silent failures. The entrypoint deletes `.credentials.json` on startup as a safeguard.

To rotate the token: update `CLAUDE_CODE_OAUTH_TOKEN` in `/srv/secrets/wendy/bot.env` on the server, then restart.

Note: `CLAUDE_CODE_OAUTH_TOKEN` is in `SENSITIVE_ENV_VARS` (stripped from the CLI subprocess env for security), then explicitly re-added by `_build_cli_env()` in `cli.py`. If the token isn't reaching the CLI, check that code path.

### Reset a session

```bash
docker exec wendy sqlite3 /data/wendy/shared/wendy.db \
  "DELETE FROM channel_sessions WHERE channel_id = 1234567890"
docker compose restart wendy
```

### Query the database

```bash
docker exec wendy sqlite3 /data/wendy/shared/wendy.db .schema
docker exec wendy sqlite3 /data/wendy/shared/wendy.db \
  "SELECT * FROM message_history ORDER BY timestamp DESC LIMIT 10"
```

### Check session transcripts

```bash
docker exec wendy ls -lt /root/.claude/projects/-data-wendy-channels-coding/ | head -10
```

---

## Volumes

| Volume | Mount | Contents |
|--------|-------|----------|
| `wendy_data` | `/data/wendy` | All persistent bot data (channels, fragments, DB, stream log) |
| `claude_config` | `/root/.claude` | Claude CLI session files |
| `wendy-sites_sites_data` | `/data/sites` | Deployed static sites |
| bind: `HOST_GAMES_DIR` | `/data/games` | Deployed game server files |

`wendy_data` is shared between `wendy` and `wendy-web` — both read/write the same SQLite DB.

---

## Environment Variables

### wendy (bot)

| Variable | Purpose | Default |
|----------|---------|---------|
| `DISCORD_TOKEN` | Discord bot token | required |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude CLI auth token (`claude setup-token`) | required |
| `WENDY_CHANNEL_CONFIG` | JSON array of channel configs | required |
| `WENDY_DB_PATH` | SQLite path | `/data/wendy/shared/wendy.db` |
| `SYSTEM_PROMPT_FILE` | System prompt path | `/app/config/system_prompt.txt` |
| `WENDY_PROXY_PORT` | Internal API port | `8945` |
| `CLAUDE_CLI_IDLE_TIMEOUT` | Kill CLI after this many seconds with no output | `600` |
| `CLAUDE_CLI_MAX_RUNTIME` | Absolute max CLI runtime (seconds) | `3600` |
| `ORCHESTRATOR_CONCURRENCY` | Max concurrent workers across all channels (also the ceiling for `--parallel` tasks) | `3` |
| `ORCHESTRATOR_POLL_INTERVAL` | Seconds between beads task polls | `30` |
| `ORCHESTRATOR_AGENT_TIMEOUT` | Max beads agent runtime (seconds) | `14400` |
| `WENDY_WEB_URL` | Internal endpoint of the wendy-web service (deploy proxy) | `http://localhost:8910` |
| `WENDY_PUBLIC_URL` | Public base URL (system prompt `{web_url}`, webhook URLs) | `https://wendy.monster` |
| `WENDY_BOT_NAME` | Bot display name (used in prompts) | `Wendy` |
| `WENDY_BOT_USER_ID` | Bot's Discord user ID (for filtering own messages) | auto-set from Discord login |
| `WENDY_DEPLOY_TOKEN` | Token for site deploys | — |
| `WENDY_GAMES_TOKEN` | Token for game deploys | falls back to `WENDY_DEPLOY_TOKEN` |
| `DEEPSEEK_API_KEY` | Optional isolated memory researcher credential | — |
| `WENDY_MEMORY_RESEARCHER` | Memory researcher: `gemini`, `deepseek`, or `claude` | `gemini` |
| `WENDY_MEMORY_DEEPSEEK_MODEL` | DeepSeek memory researcher model | `deepseek-flash` |
| `WENDY_MEMORY_DEEPSEEK_EFFORT` | DeepSeek thinking effort: `none`, `low`, `high`, `max` | `low` |
| `MESSAGE_LOGGER_GUILDS` | Guild IDs for full message archival | — |
| `WENDY_DEV_MODE` | Set to `1` to enable dev mode | — |
| `WENDY_RECOVERY_BASE_DELAY` | Seconds before the first queue retry after an API outage | `120` |
| `WENDY_RECOVERY_MAX_DELAY` | Cap on the doubling retry backoff (seconds) | `1800` |
| `WENDY_CACHE_PROXY` | `0` sends conversation turns straight to the API (no proxy, no pings) | on |
| `WENDY_CACHE_PROXY_PORT` | Loopback port of the HTTPS_PROXY front + admin endpoints (host networking) | `18945` |
| `WENDY_CACHE_PROXY_TLS_DIR` | Where the local CA and cert live | `/run/wendy-cache-proxy` |
| `WENDY_KEEPWARM` | `0` = forward only, never ping (the `keepwarm.json` switch overrides at runtime) | on |
| `WENDY_KEEPWARM_INTERVAL_MIN` | Idle minutes between pings (the cache TTL is 60) | `55` |
| `WENDY_KEEPWARM_MAX_IDLE_H` | Stop pinging after this much silence | `12` |
| `WENDY_KEEPWARM_MIN_TOKENS` | Skip conversations smaller than this | `20000` |

### wendy-web (sites + games + brain)

| Variable | Purpose | Default |
|----------|---------|---------|
| `DEPLOY_TOKEN` | Auth for site/game deploys | required |
| `GAMES_TOKEN` | Auth for game deploys | falls back to `DEPLOY_TOKEN` |
| `BRAIN_ACCESS_CODE` | Code users type to access brain feed | required |
| `WENDY_DB_PATH` | SQLite path (shared with wendy) | `/data/wendy/shared/wendy.db` |
| `SITES_DIR` | Static sites directory | `/data/sites` |
| `GAMES_DIR` | Game files directory | `/data/games` |
| `HOST_GAMES_DIR` | Host path for game volume mounts | (set in compose) |
| `BASE_PORT` | First port for game containers | `8921` |
| `MAX_GAMES` | Max simultaneous games | `20` |
| `DOCKER_NETWORK` | Network game containers join | `wendy_web` |
| `BASE_URL` | Public URL base | `https://wendy.monster` |
| `WEBHOOK_SECRET` | HMAC secret for GitHub webhooks | — |


## Prompt-cache keep-warm (`cache_proxy.py`)

Wendy's conversations run near the 1M-token window and the CLI caches them with the
1-hour TTL. The first turn after an hour of silence used to rewrite the whole ~800k
context at 2x input price; a 34.7-day replay (2026-10-21) put those rewrites at 30% of
her cost. While a channel is quiet, the proxy now replays its latest request with
`max_tokens: 0` every 55 minutes (a cache read at 0.05x input, no output, no tools),
for at most 12 hours. Simulated saving: about 22% of her total.

How it is wired: `run_cli` adds `cache_proxy.cli_env()` to each conversation turn's CLI
process: `HTTPS_PROXY=http://ch-<channel>:x@127.0.0.1:18945` plus `NODE_EXTRA_CA_CERTS`.
The front (`proxy_tunnel.py`) decrypts only api.anthropic.com tunnels, using a local CA
(`proxy_tls.py`) that only those CLI processes trust, and relays every other host
untouched, so curl/git/pip in Wendy's tools still reach the real servers. Workers and
the ChatGPT fallback stay direct. If the proxy cannot start, `cli_env()` returns `{}` and
the CLI calls the API directly.

Do not switch this to `ANTHROPIC_BASE_URL`. A custom base URL puts the CLI in gateway
mode: on 2.1.280 it reported a 200k context window for Opus 5.5 and sent a different
prompt, which would force-compact her sessions. Through HTTPS_PROXY the request is
byte-identical to a direct one (tested: same prompt, full cache hit, 1M window).

Operating it (inside the container, or on the Pi host, which shares the network):

```bash
curl -s http://127.0.0.1:18945/_keepwarm/status              # conversations, idle time, pings
curl -s -X POST "http://127.0.0.1:18945/_keepwarm/ping?key=ch-"   # ping now (key prefix)
echo '{"pings": false}' > /data/wendy/shared/keepwarm.json   # pause pings, no restart
tail -n 5 /data/wendy/cache_proxy.jsonl                       # cache_read / cache_write per call
```

A healthy ping shows `cache_write` near 0 and `cache_read` equal to the conversation's
prompt. Two misses in a row, or any error (including 429), stop pings for that
conversation until its next real turn. Pings are not in the session transcript, so
claude-sync's usage numbers do not include them; the proxy log does.

## Hook and context efficiency

`config/hooks/boundary.py` parses boundary events once and dispatches by role:
main Wendy uses conversation delivery; workers use the task mailbox. Worker
completion checks and opt-in automatic message delivery can still block Stop.
Routine memory upkeep cannot. The image analysis hook remains unchanged:
secondary analysis is encouraged for user images and trusted more for details.
Bash logging remains asynchronous.

`wendy/memory_reminders.py` tracks counters by conversation ID in a separate
non-sensitive SQLite database. After at least 25 natural turns and three hours
without a recorded write/reminder, a short optional reminder joins the next nudge.
Successful Edit/Write operations on the conversation journal or people profiles
reset its counter. Journal mtimes also recognize Bash writes; profile writes via
Bash are not currently attributed automatically. Threads use their own journal
path from WENDY_MEMORY_JOURNAL, even when Claude's cwd is the parent workspace.
Enrichment/override turns do not consume the reminder counter.

The journal nudge lists at most 12 recent filenames and a search path. Task nudges
show at most eight active tasks, bounded titles, and a historical count; full
history remains available through wtask list. No files or historical tasks are
removed. Boundary hooks log role/event/duration to stderr without payloads.
Client replacement logs distinguish process exit, session change, and prompt or
configuration change. Existing transport timings report warm reuse and first event.
