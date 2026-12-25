import { eventText, eventTitle, isError, taskPhase } from './timeline.js'
import { parseFrame, shortModel } from './events.js'

export const HOUR = 3600000
export const stamp = value => Date.parse(value) || 0
export const isOpen = task => !['succeeded','failed','cancelled','timed_out','interrupted'].includes(taskPhase(task))
export const taskName = task => task.project_name || task.project || task.id
export const modelName = model => model ? shortModel(model).replace(/^gpt-([\d.]+)-(astra|sol).*$/i,'$2 $1')
  .replace(/^(opus|sonnet|haiku)-(\d+)-(\d+)$/i,'$1 $2.$3').replace(/^./,c=>c.toUpperCase()) : ''
export const countLabel = item => item?.count == null ? '' : (item.partial ? '≥' : '') + item.count + (item.count === 1 ? ' event' : ' events')
export function duration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return ''
  const s = Math.floor(ms/1000)
  return s >= 3600 ? Math.floor(s/3600)+'h '+Math.floor(s/60)%60+'m' :
    s >= 60 ? Math.floor(s/60)+'m '+s%60+'s' : s+'s'
}
export function boardRows(tasks, now, channel='all') {
  const filtered = tasks.filter(t=>channel==='all'||t.channel===channel)
  const open = filtered.filter(isOpen).sort((a,b)=>Number(a.phase==='needs_input')-Number(b.phase==='needs_input') || stamp(b.created_at)-stamp(a.created_at))
  const recent = filtered.filter(t=>!isOpen(t)&&t.finished&&now>=stamp(t.finished)&&now-stamp(t.finished)<HOUR)
    .sort((a,b)=>stamp(b.finished)-stamp(a.finished))
  return {filtered, open, recent}
}
export function groupSessions(tasks) {
  const groups=new Map()
  for(const t of [...tasks].sort((a,b)=>stamp(b.updated_at)-stamp(a.updated_at))) {
    if(!t.project)continue
    if(!groups.has(t.project))groups.set(t.project,[])
    groups.get(t.project).push(t)
  }
  return [...groups.values()]
}
export const compact = (text,n=210) => {
  const t=String(text||'').replace(/\s+/g,' ').trim()
  return t.length>n?t.slice(0,n-1)+'…':t
}
export function eventLine(row) {
  const subtype=row.sourceFrame?.event?.subtype
  if(subtype==='provider_usage')return ['Model request',modelName(row.sourceFrame.event.model)]
  return [eventTitle(row),eventText(row)||row.output?.content||'']
}
export function activityRows(timeline, tasks, messages, mode, channel, channels, query) {
  const byId=new Map(tasks.map(t=>[t.id,t]))
  const rows=[], groups=new Map()
  const all=mode==='raw', issues=mode==='issues', needle=query.trim().toLowerCase()
  const matches=(...parts)=>!needle||parts.join(' ').toLowerCase().includes(needle)
  if(!all)for(const t of tasks){
    if(issues&&!['needs_input','failed','timed_out','interrupted'].includes(t.phase))continue
    if(!matches(t.title,t.summary,taskName(t),t.id,t.remote,t.model,t.phase,t._channel))continue
    rows.push({kind:'task',task:t,id:t.key,ts:stamp(t.created_at)})
  }
  if(!issues)for(const m of messages){
    if((channel==='all'||m.channel===channel)&&matches(m.author,m.text,channels[m.channel]))
      rows.push({...m,kind:'incoming',id:'message:'+m.id})
  }
  for(const row of timeline){
    const task=byId.get(row.bead_id)
    const cid=task?.channel||row.channel_id
    if(channel!=='all'&&cid!==channel)continue
    const error=isError(row)
    if(issues&&!error)continue
    if(row.bead_id&&!all&&!error&&!needle)continue
    if(!all&&!error&&!needle&&['thinking','session_start','session_end','rate_limit','result','speech','background_tasks'].includes(row.kind))continue
    if(!all&&!error&&!needle&&row.flavor==='msgs')continue
    const [title,text]=eventLine(row)
    if(needle&&!matches(title,text,row.output?.content,row.model,row.toolUseId,row.session_id,row.bead_id,channels[cid],JSON.stringify(row.input)))continue
    if(!all&&!error&&!needle&&row.kind==='tool'){
      if(/^\s*wtask\s+(?:new|send|start|sessions|list|latest|show|result|remotes|routes)\b/.test(row.input?.command||''))continue
      const id='group:'+row.turnId
      if(!groups.has(id)){
        const group={kind:'group',id,ts:row.ts,channel:cid,items:[]}
        groups.set(id,group);rows.push(group)
      }
      groups.get(id).items.push(row)
      continue
    }
    if(!all&&!error&&!needle&&!['discord','nudge','notification','compact','task'].includes(row.kind))continue
    rows.push({kind:'event',id:row.id,ts:row.ts,channel:cid,row,title,text,error})
  }
  return rows.sort((a,b)=>a.ts-b.ts)
}

// Preserve one row per saved record and keep cursor identity across overlapping reads.
export function logRecord(frame,task,attempt){
  const id=attempt+':'+frame.cursor
  const raw={...frame,bead_id:task.id,attempt_id:attempt,timestamp_estimated:!frame.ts}
  const events=parseFrame(raw,id)
  const row=events[0]
  const [label,summary]=row?eventLine(row):[frame.event.type,'']
  return {id,cursor:frame.cursor,label,summary:compact(summary,145),error:events.some(isError),
    detail:events.map(e=>e.input?JSON.stringify(e.input,null,2):eventLine(e)[1]).filter(Boolean).join('\n')||JSON.stringify(frame.event,null,2),raw}
}
export function mergeRecords(previous, incoming){
  const known=new Map(previous.map(e=>[e.cursor,e]))
  for(const record of incoming)known.set(record.cursor,record)
  return [...known.values()].sort((a,b)=>a.cursor-b.cursor)
}
