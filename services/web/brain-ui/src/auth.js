export async function fetchBrain(url, { signal, ...options } = {}) {
  const response = await fetch(url, {
    ...options, signal, credentials: 'same-origin', cache: 'no-store', mode: 'same-origin', redirect: 'error',
    // With the page's no-referrer policy, Firefox and WebKit can send Origin: null
    // on same-origin POSTs. Keep the origin check intact for login and logout.
    referrerPolicy: 'same-origin',
  })
  if (!response.ok) {
    const error = new Error(response.status === 429 ? 'Too many attempts. Please wait a minute.'
      : response.status === 401 ? 'Sign in required.' : 'Could not reach the dashboard. Please try again.')
    error.status = response.status
    throw error
  }
  return response.json()
}

export async function authenticate(code) {
  try {
    await fetchBrain('/api/brain/auth', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }),
    })
  } catch (error) {
    if (error.status === 401) throw new Error('Incorrect passphrase.')
    if (error.status === 403) throw new Error('Could not verify the sign-in page. Open https://brain.wendy.monster/ in a new tab and try again.')
    throw error
  }
}

export const signOut = () => fetchBrain('/api/brain/logout', { method: 'POST' })
