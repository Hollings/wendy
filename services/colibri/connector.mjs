import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { asSpaceRef, colibri, parseSpace, tidAt, tidMillis } from '@colibri-social/lib';
import { ColibriClient, MemoryStore } from '@colibri-social/sdk';
import { FileStore } from '@colibri-social/sdk/file-store';

// Only messages constructed here may be sent back as errors. SDK exceptions
// can contain request bodies, URLs, tokens or account details.
export class ConnectorError extends Error {}

function requireValue(value, reason) {
  if (!value) throw new ConnectorError(reason);
  return value;
}

export function settings(env) {
  const file = requireValue(env.WENDY_INSTALLATION_FILE, 'missing installation file');
  const spec = JSON.parse(readFileSync(file, 'utf8').replace(/^\uFEFF/, ''));
  requireValue(spec.platform === 'colibri' && typeof spec.name === 'string' && spec.name.trim()
    && typeof spec.space === 'string' && spec.space.startsWith('did:')
    && Array.isArray(spec.channels) && spec.channels.length, 'invalid Colibri installation');
  const channels = new Set();
  for (const { id } of spec.channels) {
    const ref = parseSpace(id);
    requireValue(ref?.authority === spec.space && ref.type === 'social.colibri.beta.channel.text'
      && asSpaceRef(id) === id && !channels.has(id), 'invalid or duplicate Colibri text channel');
    channels.add(id);
  }
  const service = env.COLIBRI_SERVICE?.trim() || undefined;
  if (service) {
    const url = new URL(service);
    requireValue(url.protocol === 'https:' && !url.username && !url.password
      && url.pathname === '/' && !url.search && !url.hash, 'COLIBRI_SERVICE must be an HTTPS PDS origin');
  }
  return {
    name: spec.name, space: spec.space, channels, service,
    identifier: requireValue(env.COLIBRI_IDENTIFIER?.trim(), 'missing COLIBRI_IDENTIFIER'),
    directory: requireValue(env.COLIBRI_STORE_DIR?.trim(), 'missing COLIBRI_STORE_DIR'),
  };
}

function bind(store, key, value) {
  const previous = store.get(key);
  requireValue(previous === undefined || previous === value, 'Colibri store belongs to another installation or account');
  store.set(key, value);
}

export async function login(config, authenticate = ColibriClient.login, password = '') {
  const { directory, identifier, service, name, space, channels } = config;
  const file = join(directory, 'session.json');
  const store = new FileStore(file);
  // FileStore treats unreadable JSON as empty. Refuse to overwrite it with a
  // new login, losing the account binding and delivery cursors in the process.
  requireValue(!existsSync(file) || store.get('wendy.installation'), 'unrecognized Colibri store');
  bind(store, 'wendy.installation', JSON.stringify([name, space, identifier, service]));
  // SDK 0.1.2 resumes a cached session even if given a new password. For
  // explicit login stage a fresh session until identity and access both pass.
  const key = 'colibri.session.v1:' + identifier.replace(/^@/, '').toLowerCase();
  const sessionStore = password ? new MemoryStore() : store;
  requireValue(password || store.get(key), 'Run installation.py login to authorize this account');
  const client = await authenticate({
    identifier, password, service, store: sessionStore, watch: 'none', catchUp: false, bot: false,
  });
  try {
    // AppView read permissions alone do not authorize native PDS writes.
    // listRecords and createRecord both require ACCESS_FULL on a native PDS.
    const status = await client.records.host.refresh();
    if (status.mode === 'native') {
      await client.transport.pdsQuery('com.atproto.space.listRecords', {
        params: { space: [...channels][0], repo: client.did, collection: 'social.colibri.beta.message', limit: 1 },
        signal: AbortSignal.timeout(15_000),
      });
    }
    const session = requireValue(sessionStore.get(key), 'Colibri session was not saved');
    bind(store, 'wendy.account', client.did);
    if (password) store.set(key, session);
    return client;
  } catch (err) {
    client.close();
    if (err.code === 'SpaceAuthRejected') {
      throw new ConnectorError('Space access denied. Run installation.py login with the dedicated bot account password');
    }
    throw err;
  }
}

function messageId(did, rkey) {
  return did + '/' + rkey;
}

function target(channel, id) {
  requireValue(typeof id === 'string' && /^did:[a-z]+:[a-zA-Z0-9._:%-]+\/[a-zA-Z0-9._~:-]{1,512}$/.test(id),
    'invalid message ID');
  const [did, key] = id.split('/');
  return channel.message(key, did);
}

function normalize(view, caughtUp) {
  const { author, parent } = view;
  return {
    event: 'message', channel: view.channel,
    message_id: messageId(author.did, view.rkey), author_id: author.did,
    author: author.displayName || author.handle || author.did,
    text: view.text, timestamp: Math.floor(Date.parse(view.createdAt) / 1000),
    reply_to: parent?.author?.did && parent.channel === view.channel
      ? messageId(parent.author.did, parent.rkey) : null,
    attachments: (view.attachments ?? []).map(file => ({
      name: file.name || 'attachment', content_type: file.mimeType, size: file.size ?? 0,
      // Ephemeral, signed URLs go only to the controller. Never persist them.
      ...(file.mimeType?.startsWith('image/') && file.url?.startsWith('https://api.colibri.social/xrpc/social.colibri.beta.blob.get?')
        ? { download: file.url } : {}),
    })),
    caught_up: caughtUp,
  };
}

// Keep only a cursor and the IDs tied at that placement. A crash before an
// ACK causes replay. A later ACK must never jump over an uncommitted message.
class Inbox {
  pending = new Map();
  recent = new Set();
  waiting = null;

  constructor(client, channel, emit, since) {
    this.client = client;
    this.channel = channel;
    this.emit = emit;
    this.key = 'wendy.cursor.v1:' + channel;
    const saved = client.store.get(this.key);
    this.cursor = saved ? JSON.parse(saved) : { through: tidAt(since), ids: [] };
    if (!saved) this.save();
  }

  save() {
    this.client.store.set(this.key, JSON.stringify(this.cursor));
  }

  resume() {
    this.waiting?.resolve();
    this.waiting = null;
  }

  accept(view, caughtUp) {
    if (view.channel !== this.channel || view.author.did === this.client.did
      || view.author.isBot || view.author.bridge) return;
    const id = messageId(view.author.did, view.rkey);
    const position = view.placement ?? view.rkey;
    if (this.pending.has(id) || this.recent.has(id) || this.cursor.ids.includes(id)) return;
    if (caughtUp && position < this.cursor.through) return;
    requireValue(tidMillis(position) !== undefined && Number.isFinite(Date.parse(view.createdAt)),
      'invalid Colibri message timestamp');
    requireValue(this.pending.size < 4096, 'Colibri inbox blocked');
    this.pending.set(id, { position, acked: false });
    this.emit(normalize(view, caughtUp));
  }

  ack(id) {
    if (this.recent.has(id) || this.cursor.ids.includes(id)) return;
    requireValue(this.pending.get(id), 'unknown message acknowledgement').acked = true;
    for (const [key, { position, acked }] of this.pending) {
      if (!acked) break;
      this.pending.delete(key);
      this.recent.add(key);
      if (this.recent.size > 2000) this.recent.delete(this.recent.values().next().value);
      if (position > this.cursor.through) this.cursor = { through: position, ids: [] };
      if (position === this.cursor.through) this.cursor.ids.push(key);
    }
    this.save();
    if (this.pending.size < 200) this.resume();
  }

  async recover(current) {
    // listMessages cursors are placements. Include the boundary again in case
    // another author used the same record key. The SDK convenience messages()
    // drops unavailableAuthors, which could silently advance over a gap.
    let cursor = tidAt(Math.floor(tidMillis(this.cursor.through)) - 1);
    while (current()) {
      const page = await this.client.transport.query(colibri.channel.listMessages.main, {
        params: { channel: this.channel, reverse: true, limit: 100, cursor },
        signal: AbortSignal.timeout(30_000),
      });
      if (!current()) return;
      requireValue(!page.unavailableAuthors?.length, 'incomplete Colibri history');
      for (const view of page.messages) this.accept(view, true);
      if (!page.cursor) break;
      requireValue(page.cursor !== cursor, 'Colibri history cursor stalled');
      cursor = page.cursor;
      // Apply backpressure between pages during long outages. The host
      // acknowledges individual messages while new turns are still paused.
      if (this.pending.size >= 200) {
        this.waiting = Promise.withResolvers();
        await this.waiting.promise;
      }
    }
  }
}

export function connect(client, channels, emit, fail, since = Date.now()) {
  const inboxes = new Map([...channels].map(ref => [ref, new Inbox(client, ref, emit, since)]));
  let ready = false;
  let buffered = [];
  let generation = 0;
  let closed = false;

  function close() {
    if (closed) return;
    closed = true;
    generation++;
    for (const inbox of inboxes.values()) inbox.resume();
    clearTimeout(timeout);
    client.close();
  }
  function abort(reason) {
    if (closed) return;
    close();
    fail(reason);
  }
  const timeout = setTimeout(() => abort('Colibri subscription timed out'), 20_000);
  function pause() {
    generation++;
    for (const inbox of inboxes.values()) inbox.resume();
    if (!buffered) {
      buffered = [];
      emit({ event: 'catching_up' });
    }
  }
  client.live.on('epoch', epoch => {
    if (!closed && epoch === undefined) pause();
  });
  client.live.on('denied', denied => {
    if ([...channels].some(ref => denied.channels.has(ref))) abort('Colibri subscription denied');
  });
  client.live.on('granted', granted => {
    if (closed) return;
    pause();
    if (![...channels].every(ref => granted.channels.has(ref))) return;
    const epoch = generation;
    if (!ready) {
      clearTimeout(timeout);
      ready = true;
      emit({ event: 'ready', self_id: client.did });
    }
    const current = () => generation === epoch;
    Promise.all([...inboxes.values()].map(inbox => inbox.recover(current))).then(() => {
      if (!current()) return;
      for (const view of buffered) inboxes.get(view.channel).accept(view, false);
      buffered = null;
      emit({ event: 'caught_up' });
    }).catch(() => {
      if (current()) abort('Colibri history recovery failed');
    });
  });
  // The SDK's own MessageIndex is unbounded and keyed by rkey alone inside
  // a channel. Supply the author explicitly for replies and reactions.
  client.live.subscribe(event => {
    if (event.$type === 'messageEvent' && event.message) {
      client.messages.index.remove(event.channel, event.message.rkey);
    }
  });
  client.live.on('message', ({ channel, message }) => {
    if (closed || channel !== message.channel || !channels.has(channel)) return;
    // The SDK logs and swallows listener exceptions. Stop instead of
    // continuing past a message the host has never seen.
    try {
      if (buffered) {
        requireValue(buffered.length < 4096, 'Colibri live buffer full');
        buffered.push(message);
      } else {
        inboxes.get(channel).accept(message, false);
      }
    } catch {
      abort('Colibri message delivery failed');
    }
  });
  client.live.watch({ channels: [...channels] });

  async function request(command) {
    const { op, channel, message_id, text, reply_to, emoji } = command;
    if (op === 'shutdown') {
      close();
      return {};
    }
    requireValue(!closed && ready, 'Colibri is not ready');
    const inbox = requireValue(inboxes.get(channel), 'channel is not enabled');
    if (op === 'ack') {
      try {
        inbox.ack(message_id);
      } catch (err) {
        if (!(err instanceof ConnectorError)) abort('Colibri checkpoint could not be saved');
        throw err;
      }
      return {};
    }
    if (op === 'react') {
      requireValue(typeof emoji === 'string' && emoji.trim(), 'missing reaction');
      await target(client.channel(channel), message_id).react(emoji);
      return {};
    }
    requireValue(op === 'send', 'unsupported operation');
    requireValue(typeof text === 'string' && text.trim() && Buffer.byteLength(text) <= 2048,
      'message must contain 1 to 2048 UTF-8 bytes');
    const room = client.channel(channel);
    const sent = reply_to == null ? await room.send(text) : await target(room, reply_to).reply(text);
    client.messages.index.remove(channel, sent.rkey);
    return { message_id: messageId(client.did, sent.rkey) };
  }
  return { request, close };
}
