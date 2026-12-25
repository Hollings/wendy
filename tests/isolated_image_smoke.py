"""Run on stdin inside a disposable image with --network none. See docs/isolated-installations.md."""
import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

# Replace only the SDK login/network boundary. Exercise the actual child entry
# point, subscriptions, storage, outbox, JSON lines and message references.
FAKE_SERVICE = r"""
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { tidAt } from '@colibri-social/lib';
import { ColibriClient } from '@colibri-social/sdk';
import { createFakeSession, json } from '@colibri-social/sdk/testing';
assert.equal(process.env.CLAUDE_CODE_OAUTH_TOKEN, undefined);
globalThis.fetch = async () => new Response('', { status: 404 });
globalThis.WebSocket = class { constructor() { throw Error('offline'); } };
ColibriClient.login = async options => {
  const session = 'colibri.session.v1:did:plc:bot';
  if (options.password) {
    assert.equal(options.password, 'connector-only');
    options.store.set(session, 'verified');
  } else assert.equal(options.store.get(session), 'verified');
  const fake = createFakeSession('did:plc:bot');
  fake.on('com.atproto.server.describeServer', json({}));
  fake.on('social.colibri.beta.polyfill.getStatus', json({mode:'native', pdsSupportsSpaces:true}));
  fake.on('com.atproto.space.listRecords', json({records:[]}));
  fake.on('social.colibri.beta.channel.listMessages', json({ messages: [] }));
  fake.on('com.atproto.space.createRecord', json({ uri: 'at://fake', cid: 'fake' }));
  const client = new ColibriClient({ agent: fake.session, store: options.store, fetch: globalThis.fetch });
  const live = new EventEmitter();
  live.subscribe = () => {};
  live.watch = ({ channels }) => {
    const channel = channels[0];
    live.emit('granted', { channels: new Set(channels) });
    live.emit('message', { channel, message: {
      channel, author: {did:'did:plc:visitor', handle:'visitor.example'}, rkey:tidAt(Date.now()),
      createdAt:new Date().toISOString(), text:'offline-ping', attachments:[], labels:[], reactions:[],
    }});
  };
  Object.defineProperty(client, 'live', { value: live });
  return client;
};
"""

FAKE_CLI = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
assert os.getuid() == os.getgid() == 1000 and 0 not in os.getgroups()
assert 'msgs' in sys.stdin.read()
assert os.environ['CLAUDE_CODE_OAUTH_TOKEN'] == 'model-only'
assert not any(key.startswith(('COLIBRI_', 'DISCORD_')) for key in os.environ)
assert not os.access('/var/lib/colibri/session.json', os.R_OK)
assert Path.cwd() == Path('/data/wendy/channels/chat')
assert not Path('/app/config').exists() and not Path('/app/.env').exists()
Path('note').write_text('mine')
messages = json.loads(subprocess.check_output(['msgs', '--json']))['messages']
assert messages[-1]['content'] == 'offline-ping'
target = str(messages[-1]['message_id'])
subprocess.run(['msg', '-r', target, 'offline-pong'], check=True)
subprocess.run(['react', target, 'thumbsup'], check=True)
print(json.dumps({'type':'result', 'subtype':'success'}))
"""


async def main():
    if not Path("/.dockerenv").exists() or os.environ.get("WENDY_IMAGE_SMOKE") != "1":
        raise SystemExit("Run inside a disposable, offline test container only")
    assert os.listdir("/sys/class/net") == ["lo"]
    os.environ.update(
        WENDY_PLATFORM="colibri", WENDY_INSTALLATION_FILE="/tmp/installation.json",
        WENDY_BASE_DIR="/data/wendy", CLAUDE_CONFIG_DIR="/home/wendy/.claude",
        COLIBRI_STORE_DIR="/var/lib/colibri", WENDY_CACHE_PROXY="0",
        COLIBRI_IDENTIFIER="did:plc:bot",
        CLAUDE_CODE_OAUTH_TOKEN="model-only", CLAUDE_CLI_PATH="/tmp/fake-cli",
    )
    from wendy.installation import CONNECTORS, bind_storage, load_installation

    Path("/tmp/installation.json").write_text(json.dumps({
        "name": "smoke", "platform": "colibri", "space": "did:plc:example",
        "channels": [{"id": "at:space/did:plc:example/social.colibri.beta.channel.text/abc", "name": "chat"}],
    }))
    script = Path("/app/services/colibri/smoke.mjs")
    script.write_text(FAKE_SERVICE)
    model = Path("/tmp/fake-cli")
    model.write_text(FAKE_CLI)
    model.chmod(0o755)
    spec = CONNECTORS["colibri"]
    CONNECTORS["colibri"] = replace(spec, command=("node", "--import", str(script), spec.command[-1]))
    instance = load_installation()
    bind_storage(instance)

    from wendy.platforms.connector import child_env, open_connector
    from wendy.platforms.remote import serve
    from wendy.state import state

    login = await asyncio.create_subprocess_exec(
        *CONNECTORS["colibri"].command, "--login", env=child_env("colibri"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    reply, _ = await login.communicate(b"connector-only")
    assert login.returncode == 0 and json.loads(reply)["event"] == "session_verified", reply
    conn = state._get_conn()
    async with open_connector("colibri") as connector:
        task = asyncio.create_task(serve(instance, connector))
        try:
            async with asyncio.timeout(30):
                while not task.done():
                    row = conn.execute("SELECT outcome FROM conversation_turns WHERE phase='finished'").fetchone()
                    if row:
                        assert row[0] == "succeeded", row[0]
                        break
                    await asyncio.sleep(0.05)
                if task.done():
                    await task
                    raise AssertionError("Connector stopped early")
            assert [r[0] for r in conn.execute("SELECT content FROM message_history ORDER BY message_id")] == [
                "offline-ping", "offline-pong",
            ]
            assert conn.execute("SELECT status FROM conversation_sends").fetchone()[0] == "confirmed"
            assert "wendy.cursor" in Path("/var/lib/colibri/session.json").read_text()
            bind_storage(instance, check_only=True)
            print("Passed offline SDK, CLI isolation, inbox, reply, reaction, session and archive checks")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
