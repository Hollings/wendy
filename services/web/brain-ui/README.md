# Wendy Brain viewer

A compact technical console for Wendy’s live execution logs and background tasks.

## Task board

The default view combines the live Brain stream with the authenticated,
read-only `/api/brain/board` index. Keep `?classic` available during rollout.
Use Summary to follow messages and task outcomes, All events for individual
operations, and Issues for failures and requests for input. Tasks lists all
requests. Sessions groups work by project ID. Unlinked work stays in Tasks.

Wakes shows the next deadlines and unhandled reminders in Active. History
shows all pending reminders and the latest 100 handled ones across enabled
channels, newest first. Select a row to see its message (up to 4,000
characters), local time, and other occurrences with the same channel and name.
Handled means Wendy acknowledged the reminder in a successful turn. Recovered
means an earlier turn failed. Neither status guarantees a Discord post.
History uses the scheduler's retained notifications. It cannot reconstruct
cancelled schedules, replacements, or missed ticks coalesced into one reminder.
The viewer never modifies schedules.

The right sidebar keeps ongoing work separate from the last hour of finishes.
It uses server time and the recorded end of the latest attempt. Selecting a
finished row opens Request → Activity → Output. Click the event count for the
log, or expand Run details to see checks and timing. Only task reports that
include nonnegative added and removed counts in `diff` show a line delta.

`task_board.py` reads SQLite in read-only mode. Configure recent incoming
messages and wakes using a server-only `board_channels.json` beside that module.
Map each enabled Discord channel ID to an array of ignored author IDs as
strings. Refresh this file when channel membership or ignore lists change.
Absent configuration disables this feature. The index uses up to 50 recent
inbox rows per enabled channel within 24 hours, bounded by the read cursor.
Commands, opt-outs, webhooks, bot messages and ignored authors are omitted.
Keep this configuration and all task data outside the static bundle.

Log pages are scoped to a task key and its attempt ID. The default tail is
256 KiB. Earlier pages use byte cursors. A ≥ count denotes a lower bound for
long logs. Large partial records and missing files may limit recovered history.
The index omits worker memory, private context and log paths. Login, logout,
origin restrictions and the read-only WebSocket are shared by both views.

## Classic viewer

The old React client authenticated with an access code, subscribed to the brain
WebSocket, decoded Claude events, paired tool calls with results, displayed
channel context usage, and filtered activity by channel or background task.
It recognized Discord messages/reactions, thought summaries, shell commands,
file reads/writes/diffs, results, notifications, errors, and turn boundaries.

Its display combined automatically collapsed turns, stacked tool calls,
truncated bodies that expanded on any click, and scrolling based on row count.
A new turn could change the meaning of an existing collapse toggle. Repeated
calls could hide older output. Live updates within a row did not reliably
follow scrolling, and the task sidebar only filtered already-received events.

## What changed

- A flat chronological timeline retains distinct calls and turn boundaries.
  Thin dividers separate turns, including when filters hide system events.
- The event log uses aligned time, source/type, content/result, and state columns.
  Shell commands are visible directly. Errors are marked in the stream.
- Event types and tools have distinct label colors and left-edge markers, with
  matching inspector accents in both themes. Failed events retain error styling.
- The detail inspector opens beside the log when selected; closing it returns
  the space to the log. It exposes session, attempt, and tool-call identifiers.
- Compact channel context usage and active tasks stay in the source rail.
  Channels with loaded events appear by default; Show all channels exposes
  historical entries. Repeated names include an ID suffix for disambiguation.
  The interface defaults to a dark theme and retains a light theme option.
- Clicking anywhere in an event row opens details; **Inspect** remains available
  for keyboard navigation. Selecting or copying text does not open the inspector.
- The inspector shows complete prose, commands, file diffs, results, and parsed
  incoming messages. The Event data tab includes the normalized event record
  and original Claude envelopes for both the call and its paired result.
- Search includes tool inputs, results, and execution identifiers. Channel/task selection and event
  type are independent, explicit filters. Errors include failed paired tools.
- Pause freezes the reading snapshot; incoming events continue buffering.
  Scrolling away from the end pauses automatically. Resume returns to live.
- The browser retains up to 1,200 parsed events. A paused snapshot and selected
  detail survive buffer trimming; this viewer is not a complete session archive.
- A task table preserves wtask phases, models, source queues, and status notes.
  Selecting a task loads its latest saved attempt as well as live activity.
- Task logs use bounded 256 KiB reads with file identity/cursor tracking.
  Old logs are tailed, partial lines wait for completion, and retries reset the
  cursor even if the replacement file is larger. Missing event timestamps are
  labeled as saved log entries rather than invented exact times.
- Reconnects preserve the existing buffer and deduplicate UUIDs. Status polling
  retains last-known data on errors. Expired authentication returns to sign-in.
- Production sessions use a host-only, Secure, HttpOnly cookie. A sign-out
  revokes the session and disconnects its open live feeds.
- Responsive channel navigation, mobile detail reading, keyboard controls,
  light/dark appearances, and explicit empty/loading/error states.

This remains a read-only viewer. It does not start tasks or send Discord messages.

## Production

Open https://brain.wendy.monster/ directly. The public homepage, deployed
sites and games stay at https://wendy.monster/. The server routes by Host
before applying the public app's CORS rules. Keep the original Host when
proxying. Fill in the Docker host address in `deploy/brain.wendy.monster.caddy`
and apply it through ctrl, with a DNS
record for the same proxy as the apex. The proxy sets the client address
used for login throttling. Keep request URLs and cookies out of access logs.

Set `BRAIN_ACCESS_CODE` in the web service secret store. Missing or blank
values disable sign-in. Run a single web process. Session hashes and login
failure counters are in memory. Sessions expire after 24 hours or on restart.
Old signed tokens and `BRAIN_SECRET` are no longer used. To revoke all
sessions, restart the web service. To rotate the passphrase, update the secret
and recreate the web service.

Deploy the matching UI and Python service together. The production Compose
mount at `/srv/wendy-v3/brain-ui` overrides the UI in the image. Publish the
built index and assets in a fresh directory under `brain-ui-releases`, update
the symlink atomically, then recreate only `web`. Check both domains, login,
the live feed and logout before retiring the previous release.

## Development

Install frontend dependencies with `npm ci`, then run `npm run dev`.
The Vite server proxies `/api/brain` and `/ws/brain` to
`http://127.0.0.1:8000`; set `BRAIN_API_URL` to change that target.

For a visual preview with fictional data, open `/replay.html` on the Vite server.
It renders the same components as production. The production build includes only
`index.html`; the replay entry is not shipped as a served route.

To exercise the real auth/API/WebSocket handlers with local fixtures, install
`services/web/requirements.txt` in a virtual environment and run, from the repo:

```sh
python services/web/brain-ui/dev/preview_server.py
```

This server binds only to 127.0.0.1:8000. Open the normal Vite root page and use
the fictional access code `preview`. Fixtures stay in `.venv/brain-preview/`;
production volumes and credentials are never used. Writing a `disconnect`
file there simulates a lost connection. Restarting the fixture server resets
its sample stream and task logs.

## Local demo with live Wendy data

From the repository root on Windows:

```powershell
.venv/Scripts/python.exe services/web/brain-ui/dev/live_demo.py
```

Open **http://127.0.0.1:5174/** and enter the local demo code **live**.
This runs Vite on 5174 and a loopback-only read API on 8001. Both ports can be
changed with `--port` and `--api-port`; use `--no-ui` to run only the API.
The regular fictional preview on 5173 can remain running independently.

Requirements: frontend dependencies, `services/web/requirements.txt`, Node.js,
OpenSSH, and access to `DEPLOY_HOST` from the repository `.env` (or environment).
The private network connection to the server must be available.

The demo sends the checkout's Brain **read functions** to an in-memory Python
process in the live `wendy-web` container over SSH. It polls every two seconds,
replays up to 1,200 recent stream frames, and tails new agent log records.
Selecting a task loads its latest saved attempt using the same bounded,
rotation-aware reader intended for production. Original session payloads,
task phases, models, and attempt IDs remain available.

The demo tests this checkout's viewer and readers with live data, independently
of the deployed web image. No remote code files are installed, production
services restarted, tasks run, or messages sent by the demo.
Production access codes and tokens are not copied. The local access code
only authenticates this read-only demo, whose token is held in memory.
Live data stays in memory; the demo does not create an event archive.

SSH failures close the local stream so the viewer shows reconnection state;
the reader reconnects automatically. Stop the launcher with **Ctrl+C** to
stop the local API, Vite child process, and SSH reader. A launcher restart
requires signing in again because its local token changes.

## Verification commands

```sh
# From services/web/brain-ui:
npm test
npm run build

# From the repo root:
python -m pytest services/web/tests/ -q
ruff check services/web/
```

The JavaScript tests cover source/attempt isolation, tool pairing, repeat
visibility, search/error filtering, history deduplication, thinking updates, and
task phases. Python tests cover metadata preservation, UTF-8/partial lines,
bounded reads, log rotation, completion, and path validation.

Browser checks should include valid/invalid sign-in; task selection and saved
logs; text search; error filters; explicit inspection; pause across new events
and reconnect; scrolling; narrow mobile widths; dark appearance; and sign-out.
