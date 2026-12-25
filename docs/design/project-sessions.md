# Wendy project sessions

Discord Wendy uses the existing task queue for persistent, private project sessions. See [the command guide](../../config/docs/bd_usage.md).

Opus 5.6 handles the conversation. Project sessions default to Astra 6.3 low for coding
and can use Sol 6.1 medium for setup. Claude Code and ChatGPT use their respective
subscriptions and the same isolated project tools. Quick scripts and small fixes can stay in chat. A project keeps
its identity while idle, with no running model, polling turns or scheduled prompts.

## Switching workers

In either Discord channel, `!worker` shows the current override and configured models.
The bot owner or a server administrator can use `!worker sonnet`, `!worker astra`
or another listed model. The setting persists across restarts. It applies to new,
queued and resumed project work across both channels. Running attempts finish on
their existing model. `!worker auto` restores saved project choices.

The task store keeps the requested model separate from the actual model used.
Switching a stopped attempt starts a new attempt with its checkpoint and a quota
slot on the new model. Chat and shared-workspace tasks keep their separate settings.

## What Wendy sees

| Command | Effect |
| --- | --- |
| `wtask new ds-modding "Add controller remapping and test old saves"` | Create a named project session and submit its first request. |
| `wtask new "Check why this build fails"` | Create an anonymous session with a short, reusable ID. |
| `wtask send ds-modding "Add per-character profiles"` | Submit another request to the existing project. |
| `wtask send s-7fa31c202d "Try the older compiler too"` | Continue an anonymous session by ID. |
| `wtask sessions "controller"` | Search names, IDs, paths and requests. Show eight per page by latest activity. |
| `wtask latest ds-modding` | Show current activity and the last completed result, labeled separately. |
| `wtask result TASK_ID` | Retrieve one full report on demand using the existing command. |

Use --named to omit one-offs and --page N to browse older projects. Both new
and send accept any registered model from `wtask models`. An explicit model selection
sticks for later requests, leaving earlier tasks and retries unchanged.
The default for new sessions is Astra. Choose by the harder part of mixed work.

Every accepted request returns a session ID, task ID and disposition. Ordinary
completion arrives through Wendy's existing task notification queue. She can
keep chatting and never needs to poll. A typical notification might read

> DS modding · task 42 · passed  
> Added controller profiles. Old saves loaded in 12 fixture tests.  
> Build available. Physical controller testing still needed.

Cap this message at roughly 600 characters. Include the outcome, relevant
verification, one artifact handle and any decision needed. Leave command logs,
file dumps and intermediate reasoning out of the chat prompt. Make checks,
artifacts and the complete report available individually. Only Opus speaks to
Discord or publishes. The worker chooses a check and the driver records its exit status, clearing
prior evidence on edits, shell commands or corrections. On success the
controller checks that reported artifact paths exist in the project. Opus
relays verified results by default. Interruptions, missing checks, failures
and unresolved work never get this endorsement. Tests cover the worker's
chosen claims. Passing them cannot guarantee the whole specification.

## How Opus decides

1. If the answer is conversational, or the work is one self-contained script
   with a quick check, do it inline. An explicit user preference takes priority.
2. For changes to an ongoing project, look for a matching session first. A
   request about DS modding should suggest that session. A message from delta
   alone should never select it. Show Opus up to three compact candidate rows
   using explicit name and ID matches in recent messages. Keep unrelated chat free
   of project history. Opus chooses, with a search command for ambiguous cases.
3. Delegate multi-file changes, build/test/debug cycles and extended
   investigations early. Use an anonymous session for a substantial one-off.
   If a quick fix expands into repeated edits or failures, give one private
   reminder at a tool boundary with the candidate session and a handoff command.
   Exclude messaging, history and worker administration from that signal.
   Never block a tool or automatically spawn a worker on a threshold.
4. On handoff, include the goal, constraints, acceptance checks and work already
   done. Copy required inputs to the project directory. Avoid forwarding
   the current blanket excerpt of up to 20 recent messages for project work.

## State and lifecycle

Add a small SQLite session table above the existing task and attempt records.
Scope names, lookups, file access and notifications to the installation and
originating conversation. Store the stable ID, optional unique name, workspace and preferred model
in project_sessions. Use project_jobs to find requests, reports, decisions,
checkpoints and activity. An anonymous project is reusable by ID.

- A **session** is the ongoing project, including its private history and files.
- A **task** is one user request and its independently reviewable outcome.
- An **attempt** is one run or recovery of that task. Keep existing retries,
  interruptions and quota accounting.

Link tasks to sessions with a nullable session ID. Reuse the request ID for
idempotent delivery. If idle, queue a task against the saved project. If busy,
queue a new feature behind the active task. Use existing `wtask tell` for a
correction to an active task or an answer to a pending question, with explicit
acknowledgment. Resume a waiting task after the answer. A request arriving as
the previous task finishes must be durably queued or acknowledged. Never
reopen a successful task to add a new feature.

Keep today's single writer per channel workspace initially. Give each named
project a distinct directory or bind it to its existing project path. Hold the
same lock when two sessions reference the same files. Record the originating
channel for each task. Never share workspaces or session history with Colibri.

## Project execution

Reuse `TaskRunner`, `TaskStore` and their durable mailbox. Use a project worker
adapter to `WorkerRuntime`. Keep the controller and worker capabilities distinct.
The chat fallback currently reads the Discord inbox and expects a messaging or
finish tool. The worker should share only the subscription request and workspace
tool code, receive a worker capability, check its own mailbox, and finish through
the structured task report. Do not expose controller tokens, chat delivery,
publishing, credential files or nested worker creation to the worker's shell.
Keep subscription credentials in the host outside the tool process.

The current ChatGPT adapter starts each turn with a fresh input array. Its
audit ID alone cannot restore context. Persist a private session record of
decisions, changed files, current tests, unresolved work and recent exchanges.
After each task save a compact checkpoint. On the next task, load that
checkpoint, the new request and a bounded tail of relevant exchanges. Let the
worker retrieve older details from its own journal and inspect the current
files for changes. Keep full logs separately. No model call is needed to
maintain idle sessions.

Keep per-provider limits independent.
Restrict the Claude block in `TaskRunner._schedule` to the Claude worker
path. If inference fails, hold the interrupted job for explicit resume and notify Wendy.
Do not silently consume Opus on the project. Preserve the existing chat
fallback policy separately.

## Rollout checks

Start with one named project and one anonymous job. Verify that a follow-up
after completion and a process restart recalls a prior decision without loading
the worker log into Opus. Test simultaneous sends, late corrections, crash
recovery, duplicate delivery, workspace conflicts, quota exhaustion and
cross-channel isolation. Verify a trivial script still runs inline.

Track chat and worker usage separately. Compare Opus requests, output tokens,
cache writes, wall time to first reply, handoff size, successful results and
user corrections. Compare like-for-like work on the same chat model before
attributing a subscription saving to routing.
