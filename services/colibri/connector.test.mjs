import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setImmediate as tick } from 'node:timers/promises';
import { tidAt } from '@colibri-social/lib';
import { ColibriClient, MemoryStore } from '@colibri-social/sdk';
import { createFakeSession, json } from '@colibri-social/sdk/testing';
import { connect, login, settings } from './connector.mjs';
import { serve } from './host.mjs';

const space = 'did:plc:example';
const channel = 'at:space/' + space + '/social.colibri.beta.channel.text/key';
const self = 'did:plc:bot';
const actor = 'did:plc:alice';
const since = Date.parse('2026-11-10T00:00:00.000Z');
const create = 'com.atproto.space.createRecord';
const list = 'social.colibri.beta.channel.listMessages';
const id = (ms, author = actor) => author + '/' + tidAt(since + ms);
const view = (ms, extra = {}) => ({
  author: { did: actor, handle: 'alice.example', displayName: 'Alice' }, channel,
  rkey: tidAt(since + ms), text: 'Hello ' + ms, createdAt: new Date(since + ms).toISOString(),
  attachments: [], labels: [], reactions: [], ...extra,
});

// Real SDK Transport, MessageRef, records and outbox. All XRPC traffic ends
// at the SDK fake, and no real live socket or discovery request can start.
globalThis.fetch = async () => new Response('', { status: 404 });
globalThis.WebSocket = class { constructor() { throw new Error('network disabled'); } };

function setup(t, store = new MemoryStore()) {
  const fake = createFakeSession(self);
  fake.on('com.atproto.server.describeServer', json({}));
  fake.on(list, json({ messages: [] }));
  fake.on(create, json({ uri: 'at://fake', cid: 'fake' }));
  const client = new ColibriClient({ agent: fake.session, store, fetch: globalThis.fetch });
  const live = new EventEmitter();
  live.subscribe = () => {};
  live.watch = scope => assert.deepEqual(scope, { channels: [channel] });
  Object.defineProperty(client, 'live', { value: live });
  const events = [];
  const messages = () => events.filter(e => e.event === 'message');
  const errors = [];
  const { request, close } = connect(client, new Set([channel]), e => events.push(e), e => errors.push(e), since);
  t.after(close);
  const grant = () => live.emit('granted', { channels: new Set([channel]) });
  const push = message => live.emit('message', { channel: message.channel, message });
  const ack = message_id => request({ op: 'ack', channel, message_id });
  return { events, messages, errors, fake, grant, live, push, request, ack, close };
}

test('registry scope is explicit and persisted sessions cannot cross installations', async t => {
  const directory = mkdtempSync(join(tmpdir(), 'wendy-colibri-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const file = join(directory, 'example.json');
  const env = {
    WENDY_INSTALLATION_FILE: file, COLIBRI_IDENTIFIER: self,
    COLIBRI_PASSWORD: 'fake', COLIBRI_STORE_DIR: directory,
  };
  const configure = (changes = {}) => {
    writeFileSync(file, JSON.stringify({
      name: 'test', platform: 'colibri', space, channels: [{ id: channel, name: 'chat' }], ...changes,
    }));
    return settings(env);
  };
  assert.throws(() => configure({ channels: [] }));
  assert.throws(() => configure({ platform: 'discord' }));
  assert.throws(() => configure({ space: 'did:plc:other' }));
  assert.throws(() => configure({ channels: [{ id: channel.replace('.text/', '.voice/') }] }));
  const config = configure();
  assert.equal(config.password, undefined);
  assert.throws(() => settings({ ...env, COLIBRI_SERVICE: 'http://pds.test' }));
  const auth = async options => {
    assert.equal(options.watch, 'none');
    assert.equal(options.catchUp, false);
    const key = 'colibri.session.v1:' + self;
    if (options.password) options.store.set(key, 'session-' + options.password);
    else assert.equal(options.store.get(key), 'session-good');
    return { did: self, close() {}, records: { host: { refresh: async () => ({ mode: 'native' }) } },
      transport: { async pdsQuery(method, { params }) {
        assert.equal(method, 'com.atproto.space.listRecords');
        assert.equal(params.space, channel);
        if (options.password === 'limited') throw Object.assign(Error(), { code: 'SpaceAuthRejected' });
      } } };
  };
  await assert.rejects(login(config, auth), /installation.py login/);
  await login(config, auth, 'good');
  await assert.rejects(login(config, auth, 'limited'), /Space access denied/);
  await login(config, auth);
  await assert.rejects(login({ ...config, name: 'other' }, auth), /another installation/);
  await assert.rejects(login({ ...config, identifier: actor }, auth), /another installation/);
  await assert.rejects(login(config, async o => ({ ...await auth(o), did: actor })), /another installation/);
  writeFileSync(join(directory, 'session.json'), '{');
  await assert.rejects(login(config, auth), /unrecognized/);
});

test('subscribe before replay, buffer concurrent live messages, reject other channels and bots', async t => {
  const s = setup(t);
  s.fake.on(list,
    json({ messages: [view(-1), view(1)], cursor: tidAt(since + 1) }),
    json({ messages: [view(2)] }));
  s.push(view(2));
  assert.deepEqual(s.events, []);
  s.grant();
  s.push(view(3));
  await tick();
  s.push(view(1));
  s.push(view(4, { author: { did: self } }));
  s.push(view(5, { author: { did: 'did:plc:other', isBot: true } }));
  s.push(view(6, { channel: channel + 'x' }));
  s.live.emit('message', { channel, message: view(7, { channel: channel + 'x' }) });
  s.push(view(8, { author: { did: actor, bridge: {} } }));
  assert.deepEqual(s.errors, []);
  assert.deepEqual(s.events[0], { event: 'ready', self_id: self });
  assert.deepEqual(s.events.at(-1), { event: 'caught_up' });
  assert.deepEqual(s.messages().map(e => [e.message_id, e.caught_up]),
    [[id(1), true], [id(2), true], [id(3), false]]);
  assert.equal(s.fake.callsTo(list).length, 2);
  assert.ok(s.fake.callsTo(list).every(c =>
    c.params.get('channel') === channel && c.params.get('reverse') === 'true'));
});

test('use author DID and message key together, with limited attachment metadata', async t => {
  const s = setup(t);
  s.grant();
  await tick();
  s.push(view(1));
  s.push(view(1, {
    author: { did: 'did:plc:bob', handle: 'bob.example' }, parent: view(1),
    text: '', attachments: [{ name: 'cat.png', mimeType: 'image/png', size: 50, url: 'private' }],
  }));
  assert.deepEqual(s.messages()[1], {
    event: 'message', channel, message_id: id(1, 'did:plc:bob'), author_id: 'did:plc:bob',
    author: 'bob.example', text: '', timestamp: since / 1000, reply_to: id(1),
    attachments: [{ name: 'cat.png', content_type: 'image/png', size: 50 }], caught_up: false,
  });
});

test('only Colibri image blobs get a temporary download link', async t => {
  const s = setup(t);
  s.grant();
  await tick();
  const url = 'https://api.colibri.social/xrpc/social.colibri.beta.blob.get?sig=example';
  const image = { name: 'photo.webp', mimeType: 'image/webp', size: 50, url };
  s.push(view(1, { text: '', attachments: [
    image, { ...image, url: 'https://other.example/photo' }, { ...image, mimeType: 'application/pdf' },
  ] }));
  assert.deepEqual(s.messages()[0].attachments.map(a => a.download), [url, undefined, undefined]);
});

test('ACKs survive restart, do not advance past a gap, and redelivery is idempotent', async t => {
  const store = new MemoryStore();
  const a = setup(t, store);
  a.grant();
  await tick();
  a.push(view(1));
  a.push(view(2));
  a.push(view(3));
  await a.ack(id(1));
  await a.ack(id(3));
  await assert.rejects(a.ack(id(9)), /unknown message/);
  a.close();
  const b = setup(t, store);
  b.fake.on(list, json({ messages: [view(1), view(2), view(3)] }));
  b.grant();
  await tick();
  assert.deepEqual(b.messages().map(e => e.message_id), [id(2), id(3)]);
  await b.ack(id(2));
  await b.ack(id(3));
  await b.ack(id(3));
  b.live.emit('granted', { channels: new Set() });
  b.fake.on(list, json({ messages: [view(3), view(4)] }));
  b.grant();
  await tick();
  assert.deepEqual(b.messages().map(e => e.message_id), [id(2), id(3), id(4)]);
  assert.deepEqual(b.events.slice(-3).map(e => e.event), ['catching_up', 'message', 'caught_up']);
  assert.equal(b.fake.callsTo(list).at(-1).params.get('cursor'), tidAt(since + 2));
});

test('large replay waits for the host to drain pages and preserves buffered live messages', async t => {
  const s = setup(t);
  const page = start => json({
    messages: Array.from({ length: 100 }, (_, index) => view(start + index)),
    cursor: tidAt(since + start + 99),
  });
  s.fake.on(list, page(1), page(101), json({ messages: [view(201)] }));
  s.grant();
  await tick();
  assert.equal(s.messages().length, 200);
  assert.equal(s.fake.callsTo(list).length, 2);
  s.push(view(202));
  await s.ack(id(1));
  await tick();
  assert.deepEqual(s.messages().slice(-2).map(e => e.message_id), [id(201), id(202)]);
  assert.equal(s.events.at(-1).event, 'caught_up');
});

test('SDK writes target only configured channels and preserve reply and reaction identity', async t => {
  const s = setup(t);
  const send = { op: 'send', channel, text: 'test' };
  await assert.rejects(s.request(send), /not ready/);
  s.grant();
  await tick();
  await assert.rejects(s.request({ ...send, channel: channel + 'x' }), /not enabled/);
  await assert.rejects(s.request({ ...send, text: '🐦'.repeat(513) }), /2048/);
  await assert.rejects(s.request({ ...send, reply_to: 'bad' }), /invalid message/);
  await assert.rejects(s.request({ op: 'join', channel }), /unsupported/);
  assert.equal(s.fake.callsTo(create).length, 0);
  const result = await s.request(send);
  await s.request({ ...send, reply_to: id(1) });
  await s.request({ op: 'react', channel, message_id: id(1), emoji: '👍' });
  const writes = s.fake.callsTo(create).map(call => call.body);
  assert.equal(writes.length, 3);
  assert.ok(writes.every(body => body.space === channel && body.repo === self));
  assert.equal(result.message_id, self + '/' + writes[0].rkey);
  assert.equal(writes[0].record.text, 'test');
  const parent = { did: actor, rkey: tidAt(since + 1) };
  assert.deepEqual(writes[1].record.parent, parent);
  assert.deepEqual(writes[2].record.target, parent);
  await s.request({ op: 'shutdown' });
  await assert.rejects(s.request(send), /not ready/);
});

test('subscription denied or partial history stops delivery and surfaces a safe failure', async t => {
  const a = setup(t);
  a.live.emit('denied', { channels: new Set([channel]) });
  assert.deepEqual(a.errors, ['Colibri subscription denied']);
  assert.deepEqual(a.events, []);
  const b = setup(t);
  b.fake.on(list, json({ messages: [view(1)], unavailableAuthors: [actor] }));
  b.grant();
  await tick();
  assert.deepEqual(b.errors, ['Colibri history recovery failed']);
  assert.equal(b.events.length, 1);
  const c = setup(t);
  c.grant();
  await tick();
  c.push(view(1, { createdAt: 'invalid' }));
  assert.deepEqual(c.errors, ['Colibri message delivery failed']);
});

test('JSONL keeps serving during a stalled send and never prints raw SDK errors', async () => {
  const replies = [];
  const errors = [];
  let closed = 0;
  const connector = {
    close() { closed++; },
    async request({ op }) {
      if (op === 'send') return new Promise(() => {});
      if (op === 'react') throw new Error('secret');
      return {};
    },
  };
  const input = ['bad line', ...['send', 'react', 'ack', 'shutdown'].map((op, id) => JSON.stringify({ op, id }))];
  await serve(input, connector, r => replies.push(r), err => errors.push(err), 10);
  assert.deepEqual(replies, [
    { id: null, ok: false, error: 'invalid request' },
    { id: 1, ok: false, error: 'Colibri request failed' },
    { id: 2, ok: true },
    { id: 3, ok: true },
  ]);
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(closed, 1);
  assert.equal(replies.at(-1).id, 0);
  assert.match(replies.at(-1).error, /timed out/);
  assert.deepEqual(errors, ['Colibri write deadline exceeded']);
});
