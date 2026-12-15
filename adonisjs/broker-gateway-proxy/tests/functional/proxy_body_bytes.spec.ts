import { test } from '@japa/runner'

/**
 * A proxy must move bytes, not text. These specs pin the two places where the
 * service was decoding instead of forwarding:
 *
 *  - request side: binary/multipart uploads are carried upstream byte-exact,
 *  - response side: headers that describe the *upstream* encoding are not
 *    copied onto a body that `fetch` has already decompressed.
 *
 * `globalThis.fetch` is stubbed (same approach as proxy_forwarding.spec.ts):
 * @japa/api-client drives the test server over superagent, so only the proxy's
 * own outbound call is affected.
 */

type FetchCall = { url: string; init: RequestInit }

function upstreamBody(init: RequestInit) {
  return Buffer.from(init.body as Uint8Array)
}

test.group('Proxy forwarding: request bytes', (group) => {
  const originalFetch = globalThis.fetch
  let calls: FetchCall[]
  let respond: () => Promise<Response>

  group.each.setup(() => {
    calls = []
    respond = async () => new Response('accepted', { headers: { 'content-type': 'text/plain' } })

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(input), init: init ?? {} })
      return respond()
    }) as typeof fetch
  })

  group.each.teardown(() => {
    globalThis.fetch = originalFetch
  })

  test('forwards an application/octet-stream upload byte-exact', async ({ client, assert }) => {
    // 0x00 and every high byte a UTF-8 decode would replace or expand.
    const bytes = Buffer.from([0x00, 0x01, 0x7f, 0x80, 0x9f, 0xc3, 0xfe, 0xff, 0x89, 0x50])

    // `send()` on the ApiRequest is the executor in this version; the raw body
    // goes through the underlying superagent request, which writes a Buffer
    // byte-for-byte.
    const request = client.post('/api/blobs').header('content-type', 'application/octet-stream')
    request.request.send(bytes)
    await request

    assert.lengthOf(calls, 1)
    assert.equal(calls[0].init.method, 'POST')
    assert.deepEqual(upstreamBody(calls[0].init), bytes)
  })

  test('forwards a multipart upload byte-exact', async ({ client, assert }) => {
    const boundary = '----broker-gateway-proxy-test'
    const fileBytes = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x80, 0xff])
    const multipart = Buffer.concat([
      Buffer.from(
        `--${boundary}\r\n` +
          'Content-Disposition: form-data; name="file"; filename="pixel.bin"\r\n' +
          'Content-Type: application/octet-stream\r\n\r\n'
      ),
      fileBytes,
      Buffer.from(`\r\n--${boundary}--\r\n`),
    ])

    const request = client
      .post('/api/uploads')
      .header('content-type', `multipart/form-data; boundary=${boundary}`)
    request.request.send(multipart)
    await request

    assert.lengthOf(calls, 1)
    assert.deepEqual(upstreamBody(calls[0].init), multipart)
  })
})

test.group('Proxy forwarding: response encoding headers', (group) => {
  const originalFetch = globalThis.fetch
  let respond: () => Promise<Response>

  group.each.setup(() => {
    respond = async () => new Response('ok', { headers: { 'content-type': 'text/plain' } })

    globalThis.fetch = (async () => respond()) as typeof fetch
  })

  group.each.teardown(() => {
    globalThis.fetch = originalFetch
  })

  test('does not label a decompressed non-JSON body as gzip', async ({ client, assert }) => {
    // fetch has already decoded these bytes; the upstream header now lies.
    respond = async () =>
      new Response('plain text body', {
        status: 200,
        headers: { 'content-type': 'text/plain', 'content-encoding': 'gzip' },
      })

    const response = await client.get('/api/plain')

    response.assertStatus(200)
    assert.isUndefined(response.header('content-encoding'))
    assert.equal(response.text(), 'plain text body')
  })

  test('does not label a decompressed JSON body as gzip', async ({ client, assert }) => {
    respond = async () =>
      new Response(JSON.stringify({ ok: true, data: { id: 1 } }), {
        status: 200,
        headers: { 'content-type': 'application/json', 'content-encoding': 'gzip' },
      })

    const response = await client.get('/api/json')

    response.assertStatus(200)
    assert.isUndefined(response.header('content-encoding'))
    response.assertBodyContains({ ok: true, data: { id: 1 } })
  })

  test('drops hop-by-hop response headers but keeps end-to-end ones', async ({
    client,
    assert,
  }) => {
    respond = async () =>
      new Response('body', {
        status: 200,
        headers: {
          'content-type': 'text/plain',
          'x-upstream': 'kept',
          'connection': 'keep-alive',
          'keep-alive': 'timeout=5',
          'transfer-encoding': 'chunked',
          'proxy-authenticate': 'Basic',
          'te': 'trailers',
          'upgrade': 'h2c',
        },
      })

    const response = await client.get('/api/hop')

    response.assertStatus(200)
    response.assertHeader('x-upstream', 'kept')
    // `connection` and `transfer-encoding` are generated by the test server's
    // own socket, so asserting their absence would test Node, not the proxy.
    for (const header of ['keep-alive', 'proxy-authenticate', 'te', 'upgrade']) {
      assert.isUndefined(response.header(header), `${header} should not be forwarded`)
    }
  })
})
