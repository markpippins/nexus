/*
|--------------------------------------------------------------------------
| Preload File - Service Registry Registration
|--------------------------------------------------------------------------
|
| This file is loaded automatically when the application starts.
| It handles registration with the service-registry and starts heartbeats.
|
*/

import ServiceRegistryClient from '#services/service_registry_client'
import app from '@adonisjs/core/services/app'
import logger from '@adonisjs/core/services/logger'

/**
 * The part of the client this preload drives. Narrower than the class so the
 * wiring can be exercised without a live registry (see the unit spec).
 */
type RegistryLifecycleClient = Pick<ServiceRegistryClient, 'startHeartbeat' | 'deregister'>

/**
 * Handler shape shared by the two lifecycle hooks. Structural on purpose: the
 * preload only needs "register a callback", which keeps the wiring testable.
 */
export type LifecycleHandler = (application: unknown) => unknown

/**
 * Register the client with the application lifecycle:
 *
 *  - app ready     -> start heartbeating (which registers immediately)
 *  - app terminating -> deregister and stop the heartbeat
 *
 * Exported so the specs can drive both hooks with a fake application and a
 * fake client. Production wiring is the two calls at the bottom of this file.
 */
export function bindServiceRegistryLifecycle(
  application: {
    ready(handler: LifecycleHandler): unknown
    terminating(handler: LifecycleHandler): unknown
  },
  client: RegistryLifecycleClient
): void {
  application.ready(() => {
    logger.info('Starting service-registry registration...')
    client.startHeartbeat()
  })

  application.terminating(async () => {
    logger.info('Application shutting down, deregistering from service-registry...')
    await client.deregister()
  })
}

export const serviceRegistryClient = new ServiceRegistryClient()

bindServiceRegistryLifecycle(app, serviceRegistryClient)
