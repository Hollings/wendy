# ChatGPT conversation routing

For an optional Discord conversation trial, the installation's SQLite
`memory_export_state` key `chatgpt_astra_trial_until_v1` holds an absolute Unix
deadline in seconds. With subscription routing enabled, new default turns before
that deadline use GPT-6.3 Astra at low reasoning effort. Restarting the service
preserves the deadline. A missing, zero or expired value restores ordinary
routing on the next turn. The trial leaves the Claude quota timer, background
worker models, enrichment and isolated installations alone.

If Astra returns an error before any tool calls, the controller can hand
the turn to Claude when available. It avoids replaying a turn after a possible
tool action. Both ChatGPT routes use the same recent-context handoff.

## Claude quota fallback

The v2 controller remains primary. A confirmed Claude subscription-limit error
activates this small Responses tool loop with GPT-6.1 Sol until the reported reset.
OAuth comes from the existing server-owned ChatGPT registration. API billing has
no fallback path. No v3 bot, Chronicle, context manager, or autonomy scheduler runs.

`auth.mjs` and `tools.mjs` are dependency-free JavaScript copied from the tested
v3 authentication/tool implementations. The host uses Node's standard library;
there is no npm installation or additional service to start.

Each activation receives a bounded recent transcript and v2's assembled system
prompt. Private execution records live under `/data/wendy/chatgpt-fallback`.
Claude's original sessions and counters are not replaced. After the quota reset,
the next conversation turn tries Claude with a bounded fallback handoff.

The route triggers on explicit plan/session/weekly usage errors, not ordinary
HTTP rate limits, authentication failures, or general outages. Unknown reset
formats get a 15-minute cooldown before the next real Claude turn. Failed turns
retain the controller's normal inbox rollback. Only Claude workers pause during Claude quota exhaustion.

## Project workers

Discord Wendy delegates projects through `wtask new` and `wtask send`.
Astra 6.3 low handles coding by default. Sol 6.1 medium is available for setup
and routine terminal work. Model choice persists per session. See the
[task guide](../../config/docs/bd_usage.md).

`responses.mjs` shares subscription access between chat and workers. The
`worker.mjs` driver runs outside the disposable tools container. It passes
only project tool requests to `worker-tools.mjs`. The shell gets the
project directory without chat controls, OAuth or the host Docker socket.
Project history comes from saved outcomes and decisions, with no idle model calls.
