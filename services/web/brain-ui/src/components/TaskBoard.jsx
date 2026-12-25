import { memo, useCallback, useLayoutEffect, useRef, useState } from 'react'
import { compact, countLabel, duration, isOpen, modelName, stamp, taskName } from '../board'
import { phaseLabel } from '../timeline'
import { useBoardDetail } from '../useTaskBoard'
import Glyph from '../BoardIcon'
import Markdown from './Markdown'

function mark(t) {
  if(t.phase==='succeeded' && t.validation==='build-only')return ['box','orange','Build only']
  if(t.phase==='succeeded' && t.validation==='runtime-tested')return ['check','mint','Runtime tested']
  if(t.verified)return ['check','mint','Checks passed']
  const [icon,color]=({succeeded:['check','mint'],cancelled:['cancel','dim'],needs_input:['warn','orange'],
    interrupted:['warn','orange'],failed:['fail','red'],timed_out:['warn','red'],queued:['clock','muted'],
    quota_wait:['clock','orange']})[t.phase]||['active','blue']
  return [icon,color,phaseLabel(t.phase).replace(/^./,x=>x.toUpperCase())]
}
export function Status({task,small=false}){
  const [symbol,color,label]=mark(task)
  return <span className={'badge '+color} title={label} aria-label={small?label:undefined}><Glyph name={symbol}/>{!small&&label}</span>
}
export const model = task => [modelName(task.model),task.remote&&'SSH · '+task.remote].filter(Boolean).join(' · ')
export const elapsed = (task,now)=>duration((stamp(task.finished)||now)-stamp(task.created_at))
export function Changes({task}){
  const d=task.diff
  if(!d)return null
  return <span className="changes" title="Lines added and removed"><span className="mint">+{d.added}</span><span className="red">−{d.removed}</span></span>
}

export function WatchList({board,now,pick,loading,scroll,history}){
  const body=useRef(null)
  useLayoutEffect(()=>{
    const node=body.current
    node.scrollTop=scroll.current
    return ()=>{scroll.current=node.scrollTop}
  },[])
  return <div ref={body} className="ins-body watch-list">
    {board.open.map(t=>{
      const needs=t.phase==='needs_input'
      const [verb,preview]=needs?['Question',t.summary]:t.preview||[phaseLabel(t.phase),t.summary]
      return <button key={t.key} className="watch" onClick={()=>pick(t)} title="Open the full event log">
        <span className="between"><span className="with"><span className="purple ellipsis">{taskName(t)}</span><span className="small muted">#{t._channel}</span></span><Status task={t}/></span>
        <strong className="summary-title">{t.title}</strong>
        <span className={'latest'+(needs?' question':'')}><span className="snippet"><b className={needs?'orange':'blue'}>{verb}</b> {compact(preview)}</span></span>
        <span className="meta"><span>{model(t)}</span><span className="dim">·</span><span>{elapsed(t,now)}</span>
          <span className="with">{countLabel(t)||'Events'}<Glyph name="right"/></span></span>
      </button>
    })}
    {!!board.recent.length&&<h3 className="finished-title">Finished <span className="count">{board.recent.length}</span><span className="small">Last hour</span></h3>}
    {board.recent.map(t=>{
      const age=Math.floor((now-stamp(t.finished))/60000)
      return <button key={t.key} className="watch recent" onClick={()=>pick(t)} title="Open task overview">
        <Status task={t} small/><span className="finished-name">{t.title}</span>
        <span className="age" title={new Date(t.finished).toLocaleString()}>{age?age+'m ago':'just now'}</span>
        <span className="context with"><span className="ellipsis">{taskName(t)}</span><span className="dim">#{t._channel}</span><Changes task={t}/></span>
      </button>
    })}
    {!board.open.length&&!board.recent.length&&<div className="empty">{loading?'Loading tasks…':<>
      <p>No open tasks or finishes in the last hour</p>
      <button className="click" onClick={history}>View task history →</button>
    </>}</div>}
  </div>
}

function Step({label,icon,color,children}){
  return <section className="flow-step"><span className={'symbol '+color}><Glyph name={icon}/></span><h3 className="kicker">{label}</h3>{children}</section>
}
function Overview({task,detail,showLog,now}){
  const [symbol,color]=mark(task)
  const label=task.phase==='needs_input'?'Question for Wendy':isOpen(task)?'Latest activity':'Output'
  const output=detail.summary||task.summary||detail.checkpoint||task.preview?.join(' ')||phaseLabel(task.phase)
  return <div className="ins-body" tabIndex={0}>
    <div className="flow">
      <Step label="Request" icon="chat" color="blue"><p className="brief">{detail.brief||task.title}</p></Step>
      <Step label="Activity" icon="term" color="purple">
        <button className="event-link" onClick={showLog}><span className="with">{countLabel(detail)||countLabel(task)||'View log'}<Glyph name="right"/></span><Changes task={task}/><span className="muted">{elapsed(task,now)}</span></button>
      </Step>
      <Step label={detail.deliverables?.length?'Worker output':label} icon={symbol} color={color}>
        <Markdown text={output}/>
        {detail.artifacts?.map((file,i)=><details key={i} className="file"><summary className="with"><Glyph name="file"/><span className="grow">{file.split('/').pop()||file}</span><span className="muted fold"><Glyph name="right"/></span></summary><pre>{file}</pre></details>)}
        {detail.remaining?.map((text,i)=><p key={i} className="orange">{text}</p>)}
      </Step>
      {!!detail.deliverables?.length && <Step label="Build history · latest first" icon="box" color="blue">
        {detail.deliverables.map((b,i)=><details key={b.id} className="file" open={i===0}>
          <summary className="with"><span className="blue">{b.stage}</span><strong className="grow">{b.version}</strong><span className="fold"><Glyph name="right"/></span></summary>
          <p className="muted">{new Date(b.created_at).toLocaleString()}</p>
          {b.note&&<p>{b.note}</p>}
          <pre>{[b.artifact,b.revision&&'Source '+b.revision,'SHA256 '+b.sha256].filter(Boolean).join('\n')}</pre>
        </details>)}
      </Step>}
    </div>
    <details className="run-details"><summary className="with"><span className="fold"><Glyph name="right"/></span>Run details</summary>
      {detail.verified&&<div className="mint with"><Glyph name="check"/>Worker check passed</div>}
      {detail.verification?.map((text,i)=><pre key={i}>{text}</pre>)}
      {[['Submitted',task.created_at],['Started',task.started_at],['Finished',task.finished]].map(([key,date])=>date&&
        <div key={key} className="between"><span className="muted">{key}</span><time>{new Date(date).toLocaleString()}</time></div>)}
      {detail.checkpoint&&<div><span className="muted">Checkpoint</span><pre>{detail.checkpoint}</pre></div>}
    </details>
  </div>
}

const Record = memo(function Record({r,number,scroll}){
  const [expanded,setExpanded]=useState(false)
  return <details className="log-entry" data-cursor={r.cursor} onToggle={e=>{
    if(e.target===e.currentTarget)setExpanded(e.currentTarget.open)
    scroll()
  }}>
    <summary><span className="dim">{String(number).padStart(2,'0')}</span>
      <span className="info"><span className={'verb '+(r.error?'red':r.label==='Model request'?'dim':r.label==='result'?'mint':'blue')}>{r.label}</span> {r.summary}</span>
      <span className="dim fold"><Glyph name="right"/></span></summary>
    {expanded&&<><pre>{r.detail}</pre><details className="raw-record"><summary>Event data</summary><pre>{JSON.stringify(r.raw,null,2)}</pre></details></>}
  </details>
})

function Log({detail,paused}){
  const body=useRef(null),follow=useRef(true),anchor=useRef(null)
  const [atEnd,setEnd]=useState(true)
  const records=detail.records||[]
  function latest(){
    const el=body.current
    el.scrollTop=el.scrollHeight
    follow.current=true;setEnd(true)
  }
  const scroll=useCallback(()=>{
    const el=body.current
    if(!el)return
    follow.current=el.scrollHeight-el.clientHeight-el.scrollTop<12
    setEnd(follow.current)
  },[])
  useLayoutEffect(()=>{
    const el=body.current
    if(anchor.current&&detail.loadingOlder!==true){
      const [cursor,top]=anchor.current
      const row=el.querySelector('[data-cursor="'+cursor+'"]')
      if(row)el.scrollTop+=row.getBoundingClientRect().top-top
      anchor.current=null;scroll()
    }else if(follow.current)latest()
  },[records.length,detail.before,detail.loadingOlder])
  function earlier(){
    const first=body.current.querySelector('[data-cursor]')
    if(first)anchor.current=[first.dataset.cursor,first.getBoundingClientRect().top]
    follow.current=false
    detail.loadEarlier()
  }
  return <>
    <div className="ins-body log" ref={body} tabIndex={0} onScroll={scroll}>
      {!!detail.before&&<button className="click pad" onClick={earlier} disabled={detail.loadingOlder}>{detail.loadingOlder?'Loading…':'↑ Load earlier events'}</button>}
      {detail.skipped&&<p className="muted pad">An oversized record was skipped.</p>}
      {!records.length&&!detail.loading&&<div className="empty">{detail.missing?'No saved log for this attempt.':'No events on this page yet.'}</div>}
      {records.map((r,i)=><Record key={r.id} r={r} scroll={scroll}
        number={i+1+(detail.partial?0:Math.max(0,(detail.count||0)-records.length))}/>)}
    </div>
    <div className="log-foot between"><span className="muted">{records.length} loaded{detail.before?' · earlier events available':''}</span>
      {atEnd?<span className="muted">{paused?'Paused':'Latest'}</span>:<button className="click" onClick={latest}>↓ Latest</button>}
    </div>
  </>
}

export function TaskDetail({task,tasks,pick,onLogout,paused,now,openProject}){
  const [tab,setTab]=useState(isOpen(task)?'events':'overview')
  const [attempt,setAttempt]=useState('')
  const detail=useBoardDetail(task,attempt,paused,onLogout)
  const previous=attempt&&detail.attempts?.find(a=>a.id===attempt)
  const history=tasks.filter(t=>t.project?t.project===task.project:t.key===task.key)
  return <>
    <div className="inspect-heading">
      {task.project&&<button className="click with small" onClick={()=>openProject(task.project)}><Glyph name="folder"/>{taskName(task)}<Glyph name="right"/></button>}
      <h2 className="ins-title">{task.title}</h2>
      <div className="between"><Status task={task}/><span className="small muted">{model(task)} · #{task._channel}</span></div>
    </div>
    <div className="tabs subtabs">{['overview','events','session'].map(k=>
      <button key={k} className={'tab '+(k===tab?'on':'')} aria-pressed={k===tab} onClick={()=>{if(k!=='events')setAttempt('');setTab(k)}}>
        {k[0].toUpperCase()+k.slice(1)}{k==='events'&&<span>{detail.count??task.count??''}</span>}</button>)}</div>
    {tab==='events'&&(attempt||detail.attempts?.length>1)&&<label className="attempt-switch">Attempt
      <select value={attempt} onChange={e=>setAttempt(e.target.value)}>
        <option value="">Current</option>
        {detail.attempts?.filter(a=>a.id!==task.attempt_id).map(a=><option key={a.id} value={a.id}>{a.status} · {modelName(a.model)} · {new Date(a.started_at).toLocaleString()}</option>)}
        {attempt&&!previous&&<option value={attempt}>Loading…</option>}
      </select></label>}
    {detail.error&&<p className="pad red" role="alert">{detail.error}</p>}
    {detail.loading&&<div className="pad muted" role="status">Loading task…</div>}
    {tab==='events'?<Log key={attempt||task.attempt_id} detail={detail} paused={paused}/>:
      tab==='overview'?<Overview task={task} detail={detail} now={now} showLog={()=>setTab('events')}/>:
      <div className="ins-body">{!task.project&&<p className="pad muted">No linked project session.</p>}
      {history.map(t=><button key={t.key} className={'side-item '+(task.key===t.key?'sel':'')} onClick={()=>task.key===t.key?setTab('overview'):pick(t)}>
        <span className="between"><Status task={t}/><span className="dim small">{new Date(t.created_at).toLocaleDateString()}</span></span>
        <div className="body-text">{t.title}</div><div className="small muted">{model(t)} · {t.id}</div>
      </button>)}</div>}
  </>
}
