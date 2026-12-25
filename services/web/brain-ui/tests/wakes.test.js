import test from 'node:test'
import assert from 'node:assert/strict'
import { cadence, matchesWake, selectedWake, wakeRows, wakeTiming } from '../src/wakes.js'

const reminder = {channel:'1', name:'build', message:'Check output', ts:100000, interval:3600}
const scheduled = [reminder, {...reminder, channel:'2'}, {...reminder, name:'once', ts:90000, interval:null}]
const history = [
  {...reminder, ts:20000, id:1, handled:true},
  {...reminder, ts:60000, id:3, handled:false, failed:true},
  {...reminder, ts:30000, id:2, handled:true, failed:true},
  {...reminder, ts:70000, id:4, handled:false},
]

test('wake order, channel scope, status, and search', () => {
  const rows = wakeRows({scheduled, history}, '1', {'1':'chat'})
  assert.deepEqual(rows.active.map(w=>w.ts), [60000,70000,90000,100000])
  assert.deepEqual(rows.history.map(w=>w.state), ['pending','retry','recovered','handled'])
  assert.equal(rows.history.filter(w=>matchesWake(w,'recover')).length, 1)
  assert.ok(rows.active.every(w=>matchesWake(w,'chat') && matchesWake(w,'output')))
  assert.equal(rows.active.filter(w=>matchesWake(w,'every 1h')).length, 1)
  assert.equal(new Set(wakeRows({scheduled,history},'all',{}).active.map(w=>w.id)).size,5)
  assert.deepEqual(wakeRows(null,'1',{}), {active:[],history:[]})
})

test('follow the selected schedule through firing, retry, recovery and replacement', () => {
  const selected = wakeRows({scheduled},'1',{}).active[1]
  const fired = {...reminder, id:8, handled:false, failed:true}
  const update = (changes={}, schedules=[]) => wakeRows({history:[{...fired,...changes}],scheduled:schedules},'1',{})
  assert.equal(selectedWake(update(),selected).state,'retry')
  assert.equal(selectedWake(update({handled:true}),selected).state,'recovered')
  assert.equal(selectedWake(update({channel:'2'}),selected).state,'removed')
  assert.equal(selectedWake(update({message:'Other'}),selected).state,'removed')
  assert.equal(selectedWake(update({},[{...reminder,ts:3700000}]),selected).ts,3700000)
  assert.equal(selectedWake(update({handled:true}),update().history[0]).state,'recovered')
})

test('recurrence and server-relative times', () => {
  assert.equal(cadence(null),'Once')
  assert.equal(cadence(86400),'Every 1d')
  assert.equal(cadence(3631),'Every 1h 31s')
  const wake = {...reminder,state:'scheduled'}
  assert.equal(wakeTiming(wake, 30000),'In 1m 10s')
  assert.equal(wakeTiming(wake, 100000),'Due now')
})
