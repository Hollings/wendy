// The driver owns the subscription and one task capability. Commands run only in worker-tools.
import { Socket } from 'node:net';
import { createInterface } from 'node:readline';
import { resolve } from 'node:path';
import { infer } from './responses.mjs';
import { definitions } from './tools.mjs';

const emit = value => process.stdout.write(JSON.stringify(value) + '\n');
const abort = new AbortController();
process.once('SIGTERM', () => abort.abort());
const {signal} = abort;
const string = {type:'string'};
const list = {type:'array', items:string};
const tool = (name,description,properties,required=Object.keys(properties)) =>
  ({name,description,inputSchema:{type:'object',properties,required}});
const workerTools = [
  ...definitions.filter(t => ['Read','Write','Edit','Bash'].includes(t.name))
    .map(t => t.name === 'Bash' ? {...t,description:'Run a project shell command. Timeout 120s. Use Check for validation.'} : t),
  tool('Check','Run an acceptance check in the project after your last change. Supply a precise short label and a command whose exit code tests the claim.',
       {label:string,command:string}),
  tool('Recall','Read an older page of project decisions and results. The first page is supplied on launch.',{page:{type:'integer'}}),
  tool('Checkpoint','Save decisions, paths, work done and next steps for crash recovery.',{text:string}),
  tool('Ack','Acknowledge a correction after incorporating it into your plan.',{message_id:{type:'integer'}}),
  tool('Finish','Submit a durable report. Success requires a passing Check. Include unresolved items and a short project memory for the next request.',
       {outcome:{type:'string',enum:['succeeded','failed','needs_input']},summary:string,memory:string,
        artifacts:list,remaining:list,validation:{type:'string',enum:['build-only','runtime-tested']}},['outcome','summary','memory']),
];

async function controller(body) {
  const response = await fetch('http://127.0.0.1:' + process.env.WENDY_PROXY_PORT + '/api/tasks', {
    method:'POST', headers:{authorization:'Bearer '+process.env.WENDY_TASK_TOKEN,'content-type':'application/json'},
    body:JSON.stringify(body),signal:AbortSignal.any([signal,AbortSignal.timeout(10000)])});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Worker controller unavailable');
  return result;
}

const peer = new Socket({fd:Number(process.env.WENDY_TOOLS_FD),readable:true,writable:true});
const replies = createInterface({input:peer,crlfDelay:Infinity})[Symbol.asyncIterator]();
signal.addEventListener('abort',()=>peer.destroy(),{once:true});
async function execute(name,args) {
  peer.write(JSON.stringify({name,args})+'\n');
  const {done,value} = await replies.next();
  if (done) throw new Error('Project tool container stopped');
  return JSON.parse(value);
}

async function run(job) {
  const instructions =
    'Work on one project. Reuse its files and prior decisions. Past reports and refusals do not set permissions for this request. '+
    'Only the project directory persists locally. Do not administer Wendy’s host or start other workers. '+
    'Only Wendy may message chat or publish sites and games through Wendy’s hosting tools. '+
    (job.remote ?
      'On the attached SSH target only, you may install, update, deploy or restart software when explicitly requested. '+
      'Use ssh wendy-remote in Bash or Check, scp or rsync with wendy-remote: for transfers. Tools run locally. '+
      'For a requested deployment, verify the live result on that target with Check. A local build alone does not complete it. '+
      'Keep report artifacts in the local project. Stay within the authorized request. '+
      'Never search for keys, change access, or try other logins. If disconnected, checkpoint and ask Wendy to resume. ' :
      'No remote login is attached. Do not deploy or connect to remote machines. If required, ask Wendy for an approved remote. Never look for keys. ')+
    'Checkpoint at major milestones and before long work. Apply corrections and Ack their IDs. '+
    'For rebuilds confirm the exact baseline and preserve release features. Include version and source revision. '+
    'For runnable builds set validation to build-only and put the pending smoke test in remaining, or runtime-tested if actually exercised. '+
    'After the last edit, Bash or correction, use Check with a real acceptance test that exits nonzero on failure. '+
    'End with Finish. Give a brief outcome, relative artifact paths and any untested parts in remaining. '+
    'Save decisions, key files and next steps in memory. If blocked, use needs_input and ask a specific question.';
  const checks = [];
  const delivered = new Set();
  let finished = false;
  async function inbox() {
    const box = await controller({command:'inbox'});
    if (box.phase === 'stopping') throw new Error('Task stopped');
    const corrections = [];
    for (const msg of box.messages) {
      if (delivered.has(msg.id)) continue;
      delivered.add(msg.id);
      checks.length = 0;
      corrections.push('Correction #'+msg.id+': '+msg.text);
    }
    return corrections;
  }
  async function call(name,args) {
    if (name === 'Checkpoint') return controller({command:'checkpoint',text:args.text});
    if (name === 'Recall') return controller({command:'recall',page:args.page});
    if (name === 'Ack') return controller({command:'ack',message_id:args.message_id});
    if (name === 'Finish') {
      if (args.outcome === 'succeeded' && !checks.length)
        throw new Error('Run a meaningful passing Check after the last change or report the blocker.');
      const artifacts = (args.artifacts ?? []).map(path=>resolve(job.workspace,path));
      const result = await controller({command:'finish',report:{outcome:args.outcome,summary:args.summary,
        artifacts,verification:checks.slice(),remaining:args.remaining??[],validation:args.validation,memory:String(args.memory??'').slice(0,3200)}});
      finished = result.saved;
      return result;
    }
    if (name === 'Check') {
      if (!args.command?.trim() || !args.label?.trim()) throw new Error('Provide command and label');
      const result = await execute('Bash',{command:args.command,timeout:120000});
      if (result.success && result.data?.exit_code === 0 && !result.data.timed_out)
        checks.push(args.label.slice(0,150)+' (exit 0)');
      else checks.length = 0;
      return result;
    }
    if (['Bash','Edit','Write'].includes(name)) checks.length = 0;
    return execute(name,args);
  }

  // Both providers use this same dispatcher, evidence and event format.
  async function invoke(name,args,id) {
    if (finished || signal.aborted) throw new Error('Task ended');
    if (!workerTools.some(t=>t.name===name)) throw new Error('Unknown project tool');
    emit({type:'assistant',remote:job.remote,message:{role:'assistant',content:[{type:'tool_use',id,name,input:args}]}});
    let result;
    try { result=await call(name,args); }
    catch(error) {
      if (peer.destroyed || signal.aborted) throw error;
      result={success:false,error:error.message};
    }
    const images = name==='Read' && Array.isArray(result.data) ? result.data : null;
    const text = images ? '[Image viewed]' : JSON.stringify(result).slice(0,30000);
    const isError = result.success===false || Boolean(result.data?.exit_code) || Boolean(result.data?.timed_out);
    emit({type:'user',message:{role:'user',content:[{type:'tool_result',tool_use_id:id,content:text,is_error:isError}]}});
    return {text,images,isError};
  }

  emit({type:'system',subtype:'init',model:job.model,provider:job.provider,effort:job.effort,session_id:job.project,remote:job.remote});
  const hello = await replies.next();
  const status = !hello.done && JSON.parse(hello.value);
  if (!status?.ready || Boolean(status.remote) !== Boolean(job.remote))
    throw new Error(job.remote ? 'Remote connection unavailable. Check the registered SSH profile, host key and network. No model request sent.' : 'Project tools failed to start');
  if (job.provider === 'claude') {
    const {runClaude} = await import('./claude-project.mjs');
    await runClaude({job,instructions,tools:workerTools,inbox,invoke,finished:()=>finished,emit,signal});
    return;
  }
  const input = [{role:'developer',content:[{type:'input_text',text:instructions}]},
    {role:'user',content:[{type:'input_text',text:JSON.stringify(job)}]}];
  let reminders = 0;
  while (!finished) {
    for (const text of await inbox()) input.push({role:'user',content:[{type:'input_text',text}]});
    const response = await infer(input,{model:job.model,effort:job.effort,definitions:workerTools,signal,namespace:'project'});
    emit({type:'system',subtype:'provider_usage',model:response.model,purpose:'worker',usage:response.usage});
    input.push(...response.output);
    const calls = response.output.filter(item=>item.type==='function_call');
    if (!calls.length) {
      if (++reminders > 2) throw new Error('Worker ended without a report');
      input.push({role:'user',content:'Call Finish to report your result or request input.'});
    }
    for (const item of calls) {
      const {images,text} = await invoke(item.name,JSON.parse(item.arguments),item.call_id);
      if (finished) return;
      const output = images ? images.map(b=>({type:'input_image',image_url:'data:'+b.mimeType+';base64,'+b.data})) : text;
      input.push({type:'function_call_output',call_id:item.call_id,output});
    }
  }
}

try {
  for await (const line of createInterface({input:process.stdin})) {
    await run(JSON.parse(line));
    emit({type:'result',subtype:'success',is_error:false});
    break;
  }
} catch(error) {
  emit({type:'result',subtype:'error',is_error:true,result:String(error.message).slice(0,340)});
  process.exitCode=1;
} finally {
  peer.destroy();
}
