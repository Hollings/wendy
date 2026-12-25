// Remote projects also get a read-only directory with one SSH control socket.
import { execFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { setTimeout as wait } from 'node:timers/promises';
import { promisify } from 'node:util';
import { WendyTools } from './tools.mjs';

const cwd = process.cwd();
const tools = new WendyTools({cwd, worker:true, readableRoots:[cwd, '/tmp'], writableRoots:[cwd, '/tmp'],
  toolEnv:{PATH:process.env.PATH, HOME:'/tmp', LANG:'C.UTF-8', CI:'true'}});
process.stdin.once('end', () => tools.cancel());
const allowed = new Set(['Read','Write','Edit','Bash']);
async function connected() {
  const until = Date.now() + 20000;
  while (Date.now() < until && !tools.signal.aborted) {
    if (existsSync('/run/wendy-link/status')) return false;
    if (existsSync('/run/wendy-link/master')) {
      try {
        await promisify(execFile)('ssh',['-O','check','wendy-remote'],{timeout:2000});
        return true;
      } catch { /* The master may still be starting. */ }
    }
    await wait(250);
  }
  return false;
}
const remote = process.env.WENDY_REMOTE === '1';
const ready = !remote || await connected();
process.stdout.write(JSON.stringify({ready,remote}) + '\n');
if (!ready) process.stdin.destroy();
else for await (const line of createInterface({input:process.stdin, crlfDelay:Infinity})) {
  const {name, args} = JSON.parse(line);
  const result = allowed.has(name) ? await tools.call(name, args) : {success:false,error:'Unknown project tool'};
  process.stdout.write(JSON.stringify(result) + '\n');
}
