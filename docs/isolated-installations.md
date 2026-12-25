# Running Wendy in a separate Colibri space

Use one installation per trust boundary. Channels in an installation share a process,
storage and the model's filesystem permissions. For a second community, run `init`
again in a new directory and use a separate bot account. Copying an installation
directory would reuse its project ID and point at the same storage.

Run these commands from the checkout on the Docker host. They require Python 3.11+
and Docker Compose v2 with BuildKit. You do not need the production deployment,
its `.env`, or a local Node installation. Use a private directory outside the checkout.
On Windows, replace `/srv/wendy-colibri` with a path like `C:\Users\you\wendy-colibri`.

## Prepare without connecting

Replace the sample space DID and channel URI with the identifiers for a private
Colibri test channel. Repeat `--channel name=URI` for additional text channels in
that space. Each name becomes a workspace folder and must be unique.

```sh
python scripts/installation.py init /srv/wendy-colibri --name colibri-test --space did:plc:abcdefghijklmnopqrstuvwx --channel chat=at:space/did:plc:abcdefghijklmnopqrstuvwx/social.colibri.beta.channel.text/3n5rqw2pc5j2b
python scripts/installation.py check /srv/wendy-colibri
python scripts/installation.py verify /srv/wendy-colibri
```

* `init` creates a new private directory and refuses to overwrite an existing one.
  `project` holds the randomized Compose project name. `installation.json` defines
  the space and allowed channels. `credentials.json` starts empty of secrets.
* `check` validates the manifest and renders the Compose configuration silently.
  It needs the Compose CLI only.
* `verify` builds the image, creates the project's network and empty volumes if
  needed, and runs `python -m wendy --check` in a disposable container. The build
  may fetch dependencies. The check reads existing storage markers without
  claiming them and uses no credentials, chat connections or model calls.

The optional `bot_name` and `persona` fields in `installation.json` customize
the model's name, local transcript and behavior. They do not edit the account's
public profile. Use plain text, for example `"bot_name": "Pip"` and
`"persona": "Answer briefly. Ask before changing shared files."`. The defaults
are Wendy and a neutral explanation of the chat tools. No personal Discord
prompt or memory is seeded. A name change preserves history. To start over,
initialize a different project.

By default, an isolated installation gets conversation tools only. To allow
scheduled wakes, add `"features": ["wakes"]` to the manifest and run `up` again.
This enables the shared scheduler and the `wake` tool for this installation.
The scheduler waits until replay finishes. Removing the feature stops polling
and removes the API route. Stored schedules survive, so cancel unwanted wakes
before disabling the feature. Other feature names are rejected.

## Start when ready to receive and send messages

Use a dedicated Colibri bot account that has already joined the Space. Start
with an unbridged channel. Restrict the account to the channels it needs and
check that nobody has configured a Discord bridge for them. The connector
doesn't create accounts, join Spaces or change channel permissions.
See the [connector setup and protocol](../services/colibri/README.md).

Edit `credentials.json` locally. Keep this file private to the operator (mode
`0600` on Unix, restricted ACLs on Windows). Use fresh credentials for this installation.

| Field | Value |
| --- | --- |
| `COLIBRI_IDENTIFIER` | The dedicated Colibri account's handle or DID |
| `CLAUDE_CODE_OAUTH_TOKEN` | A separately provisioned Claude Code token |
| `COLIBRI_SERVICE` | Optional HTTPS origin for a custom PDS, omitted by default |

Use a separate model account if billing, quotas or provider-side identity also
need to be independent. The model token is supplied to the running container
and is visible to Docker administrators. Keep the connector volume private.

After `verify`, run `login` in an interactive terminal. The hidden prompt takes
the dedicated bot account's main password. Do not put it in a file or command
line. An app password can join and read through the AppView but cannot authorize
native Space writes. The launcher ignores any legacy `COLIBRI_PASSWORD` field.
It pipes the password to a temporary connector and keeps the renewable session
in the connector volume. A read-only Space access check must succeed first.
To renew an expired session, run `down`, then `login`, then `up`.

```sh
python scripts/installation.py login /srv/wendy-colibri
python scripts/installation.py up /srv/wendy-colibri
python scripts/installation.py ps /srv/wendy-colibri
python scripts/installation.py logs /srv/wendy-colibri
```

Look for the connected installation and channel count. In the private test channel,
send one text message and confirm that the reply appears there. The first login
starts fresh. The connector keeps cursors for subsequent reconnects. Re-run `up`
after changing the configuration, credentials or code. To stop the installation
and retain its volumes, run `python scripts/installation.py down /srv/wendy-colibri`.

### What works in the first connector

* `msgs`, `history-search`, `msg`, `msg -r` and `react` address this installation's
  local conversation IDs. Colibri downloads up to four PNG, JPEG, GIF or WebP
  images per message (5 MB each) into the installation's shared attachments
  directory by channel. Other files and failed downloads show metadata only.
  Uploads, message edits and deletions are unsupported.
* Each channel gets a fresh workspace and a resumable Claude Code session.
  This profile has no ChatGPT fallback, deployment tools, background workers,
  automatic inbox hooks or Brain viewer. Scheduled wakes are optional.
* During catch-up the host saves and acknowledges messages before launching turns.
  Replayed records are deduplicated. A connection loss interrupts an in-progress
  turn and restores its unread cursor. If a send was already in flight, inspect
  the actual channel before repeating it. The local log cannot prove that a
  remote write failed when its receipt was lost.

## What stays separate

The standalone [Compose file](../deploy/isolated/compose.yaml) has one service.
It mounts only the installation manifest read-only from the host. Each project
gets its own Docker network and three named volumes.

| Volume | Contents |
| --- | --- |
| `data` | Workspaces, local history, SQLite state, logs and scratch files |
| `sessions` | Claude CLI configuration and conversation sessions |
| `connector` | Private Colibri account state and delivery cursors |

Back up all three volumes as a set while stopped, together with the private
installation directory. Keep `project` stable during upgrades and restores.
Mismatched or partially restored volumes fail validation. A different space or
account should get a fresh installation.

The [build allowlist](../deploy/isolated/Dockerfile.dockerignore) excludes the
production prompts, personal fragments, local captures, secrets and deployment
scripts. There are no published ports, host network, Docker socket, production
services or shared volumes. Outbound networking remains available to the SDK,
model and shell. For network isolation from the Discord host and its private
services, use a separate host or VM with outbound firewall rules denying those
destinations. A Docker bridge alone cannot guarantee that boundary.

## Adding a platform

The [shared engine](../wendy/conversation.py) owns one model turn per channel,
including cancellation, retry and durable inbox settlement. Discord keeps its
native gateway and numeric IDs. A process connector implements the
[JSON Lines protocol](../services/colibri/README.md#protocol) in the language
that supports its SDK. The [subprocess adapter](../wendy/platforms/remote.py)
hands archived events to the same [runtime](../wendy/runtime.py) as Discord.
The [archive](../wendy/platforms/archive.py) maps
opaque native IDs to local integers. A channel ID and folder stay paired after
first use, even if that channel leaves the allowlist. Removing a channel stops
its subscription and preserves its history.

Use the same project lifecycle and fresh-volume rules. Register a reviewed
connector in [wendy/installation.py](../wendy/installation.py), include its
runtime files explicitly in the Dockerfile and build allowlist, then add its
credential and storage keys to the launcher and Compose service. Keep the
platform choice explicit. The manifest selects an approved connector and
channels, never an arbitrary executable, host path or environment file.
Exercise two independent projects in [the deployment tests](../tests/test_isolated_deploy.py)
before enabling credentials.

### Offline image test

Run from the checkout with Docker Desktop in Linux container mode or a Linux
Docker host. Building may download dependencies. The disposable test runs with
networking disabled and no host mounts. It replaces SDK login and the model
with test doubles and exercises the installed helpers, SDK outbox, internal
API, subprocess permissions and SQLite archive.

```sh
docker build -f deploy/isolated/Dockerfile -t wendy-isolated-check .
docker run --rm -i --network none -e WENDY_IMAGE_SMOKE=1 --entrypoint python wendy-isolated-check - < tests/isolated_image_smoke.py
```

In PowerShell, replace the second command with the following.

```powershell
Get-Content -Raw tests/isolated_image_smoke.py | docker run --rm -i --network none -e WENDY_IMAGE_SMOKE=1 --entrypoint python wendy-isolated-check -
```
