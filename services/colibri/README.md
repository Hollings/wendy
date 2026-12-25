# Wendy's Colibri connector

One Node child process connects one Wendy installation to a single Colibri
Space using the [Colibri bot SDK](https://colibri.social/docs/developers/bots/building-a-bot/).
The Python runtime owns conversations and model calls. The child exposes only
JSON Lines over its own stdin/stdout pipes. It opens no local server.

## Setup

Use a dedicated bot account on a Spaces-capable PDS. Join the intended Space
before starting Wendy. Choose unbridged text channels and grant access only
to the channels Wendy needs. The connector never joins a Space or creates a
bridge. Colibri administrators can enable bridges separately, so check the
Space settings before granting access.

Use the isolated installation launcher. Its child environment supplies these
values.

| Variable | Meaning |
| --- | --- |
| `WENDY_INSTALLATION_FILE` | Manifest with `platform` set to `colibri`, one Space DID and an explicit channel list |
| `COLIBRI_IDENTIFIER` | Bot DID or handle |
| `COLIBRI_SERVICE` | Optional HTTPS PDS origin. The SDK discovers it by default |
| `COLIBRI_STORE_DIR` | Private, persistent directory for this installation's session and delivery checkpoints |

Use [the installation login command](../../docs/isolated-installations.md) from a
private terminal. Native Space records require full account access. An app
password may pass AppView login while leaving the bot unable to reply.
The one-time login reads the dedicated bot account password on stdin and
stages a fresh session in memory. The live connector resumes the stored
session and checks Space record access before accepting messages. It does
not edit the profile on sign-in. Keep the entire store private.
Only run one connector against each store. A conflicting
installation, Space, login or bot DID stops startup.

The SDK is experimental. For local verification, use Node 24 and run the
following in `services/colibri`. The tests use the SDK's fake session and
mock subscriptions. They require no account and never post anything.

```sh
npm ci --ignore-scripts
npm test
```

## Protocol

The launcher runs `node services/colibri/host.mjs`. Each UTF-8 line carries
one JSON object. Messages use the canonical channel reference
`at:space/<Space DID>/social.colibri.beta.channel.text/<channel key>`.
Within a channel, treat the entire message ID as opaque. It includes
[the author DID and record key](https://colibri.social/docs/developers/architecture/spaces/).

| Request `op` | Extra fields | Success fields |
| --- | --- | --- |
| `send` | `channel`, `text` up to 2,048 UTF-8 bytes, optional `reply_to` | `message_id` |
| `react` | `channel`, `message_id`, `emoji` | |
| `ack` | `channel`, `message_id` after durable host storage | |
| `shutdown` | | |

Each request has a string or integer `id`. Responses include the same `id`,
`ok` and an `error` on failure. Correlate by ID because acknowledgements can
finish before writes. SDK writes retry transient failures. A 22-second write
timeout terminates the connector with an uncertain outcome. Check the channel
before repeating such a write.

Unsolicited events use an `event` field.

* `ready` supplies `self_id` after access to all configured channels is confirmed.
* `message` supplies `channel`, `message_id`, `author_id`, `author`, `text`,
  `timestamp` (Unix seconds), `reply_to` or null, `attachments` and `caught_up`.
  Attachments include name, content type and size. Colibri images can also
  include a signed `download` URL for immediate use by the controller. Never
  log or archive this URL. Bot and bridged accounts are ignored.
  Edits, deletes and uploads are outside this protocol.
* `caught_up` permits new turns after history and buffered live events have
  been delivered. `catching_up` pauses new turns during reconnection.
* `error` reports a fatal failure with a safe diagnostic before exit.

New channels start at the first connector launch. Subsequent connections
replay each allowed channel in placement order from its saved cursor. Inbound
delivery is at least once while messages remain available. Deduplicate by
channel and message ID in the host and acknowledge duplicates too. A partial
history page, denied subscription or failed checkpoint stops the connector
so that it cannot report a successful catch-up over a gap.
