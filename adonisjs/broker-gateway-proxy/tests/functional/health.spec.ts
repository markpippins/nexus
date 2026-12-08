import { test } from '@japa/runner'

/**
 * GET /health is answered by the proxy itself (it must never be forwarded to
 * broker-gateway), and the service registry's healthCheck points at it, so its
 * shape is a contract: `status`, `service` and an ISO `timestamp`.
 */
test.group('GET /health', () => {
  test('reports the proxy as UP with a parseable timestamp', async ({ client, assert }) => {
    const response = await client.get('/health')

    response.assertStatus(200)
    assert.include(String(response.header('content-type')), 'application/json')

    const body = response.body() as {
      status: string
      service: string
      timestamp: string
    }

    assert.equal(body.status, 'UP')
    assert.equal(body.service, 'broker-gateway-proxy')
    assert.isTrue(Number.isFinite(Date.parse(body.timestamp)))
    assert.equal(new Date(body.timestamp).toISOString(), body.timestamp)
  })
})
