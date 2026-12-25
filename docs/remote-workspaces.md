# Remote access for Wendy and project workers

Wendy can use an approved login directly in its original channel for general
administration or deploying a worker-built artifact. The channel's existing
grants apply. Anyone who can steer Wendy there can influence these commands.
No separate SSH key or running worker is required.

- `wssh list` shows aliases and project IDs. Choose the ID for ambiguous names.
- `wssh run ALIAS 'command'` runs in the remote shell, noninteractively (90s,
  first 128 KiB of combined output). Check live state after a timeout.
- `wssh put ALIAS LOCAL REMOTE` and `wssh get ALIAS REMOTE NEW_LOCAL` transfer
  a single file over SFTP (512 MiB limit). Use an exact destination filename.

The localhost API checks the active controller turn, channel, current grant
and peer before launching an isolated connector. Only that connector mounts
the approved login. The CLI streams files, so the controller service never
opens caller-supplied local paths. A worker token cannot use this API.

Astra and Sol remain in their local project container. An SSH-enabled attempt
also gets one OpenSSH control socket. The connector owns the authenticated
session. The worker can use the remote account's permissions, including any
forwarding the server permits. Treat it as account access. People who can
steer a conversation can influence an attached session. A project grant
is not a per-message user permission system.

## Working with Wendy

- `wtask remotes` lists the remote aliases and project names or IDs for this
  conversation. `wtask routes` lists approved routes for registration.
- `wtask new builds --remote lab 'check the build'` starts a named session
  with an existing operator grant. `wtask send builds --remote lab 'check the build'`
  attaches an existing session. Later sends inherit the alias across model
  switches. Each attempt gets a fresh connection. Retrying a local task stays local.
- Workers use `ssh wendy-remote`, `scp` and `rsync` through Bash or Check.
  File tools and artifact paths remain local. Include the remote working
  directory and what to copy back in the brief. Remote commands can outlive
  a disconnect. Inspect checkpoints and the actual job before retrying.
- The task table and log identify the alias. The worker checks the master
  before asking the model for work. A failed connection interrupts the attempt.
  An ordinary task has no connector and no access to the SSH control volume.

## One-paste setup in Discord

Tell Wendy which OS the machine runs. Setup accepts a new name or an existing
project. A new name is reserved on successful pairing without launching a task.
She runs `wtask connect builds laptop --setup OWNER_MESSAGE_ID --platform windows`
or uses `--platform unix` for macOS and Linux. The message must come from the
owner in that channel within the past 30 minutes. The controller sends one
command directly to that person. Review the project, account permissions,
destination and channel first. Running it on the machine grants access.
Keep the DM private. Ignore it to decline.

SSH must already be enabled and reachable. The script uses the local account,
default public Ed25519 host key and port 22. Use `--port` for another port.
Omit the host to detect an authorized Tailscale peer by its local IP or short
hostname. Use `--host example.org` for public SSH, or specify the destination
and `--via ROUTE` for a configured jump. The helper does not install SSH,
open firewall ports, enable remote login or start Tailscale.

Run in Terminal without sudo or in PowerShell as the intended user. Windows
administrators need elevated PowerShell. Default Windows OpenSSH shares
`administrators_authorized_keys` across administrator accounts. Use a standard
account for a grant limited to one Windows login. Nonstandard key paths and
accounts outside the supported username format need operator configuration.

The command checks the installer digest before running it. Its ten-minute
single-use code is a bearer credential. It travels in the DM and HTTPS body,
never in a URL or a model tool response. The controller stages the key outside
the registry. It pins the host, verifies actual SSH authentication using the
same connector as the worker, then publishes the grant and wakes Wendy.
Failed verification restores the previous keys if unchanged by other writers.
If setup was interrupted check the `wendy-s-...` entry before retrying.
Bot restarts invalidate pending requests.

For another project in the same channel, `wtask connect builds laptop --reuse ORIGINAL_PROJECT`
sends the original owner private Approve and Decline buttons. Approval shares
the existing login by reference. It needs no further setup on the machine.

## Manual fallback

Use a dedicated existing session. The owner supplies `user@host[:port]` and
the contents of the server's **public** Ed25519 host key in a single message.
Never send a password or a private key. The controller reads the original
non-bot, non-webhook message from the same channel, up to 30 minutes old.

Wendy runs `wtask connect SESSION ALIAS --message MESSAGE_ID` to prepare a
copyable approval line such as `!ssh builds builder@lab as linux via tailnet a27184fc`.
The owner checks the project, login, alias and route, then sends the complete
line as a new message in the same channel. Requests expire after ten minutes,
when the original details age out, or on bot restart. Edits, webhooks, bots,
replayed history and tool calls cannot approve requests. Approval is single-use.

Discord returns the generated project public key to authorize once on the server.
Tell Wendy when it is ready. Registration alone never contacts the SSH server.
Reapproving the same details returns the same public key. A changed identity,
alias or host requires operator review or a new project.

On installations without private delivery,
`wtask connect SESSION ALIAS --reuse ORIGINAL_PROJECT` prepares another
`!ssh` line showing the original project ID. Only its original owner can
approve it. The new project references the existing key and server pin.
Wendy receives a notice to continue without requiring a second key install.
Operator grants and shared references cannot be used as sources.

Wendy chooses a route from the address in the message.

- Public domains and public IPv4 addresses use direct SSH. The registration
  pins the resolved IPv4 address and server key, independently of Tailscale.
- With peer registration enabled, short machine names, MagicDNS names ending
  in `.ts.net` and Tailscale IPv4 addresses use the existing node. Owners can
  also explicitly select `--via tailnet`. Only an exact, unique peer is accepted.
  The controller pins the peer ID and address and rechecks them at launch.
  An unknown peer or unavailable daemon never falls back to public DNS.
- If the deployment host is on a second tailnet, an operator can mark a
  named direct route with `"automatic": true` and an exact `user@IP:port`
  destination. Only hostless setup for its listed owner, channel and exact
  login selects that route. It takes precedence over managed peer lookup.
  Install an empty route directory for a direct connection without a jump.
- For a VM behind a jump host, use `--via ROUTE`. That route must authorize
  the original author ID, channel and exact login address and port. Chat
  cannot supply executable proxy commands or arbitrary credential references.

## Operator setup

Use the compose overlay `-f deploy/remote/compose.yml` for **both** bot and
web on every deployment. It enables registration and a dedicated Unix socket.
Only the two installers and the bounded prepare and finish requests under
`https://wendy.monster/api/ssh/` use that socket. Keep the bot's tools API
on loopback. Never log setup request or response bodies. Set `WENDY_REMOTE_ENROLLMENT=0` to
disable registration and use of self-service profiles. Keep the persistent
`wendy_remote_links` volume private. It holds generated project identities under
a root-only parent and separate transient attempt directories. Back it up as
credential material. No key is stored in task metadata.

Keep the policy at `/srv/secrets/wendy-remotes/policy/registry.json` outside
the source tree. Only the operator edits it. An empty policy is `{}`.
The following illustrative policy grants an existing project one login
and allows one owner to register a VM through a separate named route.

```json
{
  "workspaces": [
    {"queue":"coding","channel_id":"123","project":"s-0123456789","remote":"build","endpoint":"linux-build","network":"tailnet"}
  ],
  "routes": [
    {"queue":"coding","channel_id":"123","name":"tailnet","network":"host-tailnet","scope":"peers","owners":["456"]},
    {"queue":"coding","channel_id":"123","name":"lab","network":"host-tailnet","owners":["456"],"destinations":["builder@vm.internal:22"]}
  ]
}
```

The `scope: peers` entry is a one-time policy per channel. It uses the
running `wendy-managed-tailnet` service from `existing-tailnet.yml`.
It requires no route directory or per-machine registry edits. The node's
existing socket and state stay in place. No new daemon is started. This
does not itself grant an SSH login. Fresh identities require server authorization.

Prefer the immutable session ID. A preapproved project name can also match
a newly created project. Each target directory under
`/srv/secrets/wendy-remotes/targets/ENDPOINT/` holds an SSH `config` with a
`Host wendy-remote` entry, `identity` and `known_hosts`. Give the connector UID
1000 read access inside that directory, keep keys at mode 0600, and protect
the parent from other users. The host pin must match the effective host name
and port or HostKeyAlias. Verify it independently. Do not disable verification.

Network choices are `direct` for Docker bridge, `tailnet` for the optional
managed userspace node, or `host-tailnet` for an existing loopback SOCKS
proxy on the deployment host. Both tailnet options use port 1055. The project
never joins that network namespace. The optional `tailnet` compose profile
requires a one-time node login. For a pre-existing userspace node, the
separate `existing-tailnet.yml` preserves its state, socket and loopback
ports. Stop the old daemon before starting a replacement. Never run two
daemons with the same state. Check the old scripts use the socket.

### Jump hosts

Put a named route's trusted OpenSSH configuration in
`/srv/secrets/wendy-remotes/routes/NAME/config`. For a simple tailnet route
the directory can contain an empty config. For a jump, set ProxyJump on the
destination and a separate identity and host pin for the jump. The same
directives can be in an operator target's config, with paths under `/target`.

```sshconfig
Host wendy-remote
    ProxyJump lab-gateway
Host lab-gateway
    HostName gateway.internal
    User builder
    IdentityFile /route/gateway-key
```

The connector reads pins from `/route/known_hosts` and `/target/known_hosts`.
An explicit trusted ProxyCommand or ProxyJump takes precedence over the
default Tailscale proxy. The first hop uses that proxy if no other route is
specified. Neither jump keys nor the daemon socket go into the worker.
Use the SSH server's own restrictions to limit the destination account.

### Revocation and testing

Remove the relevant grant or route to block new launches. To revoke an
active connection, stop the task as well. For self-service identities,
remove the original public key from the remote account to revoke access
for all projects sharing that identity. Moving the original profile outside
the registration directory disables dependent registrations on new launches.
To revoke one share, move only that project's reference directory.
Keep the profile for auditing until the associated jobs and history are
accounted for. A changed server identity requires deliberate re-enrollment.

Run `python tests/remote_workspace_smoke.py` with Docker to exercise isolated
SSH, transfers, ProxyJump, ProxyCommand, missing pins and connection teardown.
The fixture generates disposable keys and uses loopback only.
