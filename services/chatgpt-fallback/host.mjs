import { createInterface } from 'node:readline';
import { mkdir, appendFile } from 'node:fs/promises';
import { join } from 'node:path';
import { infer } from './responses.mjs';
import { WendyTools, definitions } from './tools.mjs';

const emit = value => process.stdout.write(JSON.stringify(value) + '\n');
let init, tools;
const abort = new AbortController();
const cancel = () => { abort.abort(); tools?.cancel(); };
process.on('SIGTERM', () => { cancel(); process.stdin.destroy(); });
process.on('SIGINT', () => { cancel(); process.stdin.destroy(); });

async function delivery(hook, input) {
  const env=init.tools.toolEnv;
  const request = async body => {
    const response=await fetch(env.WENDY_PROXY_URL+'/api/message_delivery',{
      method:'POST',headers:{authorization:'Bearer '+env.WENDY_API_TOKEN,'content-type':'application/json'},
      body:JSON.stringify(body),signal:AbortSignal.any([abort.signal,AbortSignal.timeout(3000)])});
    return response.ok ? await response.json() : {};
  };
  try {
    const observed=await request({hook});
    if (!observed.observation) return false;
    input.push({role:'user',content:[{type:'input_text',text:observed.observation}]});
    if (observed.delivery_id) await request({ack:observed.delivery_id});
    return true;
  } catch (error) {
    if (abort.signal.aborted) throw error;
    return false;
  }
}

async function turn(prompt) {
  const input=[{role:'developer',content:[{type:'input_text',text:init.systemPrompt}]},
               {role:'user',content:[{type:'input_text',text:prompt}]}];
  const usage={input_tokens:0,output_tokens:0,cache_read_input_tokens:0};
  let correction=false;
  tools.beginTurn();
  const audit=async record => appendFile(join(init.storePath,'episodes.jsonl'),
    JSON.stringify({ts:Date.now(),...record})+'\n',{mode:0o600});
  await audit({type:'turn_started',prompt});
  await delivery('UserPromptSubmit',input);
  // The Python controller owns the turn deadline and cancels this process.
  while (!abort.signal.aborted) {
    const response=await infer(input,{model:init.model,effort:init.effort,signal:abort.signal,
      namespace:'wendy_fallback', definitions:definitions.filter(t => t.name !== 'WebSearch')});
    usage.input_tokens += response.usage?.input_tokens ?? 0;
    usage.output_tokens += response.usage?.output_tokens ?? 0;
    usage.cache_read_input_tokens += response.usage?.input_tokens_details?.cached_tokens ?? 0;
    await audit({type:'response',response});
    emit({type:'system',subtype:'provider_usage',model:response.model,purpose:'conversation',usage:response.usage});
    input.push(...response.output);
    const calls=response.output.filter(item => item.type === 'function_call');
    if (!calls.length) {
      if (correction) throw new Error('ChatGPT completed without a messaging or finish tool');
      correction=true;
      input.push({role:'user',content:[{type:'input_text',text:'Ordinary prose is private. Use SendMessage for your reply, or FinishTurn if no reply is appropriate.'}]});
      continue;
    }
    let ended=false;
    for (const call of calls) {
      emit({type:'assistant',message:{role:'assistant',content:[{
        type:'tool_use',id:call.call_id,name:call.name,input:JSON.parse(call.arguments)}]}});
      const result=ended ? {success:false,error:'Turn already finished'} :
        await tools.call(call.name,JSON.parse(call.arguments));
      // Keep images native for vision; store only a marker in the event viewer.
      const output=Array.isArray(result.data) && result.data.some(b=>b.type==='image')
        ? result.data.map(b=>b.type==='image'
          ? {type:'input_image',image_url:'data:'+b.mimeType+';base64,'+b.data}
          : {type:'input_text',text:JSON.stringify(b)})
        : JSON.stringify(result.data ?? result.error ?? '');
      input.push({type:'function_call_output',call_id:call.call_id,output});
      await audit({type:'tool_result',call_id:call.call_id,name:call.name,success:result.success,
                   data:Array.isArray(output)?'[Image viewed]':output});
      emit({type:'user',message:{role:'user',content:[{type:'tool_result',tool_use_id:call.call_id,
        content:Array.isArray(output)?'[Image viewed]':output,is_error:!result.success}]}});
      ended ||= Boolean(result.endTurn);
    }
    const observed = await delivery(ended ? 'Stop' : 'PostToolUse', input);
    if (ended && !observed) {
      await audit({type:'turn_succeeded',usage});
      emit({type:'result',subtype:'success',is_error:false,usage});
      return;
    }
  }
  abort.signal.throwIfAborted();
}

try {
  for await (const line of createInterface({input:process.stdin,crlfDelay:Infinity})) {
    const command=JSON.parse(line);
    if (command.type==='init' && !init) {
      init=command.init;
      const effort = new Map([['gpt-6.1-sol', 'medium'], ['gpt-6.3-astra', 'low']]).get(init.model);
      if (!effort || (init.effort !== undefined && init.effort !== effort))
        throw new Error('Unsupported ChatGPT model or effort');
      init.effort = effort;
      tools=new WendyTools(init.tools);
      await mkdir(init.storePath,{recursive:true,mode:0o700});
      emit({type:'system',subtype:'init',model:init.model,effort:init.effort,session_id:init.sessionId});
    } else if (command.type==='turn' && init) await turn(command.prompt);
    else throw new Error('Expected init followed by a turn');
  }
} catch(error) {
  emit({type:'result',subtype:'error',is_error:true,result:error.message});
  process.exitCode=1;
} finally { cancel(); }

