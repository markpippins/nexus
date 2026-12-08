import type { HttpContext } from '@adonisjs/core/http'
import ProxyService from '#services/proxy_service'

/**
 * ProxyController handles all incoming requests and forwards them to broker-gateway
 */
export default class ProxyController {
    private proxyService: ProxyService

    constructor() {
        this.proxyService = new ProxyService()
    }

    /**
     * Handle any incoming request and proxy it to broker-gateway
     */
    async handle(ctx: HttpContext) {
        // The service either returns a ServiceResponse for Adonis to serialise,
        // or writes the upstream response itself (including non-JSON bodies)
        // and returns undefined.
        return this.proxyService.forward(ctx)
    }

    /**
     * Health check endpoint for the proxy itself
     */
    async health() {
        return {
            status: 'UP',
            service: 'broker-gateway-proxy',
            timestamp: new Date().toISOString(),
        }
    }
}
