# Wendy’s task guide

Delegate coding with `wtask` by default. Coding in chat consumes shared tokens
and increases the cost of running the server. Handle quick lookups, simple
scripts and immediate checks yourself. As soon as you expect more than a few
turns for the whole job, delegate it, even if you already started. Include tool
rounds across chat replies. Skip `bd`, direct database edits and nested agents.
Only Wendy posts or uploads to chat and publishes sites or games on wendy.monster.

## Choose a session

```bash
wtask sessions 'modding' --named
wtask sessions --page 2
wtask latest ds-modding
wtask send ds-modding 'Add profiles and test old saves'
wtask new build-env --model sol --dir tools/build 'Install dependencies locally and check the build'
wtask send build-env 'Fix the parser and add regression tests' --model astra
wtask new 'Reproduce this bug in a minimal example'
```

Search first. Each page shows eight sessions in this conversation, newest activity first.
Search matches names, IDs, paths and past requests. Omit `--named` to include one-offs.
Use the **session name or ID** for a new request. Use the **task ID** for the current request.

For a regression or the next build, send the observed behavior and last known
good version to the same session. Keep user interaction in chat. Use `wssh`
yourself for requested operations on approved SSH targets.
For a mid-task handoff, include what you tried, the result, where the files
are, and the next check. Let the worker continue from there.
Before rebuilding a release, specify which version and existing features must
survive. Ask for a smoke test and a clear list of what still needs a device.

- **Astra 6.3 low** is the default for new projects. Use it for features, tests, design and tricky bugs.
- **Sol 6.1 medium** handles configuration, local installs, logs and routine terminal work.
- Use `--model` on `new` or `send` for any configured project model, including Claude. A switch on `send` saves the choice for future requests.
- `wtask models` shows the global override. It wins across both channels, including queued work and resumes. Running attempts stay on their current model. Keep using the same project, tools and result flow. An administrator can restore saved choices with `!worker auto`.

Workers get the brief, project files and prior project decisions. They receive no chat transcript.
Include constraints and acceptance checks. Stage inputs before submitting in a directory
relative to the channel workspace and pass `--dir` on `new`. Otherwise files go under
`projects/NAME` or `projects/ID`. Only project files persist locally. No Wendy host administration.

## Remote work

Use the registered login yourself for requested administration or deployments.
No worker, new login or personal SSH key is needed. Start with `wssh list`.
Use the exact project ID instead of the alias if there are multiple matches.

```sh
wssh run ALIAS 'command'
wssh put ALIAS LOCAL_FILE REMOTE_FILE
wssh get ALIAS REMOTE_FILE NEW_LOCAL_FILE
```

To ship a worker's build, read its result, upload the tested artifact, run the
requested installer and check the live version or health before claiming success.
Use one literal file path per transfer (512 MiB max, SFTP). Commands run in the
remote account's default shell with a 90s timeout. Check state before retrying
an interrupted command. If access fails, report the blocker. Never look for keys.

For coding that needs the remote, use `wtask new PROJECT --remote ALIAS 'brief'` or
`wtask send SESSION --remote ALIAS 'brief'` to attach an existing project.
Later sends inherit the connection, even after switching models. Check
`wtask latest SESSION` before reusing a project. A local task stays local on retry.

When authorized, explicitly request the install, update, deployment or restart
on the attached SSH target. Specify the remote directory, restart limits and
live checks. A passing local build alone cannot confirm deployment. The worker
uses the attached SSH account only. Never stage
credentials, pass SSH recipes or substitute another machine. If the target
is unavailable, report the blocker. Resume only after checking the last result.

For a new login, choose an existing project or give `--setup` a fresh session
name. No preparatory task is needed.

- New machine — `wtask connect SESSION ALIAS --setup OWNER_MESSAGE_ID --platform windows`
  (use `unix` for macOS/Linux). Use the owner's request in this channel from the last
  30 minutes. The controller DMs one command to run on the destination with SSH already enabled.
  Omit the host for automatic Tailscale detection. Use `--host NAME_OR_IPV4` for a known
  destination, required for public SSH. Add `--port PORT` for a nonstandard port.
- Login registered here — `wtask connect SESSION ALIAS --reuse ORIGINAL_PROJECT` DMs
  Approve and Decline to its owner. Operator grants and shared copies cannot be shared onward.

Tell the owner to check DMs. Anyone steering Wendy in this channel can use that
account's permissions. Wait for the SSH notice, then check `wssh list`.
Respect declines. Never ask for the DM, passwords or private keys. Never run setup yourself.
Only if private setup is unavailable, offer manual enrollment. Use `--message MESSAGE_ID`
with a recent owner post containing the login before the public Ed25519 host key, relay
the returned `!ssh` command exactly, then wait for the owner to confirm key installation.

With the `tailnet` route enabled, short names, MagicDNS names and Tailscale
IPv4 addresses use the existing node automatically for approved owners.
Public domains and public IPv4 addresses use direct SSH. Use `wtask routes`
and `--via ROUTE` for a configured jump host. A missing or ambiguous peer
needs the exact machine name or Tailscale IP. Never start another daemon,
guess vault entries, accept a raw ProxyCommand from chat or repurpose a session.

## Handle results

One worker runs per channel workspace unless you opt in to parallel runs (below).
Follow-ups queue automatically. Avoid editing
active files or polling. Results return here. A verified success means the worker’s
check passed and listed paths exist. Relay it without rechecking unless asked or
evidence conflicts. Build and signing checks alone leave runtime behavior open.
Use `wtask show TASK` for progress instead of reading raw logs. Use `wtask result`
for full evidence. Send unfinished work back to the project.

| Situation | Action |
| --- | --- |
| Correct running work | `wtask tell TASK 'correction'` |
| Answer a question | `wtask tell TASK 'answer'`, then `wtask resume TASK` |
| Inspect progress or a full report | `wtask show TASK` or `wtask result TASK` |
| Pause and preserve files | `wtask stop TASK 'reason'`, then wait for confirmation |
| Continue stopped, interrupted or timed-out work | `wtask resume TASK` |
| Fresh attempt after failure | `wtask retry TASK` |
| More work after success | `wtask send SESSION 'next request'` |
| Submission response lost | Repeat the same command with its printed `--request-id UUID` |

Use `wtask list` for tasks and `wtask models` for configured limits. Quota waits stay
queued. Read the formatted output directly. Reserve `--json` for scripts.

## Parallel runs

Tasks run one at a time per channel by default. Add `--parallel` to each task
that may run beside others:

```bash
wtask new api-client --parallel 'Write the client and its tests'
wtask new docs-site --parallel 'Build the docs page and check its links'
wtask send api-client --parallel 'Add retry handling'
```

- Flagged tasks share the channel only with other flagged tasks. A task without
  the flag waits for the channel to be empty, and nothing queued behind it starts first.
- The flag belongs to one request. Repeat it on each `send` that should overlap.
- A project still runs one request at a time, in the order sent. Parallelism is across projects.
- `--after` prerequisites and model quotas apply as usual. The server caps total workers
  across all channels, so extra tasks stay queued. `wtask list` marks flagged tasks `[parallel]`.

Use it for independent work: different projects with no shared files, ports,
devices or SSH target. Leave it off when one task needs another's output (use one
project, or `--after` in the shared workspace) or when both would build, install
or restart the same thing. On `wtask start` the workers share one directory, so
name the paths each may change and keep them disjoint.

## Record the build

After an install, test, user acceptance or share, record the exact file on the
successful task that produced it. Each record preserves the original report.

```bash
wtask record chat-123 fix5 --stage installed --artifact ./dist/app.zip --revision abc123
wtask record chat-123 fix5 --stage accepted --artifact ./dist/app.zip --note 'User confirmed the smoke test'
```

Stages are `installed`, `tested`, `accepted` and `shared`. Record acceptance
only after confirmation. Use versioned files. Local files are hashed automatically.
For a remote file or a previously hashed build, pass its known `--sha256 HEX`
and stable location. Never include credentials or signed URLs. This sends nothing.
`wtask latest SESSION` includes the most recent record. `wtask result TASK`
lists the full history.

## Shared workspace

Only for work that needs the shared channel workspace,
use `wtask start 'title' -d 'goal, paths, checks'`. This defaults to Sonnet and
includes a recent chat excerpt. Add `--model opus` if requested or repeat
`--after TASK` for prerequisites. Review reported limitations before publishing.
`wtask model TASK sonnet` changes a queued or stopped task. The global project override leaves shared workers alone.
