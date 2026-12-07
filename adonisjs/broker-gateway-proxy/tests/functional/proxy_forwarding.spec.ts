import { test } from '@japa/runner'

/**
 * The catch-all route forwards every non-/health request to broker-gateway.
 *
 * These specs exercise the real route -> controller -> ProxyService path with
 * `globalThis.fetch` replaced by a stub, so the assertions are about what the
 * proxy sends upstream and how it maps the upstream response back, without
 * needing broker-gateway to be running. @japa/api-client talks to the test
 * server over superagent, so stubbing fetch does not intercept the suite's own
 * requests.
 */

type FetchCall = {
  url: string
  init: RequestInit
}

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  })
}

function upstreamUrl(path: string) {
  return `${process.env.BROKER_GATEWAY_URL}${path}`
}

test.group('Proxy forwarding', (group) => {
  const originalFetch = globalThis.fetch
  let calls: FetchCall[]
  let respond: () => Promise<Response>

  group.each.setup(() => {
    calls = []
    respond = async () => jsonResponse({ ok: true, data: null })

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(input), init: init ?? {} })
      return respond()
    }) as typeof fetch
  })

  group.each.teardown(() => {
    globalThis.fetch = originalFetch
  })

  test('forwards the path, query string and proxy headers upstream', async ({ client, assert }) => {
    const upstreamBody = { ok: true, data: { pong: true }, requestId: 'req-1' }
    respond = async () => jsonResponse(upstreamBody, 201, { 'x-upstream': 'broker-gateway' })

    const response = await client.get('/api/test?mode=full')

    // Upstream status and JSON body pass straight through, headers included.
    response.assertStatus(201)
    response.assertBody(upstreamBody)
    response.assertHeader('x-upstream', 'broker-gateway')

    assert.lengthOf(calls, 1)
    assert.equal(calls[0].url, upstreamUrl('/api/test?mode=full'))
    assert.equal(calls[0].init.method, 'GET')

    const headers = new Headers(calls[0].init.headers)
    assert.equal(headers.get('x-forwarded-by'), 'broker-gateway-proxy')
    assert.isNotNull(headers.get('x-forwarded-for'))
    assert.equal(headers.get('x-real-ip'), headers.get('x-forwarded-for'))
    assert.isNull(headers.get('host'))
  })

  test('forwards a JSON body and method unchanged', async ({ client, assert }) => {
    respond = async () => jsonResponse({ ok: true, data: { id: 7 } })

    const payload = { item: 'widget', qty: 2 }
    const response = await client.post('/api/orders').json(payload)

    response.assertStatus(200)
    response.assertBodyContains({ ok: true })

    assert.lengthOf(calls, 1)
    assert.equal(calls[0].init.method, 'POST')
    assert.equal(calls[0].url, upstreamUrl('/api/orders'))
    assert.deepEqual(JSON.parse(String(calls[0].init.body)), payload)
  })

  test('answers 502 with a ServiceResponse when broker-gateway is unreachable', async ({
    client,
    assert,
  }) => {
    respond = async () => {
      throw new Error('connect ECONNREFUSED 127.0.0.1:8081')
    }

    const response = await client.get('/api/test')

    response.assertStatus(502)

    const body = response.body() as {
      ok: boolean
      data: unknown
      errors: Array<{ field: string; message: string }>
      service: string
      operation: string
      encrypt: boolean
    }

    assert.isFalse(body.ok)
    assert.isNull(body.data)
    assert.equal(body.service, 'broker-gateway-proxy')
    assert.equal(body.operation, 'GET /api/test')
    assert.isFalse(body.encrypt)
    assert.equal(body.errors[0].field, 'proxy')
    assert.include(body.errors[0].message, 'connect ECONNREFUSED 127.0.0.1:8081')
  })

  test('answers 504 when the upstream request times out', async ({ client, assert }) => {
    respond = async () => {
      const error = new Error('The operation was aborted due to timeout')
      error.name = 'TimeoutError'
      throw error
    }

    const response = await client.get('/api/slow')

    response.assertStatus(504)
    response.assertBodyContains({ ok: false, operation: 'GET /api/slow' })
    assert.isAbove(response.body().errors.length, 0)
  })
})
