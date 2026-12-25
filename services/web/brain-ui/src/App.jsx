import { useState, useEffect } from 'react'
import AuthScreen from './components/AuthScreen'
import Dashboard from './components/Dashboard'
import Board from './components/Board'
import { fetchBrain } from './auth'

export default function App() {
  const [authed, setAuthed] = useState(null)
  useEffect(() => {
    const check = () => fetchBrain('/api/brain/session').then(() => setAuthed(true), () => setAuthed(false))
    const restore = event => { if (event.persisted) { setAuthed(null); check() } }
    check()
    window.addEventListener('pageshow', restore)
    return () => window.removeEventListener('pageshow', restore)
  }, [])

  if (authed === null) return <div className="app-loading" role="status">Opening Wendy’s brain…</div>
  return authed
    ? new URLSearchParams(location.search).has('classic')
      ? <Dashboard onLogout={() => setAuthed(false)} />
      : <Board onLogout={() => setAuthed(false)} />
    : <AuthScreen onAuth={() => setAuthed(true)} />
}
