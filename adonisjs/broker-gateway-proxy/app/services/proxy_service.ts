import proxyConfig from '#config/proxy'
import type { HttpContext } from '@adonisjs/core/http'
import type { IncomingMessage } from 'node:http'

/**
 * ServiceResponse type matching the Spring broker-gateway response format
 */
export interface ServiceResponse<T = unknown> {
    ok: boolean
    data: T | null
    errors: Array<{ field: string; message: string }>
    requestId: string
    ts: string
    version: string
    service?: string
    operation?: string
    encrypt: boolean
}

/**
 * Headers that describe a single connection rather than the message, plus the
 * length of a request body that is recomputed from the bytes actually sent.
 * Forwarding them describes the wrong hop, so they are dropped in both
 * directions.
 */
const HOP_BY_HOP_HEADERS = [
    'connection',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'te',
    'trailer',
    'transfer-encoding',
    'upgrade',
]

/**
 * Request-side drops: hop-by-hop headers plus `content-length`, which fetch
 * derives from the body buffer we hand it.
 */
const STRIPPED_REQUEST_HEADERS = new Set([...HOP_BY_HOP_HEADERS, 'content-length'])

/**
 * Response-side drops: hop-by-hop headers, `content-length` (the body is
 * re-encoded here) and `content-encoding` — `fetch` has already decompressed
 * the body, so repeating the upstream encoding would make clients decompress
 * plain bytes.
 */
const STRIPPED_RESPONSE_HEADERS = new Set([
    ...HOP_BY_HOP_HEADERS,
    'content-length',
    'content-encoding',
])

function isStripped(name: string, stripped: Set<string>) {
    const lowerName = name.toLowerCase()
    return stripped.has(lowerName) || lowerName.startsWith('proxy-')
}

/**
 * ProxyService handles forwarding HTTP requests to the upstream broker-gateway
 */
export default class ProxyService {
    private brokerGatewayUrl: string
    private timeout: number

    constructor() {
        this.brokerGatewayUrl = proxyConfig.brokerGatewayUrl
        this.timeout = proxyConfig.timeout
    }

    /**
     * Forward an HTTP request to the broker-gateway and return the response
     */
    async forward(ctx: HttpContext): Promise<ServiceResponse | undefined> {
        const { request, response } = ctx
        const method = request.method()
        const path = request.url(true) // Include query string
        const targetUrl = `${this.brokerGatewayUrl}${path}`

        // Build headers, stripping unwanted ones
        const headers = new Headers()
        for (const [key, value] of Object.entries(request.headers())) {
            const lowerKey = key.toLowerCase()
            if (!proxyConfig.stripRequestHeaders.includes(lowerKey) && value && !isStripped(key, STRIPPED_REQUEST_HEADERS)) {
                headers.set(key, Array.isArray(value) ? value.join(', ') : value)
            }
        }

        // Add additional headers
        for (const [key, value] of Object.entries(proxyConfig.additionalHeaders)) {
            headers.set(key, value)
        }

        // Add client IP for rate limiting context
        const clientIp = request.ip()
        headers.set('X-Forwarded-For', clientIp)
        headers.set('X-Real-IP', clientIp)

        try {
            // Build fetch options
            const fetchOptions: RequestInit = {
                method,
                headers,
                signal: AbortSignal.timeout(this.timeout),
            }

            // Forward the request body as the exact bytes the client sent. The
            // body parser is disabled for this app, so nothing has decoded or
            // consumed the stream; reading it as text would replace every byte
            // >= 0x80 and break binary and multipart uploads.
            if (!['GET', 'HEAD'].includes(method)) {
                const body = await this.readBody(request.request)
                if (body.length > 0) {
                    fetchOptions.body = body
                }
            }

            // Make the request to broker-gateway
            const upstreamResponse = await fetch(targetUrl, fetchOptions)

            // Copy end-to-end response headers. Hop-by-hop headers and anything
            // describing the upstream body's length/encoding are dropped: the
            // body written below is ours, not the upstream's bytes on the wire.
            for (const [key, value] of upstreamResponse.headers.entries()) {
                if (!isStripped(key, STRIPPED_RESPONSE_HEADERS)) {
                    response.header(key, value)
                }
            }

            // Set response status
            response.status(upstreamResponse.status)

            // Return the response body
            const contentType = upstreamResponse.headers.get('content-type') || ''
            if (contentType.includes('application/json')) {
                return (await upstreamResponse.json()) as ServiceResponse
            }

            // For non-JSON responses, pass the bytes through untouched:
            // `text()` would decode as UTF-8 and turn every non-UTF-8 byte
            // into U+FFFD, corrupting images and other binary downloads.
            const body = Buffer.from(await upstreamResponse.arrayBuffer())
            response.send(body)
            return

        } catch (error) {
            // Return error in ServiceResponse format (matching broker-gateway)
            const errorResponse = this.createErrorResponse(
                error instanceof Error ? error.message : 'Unknown error',
                path,
                method
            )

            response.status(error instanceof Error && error.name === 'TimeoutError' ? 504 : 502)
            return errorResponse
        }
    }

    /**
     * Collect the client's request body as raw bytes.
     */
    private async readBody(request: IncomingMessage): Promise<Buffer> {
        const chunks: Buffer[] = []
        for await (const chunk of request) {
            chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk))
        }
        return Buffer.concat(chunks)
    }

    /**
     * Create an error response in ServiceResponse format
     */
    private createErrorResponse(
        message: string,
        path: string,
        method: string
    ): ServiceResponse {
        return {
            ok: false,
            data: null,
            errors: [
                {
                    field: 'proxy',
                    message: `Upstream request failed: ${message}`,
                },
            ],
            requestId: this.generateRequestId(),
            ts: new Date().toISOString(),
            version: '1.0',
            service: 'broker-gateway-proxy',
            operation: `${method} ${path}`,
            encrypt: false,
        }
    }

    /**
     * Generate a unique request ID
     */
    private generateRequestId(): string {
        return `proxy-${Date.now()}-${Math.random().toString(36).substring(2, 9)}`
    }
}
