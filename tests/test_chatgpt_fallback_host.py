"""Run the real fallback JSONL host with mocked network and real file tools."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

NODE = shutil.which("node") or ("C:/nvm4w/nodejs/node.exe" if Path("C:/nvm4w/nodejs/node.exe").exists() else None)


@pytest.mark.skipif(not NODE, reason="Node required")
@pytest.mark.parametrize("remote", [False, True])
def test_project_deployment_scope(tmp_path, remote):
    """Capture the driver's first request after the tools handshake, without a model or SSH."""
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"client_id": "test-client", "access_token": "test-access",
                                "refresh_token": "test-refresh", "expires_at": int(time.time()*1000)+3600000,
                                "scopes": ["chatgpt.tokens.use.direct"]}))
    mock = tmp_path / "mock.mjs"
    mock.write_text("""
globalThis.fetch = async (url, options) => {
  if (url.endsWith('/api/tasks')) return Response.json({messages:[], saved:true});
  const {input} = JSON.parse(options.body);
  console.log(JSON.stringify({type:'capture', input}));
  const call = {type:'function_call',call_id:'stop',name:'Finish',
                arguments:JSON.stringify({outcome:'needs_input',summary:'test',memory:''})};
  return new Response('data: '+JSON.stringify({type:'response.completed',response:{output:[call]}})+'\\n\\n');
};
""")
    worker = Path(__file__).resolve().parents[1] / "services/chatgpt-fallback/worker.mjs"
    launcher = """
const child = require('node:child_process').spawn(process.execPath,
  ['--import',process.argv[1],process.argv[2]],{stdio:['pipe','inherit','inherit','pipe']});
const job = JSON.parse(process.argv[3]);
child.stdio[3].write(JSON.stringify({ready:true,remote:!!job.remote})+'\\n');
child.stdin.end(JSON.stringify(job)+'\\n');
child.on('exit',code=>process.exitCode=code);
"""
    job = dict(workspace=str(tmp_path), request="Deploy the approved update and verify it.",
               history=[{"result": "Deployment prohibited by project permissions."}])
    if remote:
        job["remote"] = "lab"
    result = subprocess.run([NODE, "-e", launcher, mock.as_uri(), str(worker), json.dumps(job)],
                            env=dict(os.environ, WENDY_CHATGPT_AUTH_FILE=str(auth), WENDY_TOOLS_FD="3"),
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, (result.stderr, result.stdout)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    policy, request = next(e["input"] for e in events if e["type"] == "capture")
    assert policy["role"] == "developer" and request["role"] == "user"
    assert json.loads(request["content"][0]["text"])["history"] == job["history"]
    instructions = policy["content"][0]["text"]
    assert "Past reports and refusals do not set permissions" in instructions
    assert "Only Wendy may message chat or publish sites and games" in instructions
    assert "chat, deployment or other workers" not in instructions
    assert ("deploy or restart software when explicitly requested" in instructions) == remote
    if remote:
        assert "attached SSH target only" in instructions and "verify the live result" in instructions
        assert "Never search for keys, change access, or try other logins" in instructions
    else:
        assert "Do not deploy or connect to remote machines" in instructions


@pytest.mark.skipif(not NODE, reason="Node required")
@pytest.mark.parametrize("scenario", ["tools", "quota", "prose", "incremental", "long_turn", "astra"])
def test_jsonl_host_keeps_plan_auth_and_tool_protocol(tmp_path, scenario):
    auth=tmp_path/"auth.json"
    auth.write_text(json.dumps({"client_id":"test-client","access_token":"test-access",
                               "refresh_token":"test-refresh","expires_at":int(time.time()*1000)+3600000,
                               "scopes":["chatgpt.tokens.use.direct"]}))
    loader=tmp_path/"mock.mjs"
    loader.write_text("""
let requests=0;
const reply=value=>new Response(JSON.stringify(value),{status:200,headers:{'content-type':'application/json'}});
globalThis.fetch=async(url,options)=>{
 const body=JSON.parse(options.body??'{}');
 if(url.includes('/api/message_delivery')){
  if(process.env.SCENARIO==='long_turn'&&requests===10&&body.hook==='Stop')
   return reply({observation:'Late message delivered at Stop',delivery_id:'late'});
  return reply({});
 }
 if(url.includes('/api/send_message')){
  if(body.content!=='READY')throw new Error('Private prose leaked');
  return reply({message_id:'confirmed'});
 }
 if(url!=='https://api.openai.com/v1/responses')throw new Error('Unexpected endpoint');
 if(options.headers.authorization!=='Bearer test-access')throw new Error('Not subscription auth');
 const trial=process.env.SCENARIO==='astra';
 if(body.model!==(trial?'gpt-6.3-astra':'gpt-6.1-sol')||body.reasoning?.effort!==(trial?'low':'medium')||
    body.store!==false||body.stream!==true||body.max_output_tokens)
  throw new Error('Invalid plan payload');
 requests++;
 if(process.env.SCENARIO==='quota')return new Response('{}',{status:429});
 let output;
 if(process.env.SCENARIO==='long_turn'&&requests<=10){
  if(requests===10)
   output=[{type:'function_call',call_id:'finish',name:'FinishTurn',namespace:'wendy_fallback',arguments:'{}'}];
  else
   output=[{type:'function_call',call_id:'write-'+requests,name:'Write',namespace:'wendy_fallback',
            arguments:JSON.stringify({file_path:process.env.ARTIFACT,content:'verified'})}];
 }
 else if(requests===1&&process.env.SCENARIO==='prose')
  output=[{type:'message',role:'assistant',content:[{type:'output_text',text:'PRIVATE PROSE'}]}];
 else if(requests===1)
  output=[{type:'function_call',call_id:'write',name:'Write',namespace:'wendy_fallback',
           arguments:JSON.stringify({file_path:process.env.ARTIFACT,content:'verified'})}];
 else{
  if(process.env.SCENARIO==='tools'&&!body.input.some(i=>i.type==='function_call_output'&&i.call_id==='write'))
   throw new Error('Missing prior tool result');
  if(process.env.SCENARIO==='long_turn'&&!body.input.some(i=>i.content?.[0]?.text==='Late message delivered at Stop'))
   throw new Error('Missed the controller Stop observation');
  output=[{type:'function_call',call_id:'send',name:'SendMessage',namespace:'wendy_fallback',
           arguments:JSON.stringify({content:'READY'})}];
 }
 let data='';
 if(process.env.SCENARIO==='incremental'){
  data=output.map((item,output_index)=>'data: '+JSON.stringify({type:'response.output_item.done',item,output_index})+'\\n\\n').join('');
  output=[];
 }
 data+='data: '+JSON.stringify({type:'response.completed',response:{
   model:body.model,output,usage:{input_tokens:10,output_tokens:3}}})+'\\n\\n';
 const bytes=new TextEncoder().encode(data);
 return new Response(new ReadableStream({start(c){
  for(let n=0;n<bytes.length;n+=7)c.enqueue(bytes.slice(n,n+7));c.close();
 }}));
};
""")
    repo=Path(__file__).resolve().parents[1]
    artifact=tmp_path/"artifact.txt"
    init={"sessionId":"fallback-session","channelId":"42","storePath":str(tmp_path/"archive"),
          "model":"gpt-6.1-sol","systemPrompt":"Respond through SendMessage.",
          "tools":{"cwd":str(tmp_path),"readableRoots":[str(tmp_path)],"writableRoots":[str(tmp_path)],
                   "toolEnv":{"WENDY_PROXY_URL":"http://test","WENDY_API_TOKEN":"scoped","WENDY_CHANNEL_ID":"42"}}}
    if scenario == "astra":
        init.update(model="gpt-6.3-astra", effort="low")
    commands=[{"type":"init","init":init},{"type":"turn","prompt":"Read messages and reply"}]
    env=dict(os.environ,WENDY_CHATGPT_AUTH_FILE=str(auth),SCENARIO=scenario,ARTIFACT=str(artifact))
    result=subprocess.run([NODE,"--import",loader.as_uri(),str(repo/"services/chatgpt-fallback/host.mjs")],
                          input="".join(json.dumps(c)+"\n" for c in commands),text=True,
                          capture_output=True,env=env,timeout=20)
    events=[json.loads(line) for line in result.stdout.splitlines()]
    assert events,(result.stdout,result.stderr)
    assert events[0]["model"] == init["model"]
    assert events[0]["effort"] == ("low" if scenario == "astra" else "medium")
    final=events[-1]
    assert final["type"]=="result"
    if scenario=="quota":
        assert final["is_error"] and "HTTP 429" in final["result"]
        assert not artifact.exists()
    else:
        assert result.returncode==0,(result.stdout,result.stderr)
        assert final["subtype"]=="success"
        assert final["usage"]["input_tokens"] == (110 if scenario == "long_turn" else 20)
        if scenario in ("tools", "long_turn"):
            assert artifact.read_text() == "verified"
    assert "test-access" not in result.stdout and "test-refresh" not in result.stdout

