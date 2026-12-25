import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { connect, ConnectorError, login, settings } from './connector.mjs';

const safeError = (err, fallback) => err instanceof ConnectorError ? err.message : fallback;

// SDK outbox serializes writes. Keep reading ACKs even when a send is stuck.
// On timeout stop the outbox before the host's 25s deadline. A send with an
// uncertain outcome must not be blindly retried after restart.
export async function serve(input, connector, emit, fail, deadline = 22_000) {
  async function respond(command) {
    const { id } = command;
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      connector.close();
      emit({ id, ok: false, error: 'Colibri write timed out, outcome unknown' });
      fail('Colibri write deadline exceeded');
    }, deadline);
    try {
      const result = await connector.request(command);
      if (!timedOut) emit({ id, ok: true, ...result });
    } catch (err) {
      if (!timedOut) emit({ id, ok: false, error: safeError(err, 'Colibri request failed') });
    } finally {
      clearTimeout(timer);
    }
  }
  for await (const line of input) {
    let command;
    try {
      command = JSON.parse(line);
    } catch {}
    if (typeof command?.id !== 'string' && !Number.isSafeInteger(command?.id)) {
      emit({ id: null, ok: false, error: 'invalid request' });
      continue;
    }
    if (command.op === 'shutdown') return respond(command);
    void respond(command);
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  // stdout is the entire protocol. Keep SDK logs and raw errors private.
  for (const level of ['debug', 'info', 'log', 'warn', 'error']) console[level] = () => {};
  const emit = (value, done) => process.stdout.write(JSON.stringify(value) + '\n', done);
  let stopping = false;
  function fail(reason) {
    if (stopping) return;
    stopping = true;
    emit({ event: 'error', error: reason }, () => process.exit(1));
  }
  process.stdout.on('error', () => process.exit(1));
  process.on('uncaughtException', () => fail('Colibri connector failed'));
  process.on('unhandledRejection', () => fail('Colibri connector failed'));
  const since = Date.now();
  try {
    const config = settings(process.env);
    if (process.argv[2] === '--login') {
      let password = '';
      process.stdin.setEncoding('utf8');
      for await (const chunk of process.stdin) password += chunk;
      if (!password) throw new ConnectorError('Missing password');
      const signedIn = await login(config, undefined, password);
      signedIn.close();
      emit({ event: 'session_verified' }, () => process.exit(0));
    } else {
      const client = await login(config);
      const connector = connect(client, config.channels, emit, fail, since);
      const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
      await serve(input, connector, emit, fail);
      connector.close();
      if (!stopping) process.stdout.write('', () => process.exit(0));
    }
  } catch (err) {
    fail(safeError(err, 'Colibri startup failed'));
  }
}
