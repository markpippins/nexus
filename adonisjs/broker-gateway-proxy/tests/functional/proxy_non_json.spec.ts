import { test } from '@japa/runner'

/**
 * The catch-all route does not only carry broker-gateway's JSON ServiceResponse
 * envelope: static assets and downloads come back as text or raw bytes. Those
 * upstream responses must pass through untouched — same status, same
 * content-type, same body — instead of being re-encoded as JSON.
 *
 * `globalThis.fetch` is stubbed for the same reason as in
 * proxy_forwarding.spec.ts: @japa/api-client drives the test server over
 * superagent, so only the proxy's own upstream call is affected.
 */

test.group('Proxy forwarding: non-JSON responses', (group) => {
  const originalFetch = globalThis.fetch
  let respond: () => Promise<Response>

  group.each.setup(() => {
    respond = async () => new Response('ok', { headers: { 'content-type': 'text/plain' } })

    globalThis.fetch = (async () => respond()) as typeof fetch
  })

  group.each.teardown(() => {
    globalThis.fetch = originalFetch
  })

  test('passes a text response through byte for byte', async ({ client, assert }) => {
    respond = async () =>
      new Response('pong from broker-gateway', {
        status: 200,
        headers: { 'content-type': 'text/plain; charset=utf-8', 'x-upstream': 'broker-gateway' },
      })

    const response = await client.get('/api/plain')

    response.assertStatus(200)
    assert.include(String(response.header('content-type')), 'text/plain')
    response.assertHeader('x-upstream', 'broker-gateway')
    assert.equal(response.text(), 'pong from broker-gateway')
  })

  test('keeps an error status and body for a non-JSON upstream error', async ({
    client,
    assert,
  }) => {
    respond = async () =>
      new Response('upstream said no', {
        status: 503,
        headers: { 'content-type': 'text/plain' },
      })

    const response = await client.get('/api/plain')

    response.assertStatus(503)
    assert.equal(response.text(), 'upstream said no')
  })

  test('passes binary bytes through without corrupting them', async ({ client, assert }) => {
    // 0x00 and 0xff are the bytes a text() round-trip mangles first.
    const bytes = Buffer.from([0x00, 0x01, 0x02, 0x7f, 0x80, 0xfe, 0xff])
    respond = async () =>
      new Response(bytes, {
        status: 200,
        headers: { 'content-type': 'application/octet-stream' },
      })

    const response = await client.get('/api/download')

    response.assertStatus(200)
    assert.include(String(response.header('content-type')), 'application/octet-stream')
    const body = response.body() as Buffer
    assert.instanceOf(body, Buffer)
    assert.deepEqual(Buffer.from(body), bytes)
  })
})
