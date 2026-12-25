import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { signOut } from '../auth'
import { useBrainStore } from '../useBrainStore'
import { useTaskBoard } from '../useTaskBoard'
import { contextWindowFor, formatTokens } from '../events'
import { buildTimeline, eventText, eventTitle } from '../timeline'
import { activityRows, boardRows, compact, countLabel, groupSessions, isOpen, modelName, stamp, taskName } from '../board'
import { Changes, elapsed, model, Status, TaskDetail, WatchList } from './TaskBoard'
import { matchesWake, selectedWake, wakeRows } from '../wakes'
import { WakeDetail, WakeRow } from './WakeBoard'
import Inspector from './Inspector'
import Glyph from '../BoardIcon'
import '../Board.css'

const modes={
  activity:[['summary','Summary'],['raw','All events'],['issues','Issues']],
  tasks:[['all','All tasks'],['open','Open'],['finished','Finished']],
  sessions:[['all','Recent'],['open','With open tasks']],
  wakes:[['active','Active'],['history','History']]
}
const localTime=new Intl.DateTimeFormat(undefined,{hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'})
const localDate=new Intl.DateTimeFormat(undefined,{weekday:'short',month:'short',day:'numeric'})
function When({ts}){
  if(!ts)return <span className="time">—</span>
  const text=localTime.format(ts)
  return <time className="time" title={new Date(ts).toLocaleString()}>{text.slice(0,-3)}<span className="sec">{text.slice(-3)}</span></time>
}
function WorkRow({task:t,selected,onClick,activity,now}){
  const mini=activity&&isOpen(t)
  return <button className={'item taskrow '+(selected?'sel':'')} onClick={onClick} aria-pressed={selected}>
    <When ts={stamp(t.created_at)}/><span className="node purple"><Glyph name="task"/></span>
    <div><div className="between linehead"><span className="with"><span className="purple ellipsis">{taskName(t)}</span><span className="label muted">#{t._channel}</span></span><Status task={t}/></div>
      {mini?<div className="body-text">{t.title} <span className="muted small">· {model(t)}</span></div>:<>
        <div className="work-title">{t.title}</div>
        {t.summary&&<div className="body-text">{compact(t.summary,240)}</div>}
        <div className="meta"><span>{model(t)}</span>{!!countLabel(t)&&<span className="with"><Glyph name="term"/>{countLabel(t)}</span>}
          <Changes task={t}/><span className="with"><Glyph name="clock"/>{elapsed(t,now)}</span></div>
      </>}
    </div>
  </button>
}

function FeedRow({item,selected,channels,onClick}){
  const {row,kind,items}=item
  const incoming=kind==='incoming',sent=row?.kind==='discord',group=kind==='group'
  const color=item.error?'red':incoming?'blue':sent?'mint':group?'purple':'muted'
  const title=incoming?item.author:sent&&!item.error&&!row.awaiting?'Wendy':group?
    items.length===1?eventTitle(items[0]):items.length+' inline actions':item.title
  const text=incoming?(item.text+(item.attachment?' · Attachment':'')):group?
    items.slice(-3).map(e=>compact(eventText(e),78)).join(' · '):item.text
  const tag=incoming?'Discord':row?.bead_id||modelName(row?.model)||''
  return <button className={'item '+(selected?'sel':'')} aria-pressed={selected} onClick={onClick}>
    <When ts={item.ts}/><span className={'node '+color}><Glyph name={item.error?'fail':incoming?'chat':sent?'send':group?'term':'pulse'}/></span>
    <div><div className="between linehead"><span className="with"><b className={color}>{title}</b>
      <span className="label muted">#{channels[item.channel]||item.channel||'worker'}</span></span>
      <span className="small dim">{tag}</span></div>
      {text&&<div className="body-text">{compact(text,320)}</div>}
      {item.error&&row?.output?.content&&<div className="red body-text">{compact(row.output.content)}</div>}
    </div>
  </button>
}

function useNarrow(){
  const [narrow,set]=useState(()=>matchMedia('(max-width:790px)').matches)
  useEffect(()=>{
    const mq=matchMedia('(max-width:790px)'),change=()=>set(mq.matches)
    mq.addEventListener('change',change)
    return ()=>mq.removeEventListener('change',change)
  },[])
  return narrow
}

export default function Board({onLogout}){
  const stream=useBrainStore({onAuthError:onLogout})
  const data=useTaskBoard(onLogout,stream)
  const [view,setView]=useState('activity'),[mode,setMode]=useState('summary')
  const [channel,setChannel]=useState('all'),[query,setQuery]=useState(''),[project,setProject]=useState('')
  const [selection,select]=useState(null),[menu,setMenu]=useState(false),[drawer,setDrawer]=useState(false)
  const [paused,freeze]=useState(null),[error,setError]=useState('')
  const [theme,setTheme]=useState(()=>{try{return localStorage.getItem('brain_theme')||'dark'}catch{return 'dark'}})
  const [clock,tick]=useState(Date.now)
  const narrow=useNarrow()
  const feed=useRef(),search=useRef(),panel=useRef(),toggle=useRef(),origin=useRef(),scroll=useRef(0),follow=useRef(true)
  const {tasks,messages,wakes,offset}=paused?.data||data
  const {events,channelStats,channelsMap:channels}=paused?.stream||stream
  const now=paused?.now||clock+offset
  const timeline=useMemo(()=>buildTimeline(events),[events])
  const filtered=useMemo(()=>tasks.filter(t=>channel==='all'||t.channel===channel),[tasks,channel])
  const board=boardRows(filtered,now)
  const sessions=useMemo(()=>groupSessions(filtered),[filtered])
  const reminders=useMemo(()=>wakeRows(wakes,channel,channels),[wakes,channel,channels])
  const wake=selectedWake(reminders,selection)
  const currentMode=mode==='auto'?(reminders.active.length||!reminders.history.length?'active':'history'):mode
  // Pick a useful initial view once. Later polls shouldn't move someone reading history.
  useEffect(()=>{if(mode==='auto'&&wakes)setMode(currentMode)},[mode,wakes,currentMode])
  const task=selection?.task&&(tasks.find(t=>t.key===selection.task.key)||selection.task)
  const event=selection?.row&&(timeline.find(e=>e.id===selection.row.id)||selection.row)
  const ids=Array.from(new Set([...Object.keys(channelStats),...tasks.map(t=>t.channel),...Object.keys(channels),
    ...(wakes?.scheduled||[]).map(w=>w.channel),...(wakes?.history||[]).map(w=>w.channel)]))
  const show=narrow&&(drawer||!!selection)
  const needle=query.trim().toLowerCase()
  const items=useMemo(()=>{
    if(view==='activity')return activityRows(timeline,filtered,messages,mode,channel,channels,query)
    if(view==='wakes')return reminders[currentMode].filter(w=>matchesWake(w,needle))
    const matches=t=>!needle||[taskName(t),t.id,t.project,t.title,t.summary,t.model,t.remote,t._channel,t.phase].join(' ').toLowerCase().includes(needle)
    if(view==='sessions')return sessions.filter(list=>list.some(matches)&&(mode==='all'||list.some(isOpen)))
      .map(list=>({id:list[0].project,kind:'session',list,ts:stamp(list[0].updated_at)}))
    return filtered.filter(t=>(!project||t.project===project)&&matches(t)&&(mode==='all'||isOpen(t)===(mode==='open')))
      .map(t=>({id:t.key,kind:'task',task:t,ts:stamp(t.created_at)}))
  },[view,mode,currentMode,channel,channels,filtered,sessions,reminders,timeline,messages,query,project,needle])

  useEffect(()=>{const id=setInterval(()=>tick(Date.now()),1000);return ()=>clearInterval(id)},[])
  useEffect(()=>{try{localStorage.setItem('brain_theme',theme)}catch{/* optional */}},[theme])
  function resume(){follow.current=true;freeze(null);tick(Date.now());if(view==='activity')feed.current.scrollTop=feed.current.scrollHeight}
  function pause(){if(!paused)freeze({stream,data,now})}
  function reset(v,scope=channel,session=''){
    setView(v);setMode(v==='wakes'?'auto':modes[v][0][0]);setProject(session);setQuery('');setChannel(scope)
    select(null);setMenu(false);setDrawer(false);scroll.current=0;follow.current=v==='activity'
    if(v!=='activity')feed.current.scrollTop=0
  }
  function switchMode(v){
    setMode(v);setQuery('');follow.current=view==='activity';feed.current.scrollTop=0
    if(view==='wakes'){select(null);setDrawer(false)}
  }
  const openProject=id=>reset('tasks',channel,id)
  function pick(item){
    if(!selection)origin.current=document.activeElement
    select(item);setDrawer(true)
    if(!item.row)requestAnimationFrame(()=>panel.current?.querySelector('button')?.focus({preventScroll:true}))
  }
  function back(close=false){
    if(selection?.parent&&!close){select(selection.parent);return}
    select(null);setDrawer(!close&&narrow)
    requestAnimationFrame(()=>{
      const target=narrow&&close?toggle.current:origin.current?.isConnected?origin.current:panel.current?.querySelector('.watch')||feed.current
      target?.focus({preventScroll:true})
    })
  }
  useLayoutEffect(()=>{
    if(follow.current&&view==='activity'&&!paused)feed.current.scrollTop=feed.current.scrollHeight
  },[items,view,paused])
  useEffect(()=>{
    const key=e=>{
      if(e.altKey||e.ctrlKey||e.metaKey)return
      if(e.key==='Escape'){
        if(menu)setMenu(false)
        else if(event)return // Inspector has its own Escape handler.
        else if(selection)back()
        else if(drawer)back(true)
        else if(query)setQuery('')
        else if(project)reset('sessions')
        else search.current?.blur()
        return
      }
      if(show||menu||e.target===search.current||panel.current?.contains(e.target))return
      if(e.key==='/'){e.preventDefault();search.current.focus();return}
      if(!['ArrowDown','ArrowUp'].includes(e.key))return
      const buttons=[...feed.current.querySelectorAll('button.item')]
      if(!buttons.length)return
      e.preventDefault()
      const i=buttons.findIndex(b=>b.classList.contains('sel'))
      const b=buttons[Math.max(0,Math.min(buttons.length-1,i+(e.key==='ArrowUp'?-1:1)))]
      b.focus({preventScroll:true});b.click();b.scrollIntoView({block:'nearest'})
    }
    document.addEventListener('keydown',key)
    return ()=>document.removeEventListener('keydown',key)
  })
  async function logout(){
    try{await signOut();onLogout()}catch{setError('Sign out failed. Please try again.')}
  }
  const connected=stream.wsStatus==='connected'
  const count=<span className="count">{board.open.length}</span>
  const warning=error||data.error||stream.syncError
  const name=channel==='all'?'All channels':'#'+(channels[channel]||channel)
  const selectedId=task?.key||wake?.id||selection?.id
  const pickTask=t=>pick({task:t,id:t.key})
  return <div className={'brain-app '+theme} id="app" data-theme={theme}>
    <button className="logo flex" onClick={()=>reset('activity','all')}><Glyph name="pulse"/>wendy <i>/</i> brain</button>
    <header className="between" inert={show?'':undefined}>
      <button id="hamb" className="icon open-panel" aria-label="Open navigation" onClick={()=>setMenu(true)}><Glyph name="menu"/></button>
      <nav className="tabs grow" id="nav" aria-label="Views">{[['activity','pulse','Activity'],['tasks','list','Tasks'],['sessions','layers','Sessions'],['wakes','clock','Wakes']].map(([v,icon,text])=>
        <button key={v} className={'tab '+(view===v?'on':'')} aria-current={view===v?'page':undefined} onClick={()=>reset(v)}><Glyph name={icon}/>{text}</button>)}</nav>
      <div className="group">
        <span className="small muted big with"><span className={'dot '+(connected?'mint':'orange')}/>{connected?'Live':stream.wsStatus}</span>
        <button id="tasks-toggle" ref={toggle} className="tool only-mobile" aria-label={'Open tasks ('+board.open.length+')'} aria-expanded={show} onClick={()=>{setDrawer(true);requestAnimationFrame(()=>panel.current?.querySelector('button')?.focus())}}><Glyph name="task"/>{board.open.length}</button>
        <button id="play" className="tool" aria-label={paused?'Resume':'Pause'} onClick={paused?resume:pause}><Glyph name={paused?'play':'pause'}/><span className="small-hide">{paused?'Resume':'Pause'}</span></button>
      </div>
    </header>
    <aside id="side" className={menu?'shown':''}>
      <div className="side-scroll">
        <div className="side-section"><div className="kicker between">Channels <span>{ids.length}</span></div>
          <button className={'side-item with '+(channel==='all'?'sel':'')} onClick={()=>reset(view,'all')}><Glyph name="all"/> All channels</button>
          {ids.map(id=>{
            const s=channelStats[id],pct=s?.tokens!=null?Math.round(s.tokens/contextWindowFor(s.model)*100):null
            return <button className={'side-item '+(id===channel?'sel':'')} key={id} onClick={()=>reset(view,id)} title={id}>
              <span className="with"><span className="blue">#</span>{channels[id]||tasks.find(t=>t.channel===id)?._channel||id}</span>
              {s&&<span className="small muted between"><span>{modelName(s.model)}</span>{pct!=null&&<span>{formatTokens(s.tokens)} · {pct}%</span>}</span>}
              {pct!=null&&<span className="ctx"><i style={{width:Math.min(100,pct)+'%'}}/></span>}
            </button>
          })}
        </div>
        <div className="side-section"><div className="kicker">Recent sessions</div>
          {sessions.slice(0,6).map(list=><button key={list[0].project} className={'side-item project '+(list[0].project===project?'sel':'')} onClick={()=>openProject(list[0].project)}>
            <Glyph name="folder"/><span className="grow ellipsis">{taskName(list[0])}</span><span className="small dim">{list.length}</span>
          </button>)}
          {!sessions.length&&<p className="muted side-item">No linked sessions</p>}
        </div>
      </div>
      <div className="side-foot between"><button className="with" onClick={()=>setTheme(theme==='dark'?'light':'dark')}><Glyph name="moon"/>{theme==='dark'?'Light':'Dark'}</button><a href="?classic">Classic</a><button onClick={logout}>Sign out</button></div>
    </aside>
    {menu&&<button className="screen" aria-label="Close navigation" onClick={()=>setMenu(false)}/>}
    <main>
      <div className="stream" inert={show?'':undefined}>
        <div className="toolbar between"><div className="segments">{modes[view].map(([v,text])=>
          <button key={v} className={'seg '+(currentMode===v?'sel':'')} aria-pressed={currentMode===v} onClick={()=>switchMode(v)}>{text}
            {view==='wakes'&&wakes&&<span className="count">{reminders[v].length}</span>}</button>)}</div>
          <label className="search with"><Glyph name="search"/><input ref={search} type="search" placeholder={'Search '+view+'…'} aria-label="Search" value={query} onChange={e=>{setQuery(e.target.value);follow.current=!e.target.value;feed.current.scrollTop=0}}/><kbd>/</kbd></label>
        </div>
        {warning&&<div className="notice" role="alert">{warning}</div>}
        {!connected&&<div className="notice" role="status">Stream {stream.wsStatus} <button className="click" onClick={stream.reconnect}>Reconnect</button></div>}
        <div id="rows" tabIndex={0} ref={feed} onScroll={e=>{
          const el=e.currentTarget
          if(view==='activity'&&!query&&follow.current&&el.scrollHeight-el.clientHeight-el.scrollTop>40){follow.current=false;pause()}
        }}>
          <div className="subhead between">{project?<button className="click with" onClick={()=>reset('sessions')}><Glyph name="back"/>Sessions / {taskName(board.filtered.find(t=>t.project===project)||{})}</button>:<span>{name}</span>}
            <span>{localDate.format(now)} <span className="optional">· Local</span></span></div>
          {items.map((item,i)=>{
            const older=localDate.format(item.ts)!==localDate.format(now)
            const heading=(!i?older:new Date(items[i-1].ts).toDateString()!==new Date(item.ts).toDateString())
            const common={selected:item.id===selectedId,onClick:()=>{if(!window.getSelection()?.toString())pick(item)}}
            const t=item.list?.[0]
            return <div key={item.id}>
              {heading&&<div className="date-break">{new Date(item.ts).toLocaleDateString(undefined,{dateStyle:'medium'})}</div>}
              {item.kind==='wake'?<WakeRow wake={item} {...common} now={now}><When ts={item.ts}/></WakeRow>:
                item.task?<WorkRow task={item.task} {...common} now={now} activity={view==='activity'}/>:
                t?<button className="item" onClick={()=>openProject(t.project)}>
                  <When ts={item.ts}/><span className="node blue"><Glyph name="folder"/></span><div>
                    <div className="between linehead"><strong>{taskName(t)}</strong><Status task={t}/></div><div className="body-text">{t.title}</div>
                    <div className="meta"><span>{item.list.length} {item.list.length===1?'request':'requests'}</span><span>{[...new Set(item.list.map(t=>modelName(t.model)))].join(' · ')}</span><span>#{t._channel}</span><span className="with">History <Glyph name="right"/></span></div>
                  </div></button>:<FeedRow item={item} channels={channels} {...common}/>}
            </div>
          })}
          {!items.length&&<div className="empty">{data.loading?'Loading…':view!=='wakes'?'No matching '+view:
            !wakes?'Wake data unavailable':needle?'No matching wakes':currentMode==='active'?'No active wakes':'No recorded wakes'}</div>}
          {view==='wakes'&&currentMode==='history'&&wakes?.more&&<div className="notice muted small">History includes the latest 100 handled wakes across all channels.</div>}
        </div>
        <div className="foot between"><span>{items.length} {view==='activity'?'entries':view==='wakes'&&items.length===1?'wake':view}</span>
          {paused?<button className="click" onClick={resume}>Resume live · {stream.received-paused.stream.received} new events</button>:<span className="muted">{stream.viewers!=null?stream.viewers+' viewing':''}</span>}
          <span className="optional">↑ ↓ navigate &nbsp; Esc close</span></div>
      </div>
      <div id="inspector" ref={panel} hidden={narrow&&!show}>
        {event?<Inspector event={event} channelsMap={channels} beads={tasks} onClose={()=>back()}/>:<>
          <div className="ins-top between">{selection?<button className="click with" onClick={()=>back()}><Glyph name="back"/>Open tasks {count}</button>:
            <h2 className="with"><span className="purple"><Glyph name="task"/></span>Open tasks {count}</h2>}
            <span className="with muted small">{wake?'Wake details':selection?task?.id||'Details':name}<button className="icon only-mobile" aria-label="Close sidebar" onClick={()=>back(true)}><Glyph name="cancel"/></button></span></div>
          {wake?<WakeDetail key={wake.id} wake={wake} rows={reminders} now={now} pick={pick}/>:
            task?<TaskDetail key={task.key} task={task} tasks={tasks} pick={pickTask} onLogout={onLogout} paused={!!paused} now={now} openProject={openProject}/>:
            selection?<div className="ins-body">{selection.items?selection.items.map(row=>
              <button className="side-item" key={row.id} onClick={()=>pick({row,parent:selection})}><span className="blue">{eventTitle(row)}</span><div className="body-text">{compact(eventText(row))}</div></button>):
              <div className="pad"><h2 className="ins-title">{selection.author}</h2><p className="brief">{selection.text}</p>{selection.attachment&&<p className="muted">Attachment</p>}</div>}</div>:
            <WatchList board={board} now={now} pick={pickTask} loading={data.loading} scroll={scroll} history={()=>reset('tasks')}/>}
        </>}
      </div>
    </main>
  </div>
}
