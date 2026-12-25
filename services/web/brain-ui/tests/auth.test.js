import assert from 'node:assert/strict'
import test from 'node:test'
import { authenticate, signOut } from '../src/auth.js'

test('login and logout preserve the browser origin under the dashboard no-referrer policy', async t => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push([url, options])
    return Response.json({ authenticated: url.endsWith('/auth') })
  })
  await authenticate('fixture')
  await signOut()
  assert.deepEqual(requests.map(([url]) => url), ['/api/brain/auth', '/api/brain/logout'])
  for (const [, options] of requests) {
    assert.equal(options.method, 'POST')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.credentials, 'same-origin')
    assert.equal(options.referrerPolicy, 'same-origin')
    assert.equal(options.redirect, 'error')
  }
})

test('an origin rejection is distinguishable from an incorrect passphrase', async t => {
  let status = 403
  t.mock.method(globalThis, 'fetch', async () => new Response(null, { status }))
  await assert.rejects(authenticate('fixture'), /verify the sign-in page/)
  status = 401
  await assert.rejects(authenticate('fixture'), /Incorrect passphrase/)
})
