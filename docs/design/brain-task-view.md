# Brain viewer redesign

[Open the offline prototype](brain-preview.html) · [Open tasks](brain-preview.png) · [Task overview](brain-task-overview.png) · [Task log](brain-task-log.png)

The example follows the December 14 coordinate check. Its task ID, duration,
worker event order and numerical findings come from the saved run. The chat,
other projects, channel usage and replay pacing are illustrative. The prototype
runs locally with no account, network or write access to Wendy.

## Reading the activity feed

Keep the current monospace typography, channel rail, compact rows, dark and
light themes, and side inspector. Change the unit of activity to the work a
reader is following.

- **Activity** opens in Summary. Keep the incoming request, the delegated task
  and Wendy’s actual Discord response together in the channel. A task occupies
  one stable row from submission to result. Keep the handoff compact during
  execution. Add the result, checks and timing once it finishes. Group routine calls for inline
  work by turn. Keep wakes, user-visible sends and actionable failures distinct.
- **Tasks** lists individual requests, including anonymous work and older
  Claude jobs. Show the question itself when a worker needs an answer. Separate
  current blockers from historical failures.
- **Sessions** groups requests by project ID, newest activity first. Show the
  model actually used on each request, including after a model switch. Support
  search by project, task, request or path. Page older results on the server.
  Leave unlinked work in Tasks. At inspection time only one of 53 stored tasks
  had a project link.

## Following open tasks

The left sidebar holds channels and recent sessions. The right sidebar shows
queued, running and waiting tasks for the selected channel across all three
views. Search filters the center feed independently. Keep each task in place
as new events arrive. Update the command, file, result or question on its row
along with elapsed time and event count. Show the question when work is blocked.

Below active work, **Finished** keeps compact rows for the last hour, newest
finish first. Include failures with a distinct marker. The open count includes
only queued, running and waiting work. Use the latest attempt's completion
time for the cutoff, including across midnight. At exactly one hour, remove
the row from this section only. Keep its history in Tasks and Sessions. A
retry returns the task to active work without leaving a duplicate below.

Select an active task to open **Events** in the same sidebar. Each entry expands to
show its command or output. Follow the latest event until the reader scrolls
up. **Latest** resumes following. Keep the log open after completion, even as
the task leaves the list. **Open tasks** or Escape returns to the list without
moving the feed. On phones, use the task count in the header to open the panel.

Finished rows and completed tasks in the feed open **Overview**. Read from
**Request** to **Activity** to **Output**. Activity links to the event log and
shows the event count and duration. Include added and removed lines only
when a task-specific diff was recorded. The save reader example uses a sample
diff. Leave this out for the coordinate check, which has no recorded diff.
Output includes the answer and files. Expand **Run details** for checks,
timing and submission retries. **Session** shows related requests.

The sample plays once on load unless reduced motion is enabled. Select
`coord-precision` during playback or press Replay to run it again. Its 14
records include four usage events and four tool calls with their results.
The first failed CLI invocation never created a task. Keep that diagnostic
in Issues. The sample associates it with the corrected submission by hand.

## Production changes I would make

1. **Expose typed task data.** Extend `TaskStore.dashboard_rows` and the web
   snapshot reader together. Include task key, origin channel, project ID/name,
   attempt ID, actual model, phase and recorded times including `ended_at`.
   Use the server's clock for the one-hour window and refresh at expiry
   even when no new events arrive. Add an authenticated
   detail read for an attempt's bounded summary, checks, remaining work,
   artifact names and history. Use the controller's verification decision.
   Do not ship the worker's private memory or full chat context in the index.
2. **Record provenance at submission.** Persist the originating turn and a
   stable submission reference. Associate task events, notifications and
   replies only through explicit IDs. A task that finishes while another
   conversation is active must stay with its original channel. Do not infer
   relationships from similar shell commands, matching text or nearby times.
3. **Retain one event store.** Build Summary, Issues and All events as views
   of the existing stream plus task records. Include worker rows in a channel
   filter through their task's origin. Pair calls and results within an attempt.
   Deduplicate live and saved records by a stable event ID or log offset. Add
   timestamps and sequence numbers to new worker events. For older logs
   preserve file order and label times as unknown.
4. **Keep the sidebar lightweight.** Include the latest safe event preview,
   event count and cursor per open attempt in the initial snapshot. Update
   matching rows from the existing event stream. Fetch bounded log pages only
   for the selected task, merging any newer events that arrived while loading.
   Refresh the snapshot on reconnect and fill gaps in the selected log by cursor.
   Keep the existing raw inspector, pause and resume, reconnect,
   authentication and keyboard behavior. Freeze task snapshots along with
   events while paused. On mobile, open details full-screen and restore the
   selected row and scroll position on return. Retain the read-only boundary.

Ship behind a viewer toggle first. Verify against a failed submission, an
interrupted attempt, a resumed question, a cross-model follow-up, an older
unlinked job, a missing log and two channels active at once. Compare the two
views for missed errors, duplicated activities and lost scroll position.
