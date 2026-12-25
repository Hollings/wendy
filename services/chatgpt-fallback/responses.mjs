import { credentialResolver } from './auth.mjs';

export async function infer(input, {model, effort, definitions, signal, namespace}) {
  const resolve = credentialResolver(process.env.WENDY_CHATGPT_AUTH_FILE);
  for (let attempt = 0; attempt < 2; attempt++) {
    const {token} = await resolve({forceRefresh: attempt > 0, signal: signal});
    const response = await fetch('https://api.openai.com/v1/responses', {
      method: 'POST', signal: AbortSignal.any([signal, AbortSignal.timeout(120000)]),
      headers: {authorization: 'Bearer ' + token, 'content-type': 'application/json'},
      body: JSON.stringify({model: model, store: false, stream: true,
        include: ['reasoning.encrypted_content'], reasoning: {effort: effort},
        input, tools: [{type: 'namespace', name: namespace,
          description: 'Wendy workspace tools',
          tools: definitions.map(t => ({
            type:'function',name:t.name,description:t.description,parameters:t.inputSchema,strict:false}))}]}),
    });
    if (response.status === 401 && attempt === 0) { await response.body?.cancel(); continue; }
    if (!response.ok) {
      await response.body?.cancel();
      throw new Error('ChatGPT subscription request failed (HTTP ' + response.status + ')');
    }
    let pending = '';
    const decoder = new TextDecoder();
    let completed;
    const streamedItems=new Map();
    for await (const chunk of response.body) {
      pending += decoder.decode(chunk,{stream:true});
      let index;
      while ((index=pending.indexOf('\n')) >= 0) {
        const line=pending.slice(0,index).trimEnd(); pending=pending.slice(index+1);
        if (!line.startsWith('data: ') || line === 'data: [DONE]') continue;
        const event=JSON.parse(line.slice(6));
        if (event.type === 'response.output_item.done') streamedItems.set(event.output_index,event.item);
        if (event.type === 'response.completed') completed=event.response;
        if (event.type === 'response.failed' || event.type === 'error')
          throw new Error('ChatGPT inference failed: ' + (event.response?.error?.message ?? event.message ?? 'stream error'));
      }
    }
    if (!completed) throw new Error('ChatGPT stream ended before completion');
    // Plan streams can omit output from the terminal response; completed item
    // events remain the authoritative output in that case.
    if (!completed.output?.length)
      completed.output=[...streamedItems.entries()].sort((a,b)=>a[0]-b[0]).map(([,item])=>item);
    return completed;
  }
  throw new Error('ChatGPT sign-in needs renewal');
}

