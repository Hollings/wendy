// Claude Code runs outside the project with no native tools. Its only project
// interface is this per-attempt loopback MCP server, backed by the same driver
// and Docker tool sandbox as ChatGPT. Neither credential enters the sandbox.
import { spawn } from 'node:child_process';
import { randomBytes, randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const message = (text,isError=false) => ({content:[{type:'text',text}],isError});

// Stateless Streamable HTTP. Serialize tool calls so a parallel edit cannot
// race a Check or Finish, or read another tool's response from the socket.
function projectServer({tools,inbox,invoke,finished,signal}, token) {
  let pending = Promise.resolve();
  async function tool({name,arguments:args={}}) {
    if (finished() || signal.aborted) return message('Task ended.',true);
    const changes = await inbox();
    if (changes.length) return message('Tool not run. Apply and Ack before continuing.\n'+changes.join('\n'),true);
    const {text,images,isError} = await invoke(name,args,randomUUID());
    return images ? {content:images.map(({mimeType,data})=>({type:'image',mimeType,data})),isError}
      : message(text,isError);
  }

  return createServer(async (req,res)=>{
    const end = (status,body) => {
      res.writeHead(status,{'Content-Type':'application/json'});
      res.end(body===undefined ? undefined : JSON.stringify(body));
    };
    if (req.headers.authorization!=='Bearer '+token || req.headers.origin) return end(403);
    if (req.method!=='POST' || req.url!=='/mcp') return end(405);
    try {
      let size=0, chunks=[];
      for await (const chunk of req) {
        size+=chunk.length;
        if (size>4*1024*1024) return end(413);
        chunks.push(chunk);
      }
      const {id,method,params} = JSON.parse(Buffer.concat(chunks).toString());
      if (id===undefined) return end(202);
      const envelope={jsonrpc:'2.0',id};
      let result;
      if (method==='initialize') {
        result={protocolVersion:params.protocolVersion,serverInfo:{name:'wendy-project',version:'1.0.0'},
                capabilities:{tools:{}}};
      } else if (method==='ping') result={};
      else if (method==='tools/list') result={tools};
      else if (method==='tools/call') {
        pending=pending.then(()=>tool(params)).catch(error=>message(error.message,true));
        result=await pending;
      } else return end(200,{...envelope,error:{code:-32601,message:'Unknown method'}});
      end(200,{...envelope,result});
    } catch {
      end(400);
    }
  });
}

export async function runClaude(driver) {
  const {job,instructions,tools,inbox,finished,emit,signal}=driver;
  const home=await mkdtemp(join(tmpdir(),'wendy-claude-'));
  const token=randomBytes(32).toString('hex');
  const server=projectServer(driver,token);
  let cli;
  try {
    server.listen(0,'127.0.0.1');
    await once(server,'listening');
    const config=join(home,'project.json');
    await writeFile(config,JSON.stringify({mcpServers:{project:{
      type:'http',url:'http://127.0.0.1:'+server.address().port+'/mcp',
      headers:{Authorization:'Bearer '+token}
    }}}),{mode:0o600});
    const corrections=await inbox();
    const names=tools.map(t=>'mcp__project__'+t.name);
    const args=['-p','--model',job.model,'--no-session-persistence','--setting-sources','',
      '--restricted','--tools','','--disable-slash-commands','--strict-mcp-config',
      '--mcp-config',config,'--allowedTools',names.join(','),'--output-format','stream-json','--verbose',
      '--system-prompt',instructions+' Use the matching mcp__project__ tools. Finish is required. Stop after it is saved.'];
    cli=spawn('claude',args,{cwd:home,stdio:['pipe','pipe','ignore'],env:{
      PATH:process.env.PATH, HOME:home, LANG:'C.UTF-8', DISABLE_AUTOUPDATER:'1',
      CLAUDE_CODE_OAUTH_TOKEN:process.env.CLAUDE_CODE_OAUTH_TOKEN,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC:'1', ENABLE_TOOL_SEARCH:'false'
    }});
    const exited=once(cli,'close');
    const stop=()=>cli.kill('SIGTERM');
    signal.addEventListener('abort',stop,{once:true});
    if (signal.aborted) stop();
    cli.stdin.on('error',()=>{}); // An early CLI exit is reported below.
    cli.stdin.end(JSON.stringify({...job,corrections}));
    let error;
    for await (const line of createInterface({input:cli.stdout,crlfDelay:Infinity})) {
      let event;
      try {event=JSON.parse(line);} catch {continue;}
      if (event.type==='system' && event.subtype==='init') {
        if (!names.every(name=>event.tools?.includes(name)) ||
            event.tools.some(name=>!names.includes(name) && !['ToolSearch','ListMcpResourcesTool','ReadMcpResourceTool'].includes(name))) {
          error='Claude project tools did not initialize in isolation.';
          stop();
        }
      } else if (event.type==='result') {
        emit({type:'system',subtype:'provider_usage',model:job.model,purpose:'worker',usage:event.usage});
        if (event.is_error) error='Claude Code returned an error ('+event.subtype+').';
      }
    }
    const [code]=await exited;
    signal.removeEventListener('abort',stop);
    if (!finished()) throw new Error(error || 'Claude Code stopped without Finish (exit '+code+').');
  } finally {
    if (cli && cli.exitCode===null && cli.signalCode===null) cli.kill('SIGKILL');
    server.close();
    server.closeAllConnections();
    await rm(home,{recursive:true,force:true});
  }
}
