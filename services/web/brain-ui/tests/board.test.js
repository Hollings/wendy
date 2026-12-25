import test from 'node:test'
import assert from 'node:assert/strict'
import { activityRows, boardRows, groupSessions, HOUR, logRecord, mergeRecords } from '../src/board.js'

const now=Date.parse('2026-12-15T00:07:00Z')
const demo=(id,age,phase='succeeded')=>({id,key:'chat:'+id,channel:'1',phase,project:'s-a',created_at:new Date(now-age-6000).toISOString(),
  updated_at:new Date(now-age).toISOString(),finished:phase==='succeeded'?new Date(now-age).toISOString():null})

test('open count, recent finishes across midnight, retry and scope',()=>{
  const rows=[demo('expired',HOUR),demo('latest',12),demo('old',HOUR-1),demo('waiting',3*HOUR,'needs_input'),
    {...demo('other',0),channel:'2'},demo('running',5,'running')]
  const result=boardRows(rows,now,'1')
  assert.deepEqual(result.recent.map(t=>t.id),['latest','old'])
  assert.deepEqual(result.open.map(t=>t.id),['running','waiting'])
  assert.equal(result.filtered.length,5)
  assert.equal(boardRows([{...rows[1],phase:'queued'}],now).recent.length,0)
  assert.equal(groupSessions([...result.filtered,{...rows[1],project:null}])[0].length,5)
})

test('activity groups inline calls, keeps errors, filters channels and searches raw tool content',()=>{
  const call={kind:'tool',tool:'Bash',input:{command:'echo hello'},turnId:'turn',ts:now,channel_id:'1'}
  const timeline=[{...call,id:'a'},{...call,id:'b'},{...call,id:'c',output:{isError:true,content:'failed'}},{...call,id:'d',channel_id:'2'}]
  const rows=(mode,query='')=>activityRows(timeline,[],[],mode,'1',{},query)
  assert.equal(rows('summary')[0].items.length,2)
  assert.deepEqual(rows('issues').map(r=>r.id),['c'])
  assert.equal(rows('raw','hello').length,3)
  assert.equal(rows('summary','failed').length,1)
})

test('saved record IDs use the attempt and byte offset, even for identical frames',()=>{
  const entry=(cursor,id='1')=>logRecord({cursor,event:{type:'system',subtype:'provider_usage'}},{id:'test'},id)
  assert.notEqual(entry(1).id,entry(1,'2').id)
  assert.deepEqual(mergeRecords([entry(10),entry(20)],[entry(1),entry(10)]).map(x=>x.cursor),[1,10,20])
})
