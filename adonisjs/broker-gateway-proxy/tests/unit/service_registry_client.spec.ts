import { test } from '@japa/runner'
import env from '#start/env'
import ServiceRegistryClient from '#services/service_registry_client'

/**
 * ServiceRegistryClient is what makes the proxy discoverable: it registers on
 * boot, keeps the registration alive with heartbeats, re-registers when the
 * registry rejects a heartbeat, and deregisters on shutdown. None of that had
 * an assertion — the only thing exercising it was the preload's boot attempt
 * failing fast against a closed port, which proves nothing about the requests
 * it issues.
 *
 * `globalThis.fetch` is stubbed (same approach as the functional specs), so the
 * assertions are about the HTTP actually sent and how the answer is mapped back
 * into the client's state. State is observed through behaviour — "registered"
 * is proven by the next heartbeat going to the heartbeat endpoint instead of
 * the registration one — so no spec reads a private field.
 */

type FetchCall = { url: string; init: RequestInit }

const registryUrl = env.get('HOST_SERVER_URL')
const serviceName = env.get('SERVICE_NAME')
const serviceHost = env.get('SERVICE_HOST')
const servicePort = env.get('SERVICE_PORT')

const registerUrl = `${registryUrl}/api/v1/registry/register`
const heartbeatUrl = `${registryUrl}/api/v1/registry/heartbeat/${serviceName}`
const deregisterUrl = `${registryUrl}/api/v1/registry/deregister/${serviceName}/graceful`
const plainDeregisterUrl = `${registryUrl}/api/v1/registry/deregister/${serviceName}`

/** Exactly what the registry needs to route to this proxy. */
const expectedRegistration = {
  serviceName,
  endpoint: `http://${serviceHost}:${servicePort}`,
  port: servicePort,
  framework: 'AdonisJS',
  version: '1.0.0',
  operations: ['proxy'],
  healthCheck: `http://${serviceHost}:${servicePort}/health`,
}

function jsonResponse(body: unknown = { ok: true }, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

function wait(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

test.group('ServiceRegistryClient: registration', (group) => {
  const originalFetch = globalThis.fetch
  let calls: FetchCall[]
  let respond: (call: FetchCall) => Promise<Response>

  group.each.setup(() => {
    calls = []
    respond = async () => jsonResponse()

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      const call = { url: String(input), init: init ?? {} }
      calls.push(call)
      return respond(call)
    }) as typeof fetch
  })

  group.each.teardown(() => {
    globalThis.fetch = originalFetch
  })

  test('posts the payload the registry needs to route to this proxy', async ({ assert }) => {
    const client = new ServiceRegistryClient()

    assert.isTrue(await client.register())

    assert.lengthOf(calls, 1)
    assert.equal(calls[0].url, registerUrl)
    assert.equal(calls[0].init.method, 'POST')
    assert.equal(new Headers(calls[0].init.headers).get('content-type'), 'application/json')
    assert.deepEqual(JSON.parse(String(calls[0].init.body)), expectedRegistration)
  })

  test('counts itself registered when the registry accepts it', async ({ assert }) => {
    const client = new ServiceRegistryClient()

    await client.register()

    // Observable proof of the recorded state: the next heartbeat must go to the
    // heartbeat endpoint, not back through registration.
    await client.heartbeat()

    assert.lengthOf(calls, 2)
    assert.equal(calls[1].url, heartbeatUrl)
  })

  test('reports failure without throwing when the registry rejects it', async ({ assert }) => {
    const client = new ServiceRegistryClient()
    respond = async () => jsonResponse({ error: 'maintenance' }, 503)

    assert.isFalse(await client.register())

    // Still unregistered, so a heartbeat retries registration.
    await client.heartbeat()
    assert.equal(calls[1].url, registerUrl)
  })

  test('reports failure without throwing when the registry is unreachable', async ({ assert }) => {
    const client = new ServiceRegistryClient()
    respond = async () => {
      throw new Error('connect ECONNREFUSED 127.0.0.1:8080')
    }

    assert.isFalse(await client.register())

    await client.heartbeat()
    assert.equal(calls[1].url, registerUrl)
  })
})

test.group('ServiceRegistryClient: heartbeat', (group) => {
  const originalFetch = globalThis.fetch
  let calls: FetchCall[]
  let respond: (call: FetchCall) => Promise<Response>

  group.each.setup(() => {
    calls = []
    respond = async () => jsonResponse()

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      const call = { url: String(input), init: init ?? {} }
      calls.push(call)
      return respond(call)
    }) as typeof fetch
  })

  group.each.teardown(() => {
    globalThis.fetch = originalFetch
  })

  test('registers first when it has never registered', async ({ assert }) => {
    const client = new ServiceRegistryClient()

    assert.isTrue(await client.heartbeat())

    assert.lengthOf(calls, 1)
    assert.equal(calls[0].url, registerUrl)
  })

  test('sends host and port to the heartbeat endpoint once registered', async ({ assert }) => {
    const client = new ServiceRegistryClient()
    await client.register()

    assert.isTrue(await client.heartbeat())

    assert.lengthOf(calls, 2)
    assert.equal(calls[1].url, heartbeatUrl)
    assert.equal(calls[1].init.method, 'POST')
    assert.deepEqual(JSON.parse(String(calls[1].init.body)), {
      host: serviceHost,
      port: servicePort,
    })
  })

  test('re-registers when the registry rejects the heartbeat', async ({ assert }) => {
    const client = new ServiceRegistryClient()
    respond = async (call) => (call.url === heartbeatUrl ? jsonResponse({}, 404) : jsonResponse())

    await client.register()
    assert.isTrue(await client.heartbeat())

    // Rejected heartbeat -> a fresh registration, and the result is the
    // registration's, not the failed heartbeat's.
    assert.lengthOf(calls, 3)
    assert.equal(calls[2].url, registerUrl)
  })

  test('forgets its registration when the heartbeat request throws', async ({ assert }) => {
    const client = new ServiceRegistryClient()
    respond = async (call) => {
      if (call.url === heartbeatUrl) {
        throw new Error('socket hang up')
      }
      return jsonResponse()
    }

    await client.register()
    assert.isFalse(await client.heartbeat())

    // The failed heartbeat cleared the flag, so the next tick re-registers
    // instead of heartbeating into a registration the registry may have lost.
    await client.heartbeat()
    assert.equal(calls[2].url, registerUrl)
  })
})

test.group('ServiceRegistryClient: heartbeat interval and shutdown', (group) => {
  const originalFetch = globalThis.fetch
  // `env.get` prefers the values validated at boot over raw process.env, so the
  // interval is overridden through the env service itself and restored after
  // every test.
  const configuredInterval = env.get('HEARTBEAT_INTERVAL_MS')
  let calls: FetchCall[]
  let client: ServiceRegistryClient

  group.each.setup(() => {
    calls = []
    // A short real interval keeps the loop assertion honest without fake
    // timers, which would also capture the test runner's own timers.
    env.set('HEARTBEAT_INTERVAL_MS', '20')

    globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(input), init: init ?? {} })
      return jsonResponse()
    }) as typeof fetch

    client = new ServiceRegistryClient()
  })

  group.each.teardown(() => {
    client.stopHeartbeat()
    globalThis.fetch = originalFetch
    if (configuredInterval !== undefined) {
      env.set('HEARTBEAT_INTERVAL_MS', configuredInterval)
    }
  })

  test('registers immediately and keeps heartbeating while started', async ({ assert }) => {
    client.startHeartbeat()
    await wait(100)

    assert.equal(calls[0].url, registerUrl)
    assert.isAtLeast(calls.filter((call) => call.url === heartbeatUrl).length, 1)
  })

  test('starting twice does not schedule a second loop', async ({ assert }) => {
    client.startHeartbeat()
    client.startHeartbeat()
    await wait(100)

    assert.lengthOf(
      calls.filter((call) => call.url === registerUrl),
      1
    )
  })

  test('stopping ends the loop', async ({ assert }) => {
    client.startHeartbeat()
    await wait(70)

    client.stopHeartbeat()
    const seen = calls.length
    await wait(70)

    assert.equal(calls.length, seen)
  })

  test('deregister posts to the registry and ends the loop', async ({ assert }) => {
    await client.register()
    client.startHeartbeat()
    calls = []

    await client.deregister()

    assert.equal(calls[0].url, deregisterUrl)
    assert.equal(calls[0].init.method, 'POST')

    const seen = calls.length
    await wait(70)
    assert.equal(calls.length, seen)
  })

  test('deregisters through the graceful path, not the plain one', async ({ assert }) => {
    await client.register()
    calls = []

    await client.deregister()

    // Same endpoint and method, one segment more: the plain path leaves the
    // cached entry UP for the stale timeout, so a shutdown would keep
    // attracting requests.
    assert.equal(calls[0].url, deregisterUrl)
    assert.notEqual(calls[0].url, plainDeregisterUrl)
    assert.isTrue(calls[0].url.endsWith(`/deregister/${serviceName}/graceful`))
  })

  test('deregister is a no-op when it never registered', async ({ assert }) => {
    await client.deregister()

    assert.lengthOf(calls, 0)
  })
})
