"""Full project driver against a local Claude Code stand-in, no credentials or network services."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node") or ("C:/nvm4w/nodejs/node.exe" if Path("C:/nvm4w/nodejs/node.exe").exists() else None)


@pytest.mark.skipif(not NODE, reason="Node required")
def test_claude_uses_only_project_tools_and_shared_checks(tmp_path):
    driver = Path(__file__).resolve().parents[1] / 'services/chatgpt-fallback/worker.mjs'
    mock = tmp_path / 'mock.mjs'
    mock.write_text(r"""
import assert from 'node:assert/strict';
import child from 'node:child_process';
import {syncBuiltinESMExports} from 'node:module';
import {fileURLToPath} from 'node:url';
const spawn=child.spawn;
child.spawn=(command,args,options)=>{
  assert.equal(command,'claude');
  assert.equal(options.env.WENDY_TASK_TOKEN,undefined);
  assert.equal(options.env.WENDY_CHATGPT_AUTH_FILE,undefined);
  assert.equal(options.env.CLAUDE_CODE_OAUTH_TOKEN,'test-claude');
  assert.equal(args[args.indexOf('--tools')+1],'');
  assert.equal(args[args.indexOf('--model')+1],'sonnet');
  assert.ok(args.includes('--restricted') && args.includes('--strict-mcp-config'));
  return spawn(process.execPath,[fileURLToPath(new URL('./fixture.mjs',import.meta.url)),...args],
               {...options,stdio:['pipe','pipe','inherit']});
};
syncBuiltinESMExports();
let reads=0,acked=false;
globalThis.fetch=async (url,{body,headers})=>{
  assert.match(url,/^http:\/\/127.0.0.1:\d+\/api\/tasks$/);
  assert.equal(headers.authorization,'Bearer test-task');
  const request=JSON.parse(body);
  switch(request.command) {
    case 'inbox':return Response.json({messages:++reads>=3 && !acked ? [{id:7,text:'Retest'}] : []});
    case 'ack':acked=request.message_id===7;return Response.json({acknowledged:7});
    case 'finish':
      assert.equal(acked,true);
      assert.deepEqual(request.report.verification,['final (exit 0)']);
      console.log(JSON.stringify({type:'saved',report:request.report}));
      return Response.json({saved:true});
    default:throw new Error('Unexpected controller command');
  }
};
""")
    (tmp_path / 'fixture.mjs').write_text(r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
let input='';
for await (const chunk of process.stdin) input+=chunk;
const job=JSON.parse(input);
assert.equal(job.history.history[0].decisions,'prior decision');
assert.equal(job.checkpoint,'recover me');
const config=JSON.parse(readFileSync(process.argv[process.argv.indexOf('--mcp-config')+1]));
const {url,headers}=config.mcpServers.project;
async function rpc(method,params={},authorized=true) {
  const response=await fetch(url,{method:'POST',headers:authorized?headers:{},
     body:JSON.stringify({jsonrpc:'2.0',id:1,method,params})});
  if (!authorized) return response.status;
  assert.equal(response.status,200);
  return (await response.json()).result;
}
assert.equal(await rpc('tools/list',{},false),403);
const tools=(await rpc('tools/list')).tools.map(t=>t.name);
assert.deepEqual(tools,['Bash','Read','Write','Edit','Check','Recall','Checkpoint','Ack','Finish']);
console.log(JSON.stringify({type:'system',subtype:'init',tools:tools.map(t=>'mcp__project__'+t)}));
const call=(name,args)=>rpc('tools/call',{name,arguments:args});
const finish=()=>call('Finish',{outcome:'succeeded',summary:'done',memory:'preserved'});
assert.ok(!(await call('Check',{command:'test',label:'before'})).isError);
const interrupted=await finish();
assert.match(interrupted.content[0].text,/Retest/);
await call('Ack',{message_id:7});
assert.ok((await finish()).isError);
await call('Check',{command:'test',label:'after correction'});
await call('Write',{file_path:'file',content:'data'});
assert.ok((await finish()).isError);
await call('Check',{command:'test',label:'final'});
assert.ok(!(await finish()).isError);
console.log(JSON.stringify({type:'result',is_error:false,usage:{output_tokens:5}}));
""")
    launcher = r"""
const child=require('node:child_process').spawn(process.execPath,
 ['--import',process.argv[1],process.argv[2]],{stdio:['pipe','inherit','inherit','pipe']});
setTimeout(()=>child.kill(),8000).unref();
// Windows child process pipes are one-way. Supply the handshake, three
// successful checks and one edit in the order the driver will read them.
child.stdio[3].write('{"ready":true,"remote":false}\n' +
  '{"success":true,"data":{"exit_code":0}}\n'.repeat(4));
child.stdin.end(JSON.stringify({provider:'claude',model:'sonnet',workspace:'/tmp',project:'demo',
   history:{history:[{decisions:'prior decision'}]},checkpoint:'recover me',request:'Test'})+'\n');
child.on('exit',code=>process.exitCode=code??1);
"""
    result = subprocess.run([NODE, '-e', launcher, mock.as_uri(), str(driver)], capture_output=True, text=True,
                            env=dict(os.environ, WENDY_TOOLS_FD='3', WENDY_PROXY_PORT='8945',
                                     WENDY_TASK_TOKEN='test-task', CLAUDE_CODE_OAUTH_TOKEN='test-claude',
                                     WENDY_CHATGPT_AUTH_FILE='should-not-forward'), timeout=25)
    if result.returncode:
        pytest.fail(result.stdout[-900:] + result.stderr[-900:])
    events = [json.loads(s) for s in result.stdout.splitlines()]
    assert [e['message']['content'][0]['name'] for e in events if e['type']=='assistant'] == [
        'Check', 'Ack', 'Finish', 'Check', 'Write', 'Finish', 'Check', 'Finish']
    assert [e['report']['memory'] for e in events if e['type'] == 'saved'] == ['preserved']
    assert events[-1]['subtype'] == 'success'
