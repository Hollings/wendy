import { duration } from './board.js'

export function cadence(seconds) {
  if (!seconds) return 'Once'
  const units = [[86400,'d'],[3600,'h'],[60,'m'],[1,'s']]
  const parts = []
  for (const [size, unit] of units) {
    if (seconds >= size) parts.push(Math.floor(seconds / size) + unit)
    seconds %= size
  }
  return 'Every ' + parts.join(' ')
}

export function wakeRows(data, channel, channels) {
  const visible = w => channel === 'all' || channel === w.channel
  const row = (w, id, state) => ({
    ...w, id, state, kind:'wake', label:channels[w.channel] || w.channel,
  })
  const upcoming = (data?.scheduled || []).filter(visible).map(w =>
    row(w, 'schedule:'+w.channel+':'+w.name, 'scheduled'))
  const history = (data?.history || []).filter(visible).map(w =>
    row(w, 'wake:'+w.id, w.handled ? (w.failed ? 'recovered' : 'handled') : (w.failed ? 'retry' : 'pending'))
  ).sort((a,b) => b.ts-a.ts)
  const active = [...history.filter(w => !w.handled), ...upcoming].sort((a,b) => a.ts-b.ts)
  return {active, history}
}

export const statuses = {
  scheduled: ['clock','cyan','Scheduled','Waiting for the next deadline.'],
  pending: ['active','blue','In inbox','Waiting for Wendy to finish a turn with this reminder.'],
  retry: ['warn','orange','Retry pending','A turn failed. The reminder is still in Wendy’s inbox.'],
  recovered: ['retry','mint','Recovered','Wendy handled the reminder after an earlier turn failed.'],
  handled: ['check','mint','Handled','Wendy finished a turn with this reminder.'],
  removed: ['clock','muted','Inactive','This reminder is no longer scheduled.'],
}

export function matchesWake(w, needle) {
  return !needle || [w.name, w.label, w.message, statuses[w.state][2],
    w.state === 'scheduled' ? cadence(w.interval) : ''].join(' ').toLowerCase().includes(needle)
}

// A schedule can disappear, advance, or be replaced between board polls.
export function selectedWake(rows, selected) {
  if (selected?.kind !== 'wake') return null
  if (selected.state !== 'scheduled') return rows.history.find(w => w.id === selected.id) || selected
  return rows.active.find(w => w.id === selected.id)
    || rows.history.find(w => w.channel === selected.channel && w.name === selected.name
      && w.message === selected.message && w.ts >= selected.ts)
    || {...selected, state:'removed'}
}

export function wakeTiming(w, now) {
  return w.ts-now >= 1000 ? 'In '+duration(w.ts-now) : 'Due now'
}
