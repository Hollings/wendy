import Glyph from '../BoardIcon'
import { compact } from '../board'
import { cadence, statuses, wakeTiming } from '../wakes'

function WakeStatus({wake}) {
  const [icon, color, label, hint] = statuses[wake.state]
  return <span className={'badge '+color} title={hint}><Glyph name={icon}/>{label}</span>
}

export function WakeRow({wake, now, selected, onClick, children}) {
  const scheduled = wake.state === 'scheduled'
  const color = statuses[wake.state][1]
  return <button className={'item wake-row '+(selected?'sel':'')} aria-pressed={selected} onClick={onClick}>
    {children}
    <span className={'node '+color}><Glyph name={scheduled && wake.interval ? 'retry' : 'clock'}/></span>
    <div>
      <div className="between linehead">
        <span className="with"><b className="ellipsis">{wake.name}</b><span className="label muted">#{wake.label}</span></span>
        {scheduled ? <span className="badge cyan">{wakeTiming(wake,now)}</span> : <WakeStatus wake={wake}/>}
      </div>
      <div className="body-text">{compact(wake.message,190)}</div>
      {scheduled && <div className="meta">{cadence(wake.interval)}</div>}
    </div>
  </button>
}

const local = ts => new Date(ts).toLocaleString(undefined,{dateStyle:'medium',timeStyle:'medium'})

export function WakeDetail({wake, rows, now, pick}) {
  const same = w => w.channel === wake.channel && w.name === wake.name && w.id !== wake.id
  const next = rows.active.find(w => same(w) && w.state === 'scheduled')
  const recent = rows.history.filter(same).slice(0,8)
  return <div className="ins-body">
    <div className="block">
      <div className="between"><span className="muted small">#{wake.label}</span><WakeStatus wake={wake}/></div>
      <h2 className="ins-title">{wake.name}</h2>
      <p className="brief">{wake.message.length>4000 ? wake.message.slice(0,4000)+'…' : wake.message}</p>
    </div>
    <div className="block">
      <div className="kicker">{wake.state==='scheduled'?'Next wake':wake.state==='removed'?'Last deadline':'Fired'}</div>
      <p>{local(wake.ts)}</p>
      {wake.state==='scheduled'
        ? <p className="cyan">{cadence(wake.interval)} · {wakeTiming(wake,now)}</p>
        : <p className="muted small">{statuses[wake.state][3]}</p>}
    </div>
    {(next || !!recent.length) && <>
      <h3 className="finished-title">Other wakes with this name</h3>
      {[...(next?[next]:[]),...recent].map(w =>
        <button key={w.id} className="watch" onClick={()=>pick(w)}>
          <span className="between small"><span>{local(w.ts)}</span><WakeStatus wake={w}/></span>
          <span className="body-text muted small">{compact(w.message,100)}</span>
        </button>
      )}
    </>}
  </div>
}
