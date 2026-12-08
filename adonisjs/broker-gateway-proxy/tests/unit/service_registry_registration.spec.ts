import { test } from '@japa/runner'
import ServiceRegistryClient from '#services/service_registry_client'
import {
  bindServiceRegistryLifecycle,
  serviceRegistryClient,
  type LifecycleHandler,
} from '#start/service_registry_registration'

/**
 * The preload is what actually keeps the proxy in the registry: it starts the
 * heartbeat when the app is ready and deregisters when the app terminates.
 * Getting that backwards — deregistering on ready, or never stopping the
 * interval — leaves a stale entry in the registry or a timer running after
 * shutdown, and neither shows up in a route test.
 *
 * The hooks are driven against a fake application that simply records handlers,
 * so the assertions are about which handler runs on which phase and with which
 * client call, not about AdonisJS itself.
 */

type ClientCall = 'startHeartbeat' | 'deregister'

test.group('Service registry preload', () => {
  function fakeApplication() {
    const handlers: Record<'ready' | 'terminating', LifecycleHandler[]> = {
      ready: [],
      terminating: [],
    }

    const application = {
      ready(handler: LifecycleHandler) {
        handlers.ready.push(handler)
        return Promise.resolve()
      },
      terminating(handler: LifecycleHandler) {
        handlers.terminating.push(handler)
        return application
      },
    }

    return { application, handlers }
  }

  function fakeClient(calls: ClientCall[]) {
    return {
      startHeartbeat() {
        calls.push('startHeartbeat')
      },
      async deregister() {
        calls.push('deregister')
      },
    }
  }

  test('registers one handler per lifecycle phase', ({ assert }) => {
    const { application, handlers } = fakeApplication()

    bindServiceRegistryLifecycle(application, fakeClient([]))

    assert.lengthOf(handlers.ready, 1)
    assert.lengthOf(handlers.terminating, 1)
  })

  test('starts the heartbeat when the app is ready', ({ assert }) => {
    const { application, handlers } = fakeApplication()
    const calls: ClientCall[] = []

    bindServiceRegistryLifecycle(application, fakeClient(calls))
    handlers.ready[0](undefined)

    assert.deepEqual(calls, ['startHeartbeat'])
  })

  test('does nothing but start the heartbeat on ready — no deregistration', ({ assert }) => {
    const { application, handlers } = fakeApplication()
    const calls: ClientCall[] = []

    bindServiceRegistryLifecycle(application, fakeClient(calls))
    handlers.ready[0](undefined)

    assert.notInclude(calls, 'deregister')
  })

  test('deregisters on termination', async ({ assert }) => {
    const { application, handlers } = fakeApplication()
    const calls: ClientCall[] = []

    bindServiceRegistryLifecycle(application, fakeClient(calls))
    await handlers.terminating[0](undefined)

    assert.deepEqual(calls, ['deregister'])
  })

  test('binds the real application to a real client', ({ assert }) => {
    // The module-level wiring is what ships: importing the preload must have a
    // client ready to drive, otherwise the boot hook has nothing to start.
    assert.instanceOf(serviceRegistryClient, ServiceRegistryClient)
  })
})
