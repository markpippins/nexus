import { Service, ServiceBroker } from "moleculer";
import ApiGateway from "moleculer-web";
import type { ApiSettingsSchema } from "moleculer-web";

/**
 * Broker HTTP gateway for the peb-kernel twin (python/peb-kernel :8098 ->
 * canary :4113).
 *
 * Five routes pinned to typespec/v1/peb-kernel/python/operations.tsp; every
 * alias funnels through the real Express app so FastAPI-shaped parsing,
 * validation envelopes, and status codes stay verbatim.
 *
 * Canary posture: reads + boundary validation negatives ONLY — no accepted
 * transaction or capability registration is sent through the canary.
 */
export default class ApiService extends Service<ApiSettingsSchema> {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "api",
      mixins: [ApiGateway],
      settings: {
        port: Number(process.env.SERVICE_PORT) || 4113,
        ip: "0.0.0.0",
        routes: [
          {
            path: "/",
            whitelist: ["kernel.**"],
            aliases: {
              "POST /api/v1/peb/transaction": "kernel.dispatch",
              "GET /actuator/health": "kernel.dispatch",
              "GET /api/v1/peb/state/hash": "kernel.dispatch",
              "POST /api/v1/peb/capabilities": "kernel.dispatch",
              "GET /api/v1/peb/capabilities": "kernel.dispatch",
            },
            // The FastAPI path has no route-level body parser; the Express app
            // collects the raw stream itself (see services/express-app.ts).
            bodyParsers: { json: false, urlencoded: false },
            onBeforeCall(ctx: any, _route: any, req: any, res: any) {
              ctx.meta.$req = req;
              ctx.meta.$res = res;
            },
            onError(req: any, res: any, err: any) {
              const status =
                Number.isInteger((err as any)?.code) &&
                (err as any).code >= 400 &&
                (err as any).code < 600
                  ? (err as any).code
                  : 500;
              const message = (err as any)?.message ?? String(err);
              if (status === 404 && (err as any)?.name === "NotFoundError") {
                const rawPath = String(req?.url || "/").split("?")[0].replace(/\/+$/, "") || "/";
                const allowed: Record<string, string[]> = {
                  "/api/v1/peb/transaction": ["POST"],
                  "/actuator/health": ["GET"],
                  "/api/v1/peb/state/hash": ["GET"],
                  "/api/v1/peb/capabilities": ["GET", "POST"],
                };
                const methods = allowed[rawPath];
                if (methods && !methods.includes(String(req?.method || "").toUpperCase())) {
                  res.setHeader("Allow", methods.join(", "));
                  res.setHeader("Content-Type", "application/json");
                  res.statusCode = 405;
                  res.end(JSON.stringify({ detail: "Method Not Allowed" }));
                  return;
                }
                res.setHeader("Content-Type", "application/json");
                res.statusCode = 404;
                res.end(JSON.stringify({ detail: "Not Found" }));
                return;
              }
              res.setHeader("Content-Type", "application/json");
              res.statusCode = status;
              res.end(JSON.stringify({ detail: message }));
            },
          },
        ],
        log4XXResponses: false,
        logRequestParams: "info",
        logResponseData: "info",
      },
    });
  }
}
