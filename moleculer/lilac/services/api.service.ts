import { Service, ServiceBroker } from "moleculer";
import ApiGateway from "moleculer-web";
import type { ApiSettingsSchema } from "moleculer-web";

/**
 * Broker HTTP gateway for the lilac-srv twin.
 *
 * Dispatch-through-Express (fleet twin pattern): the incumbent's 8-route
 * surface lives in services/express-app.ts and every gateway alias funnels
 * through `lilac.dispatch`. Parsing, the provenance-envelope refusals
 * (422 typed bodies), idempotent replay classification, and error handling
 * ride along verbatim.
 *
 * Canary posture: reads + validation negatives ONLY — the four write routes
 * mutate resolution.* rows, so the canary probes them exclusively with
 * malformed/missing-field bodies that refuse before any SQL runs.
 */
export default class ApiService extends Service<ApiSettingsSchema> {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "api",
      mixins: [ApiGateway],
      settings: {
        port: Number(process.env.SERVICE_PORT) || 4172,
        ip: "0.0.0.0",
        routes: [
          {
            path: "/",
            whitelist: ["lilac.**"],
            // Incumbent's parser limit (typescript/lilac-srv/src/app.ts:
            // express.json({ limit: "1mb" })).
            bodyParsers: { json: { limit: "1mb" } },
            aliases: {
              "GET /health": "lilac.dispatch",
              "GET /v1/meta": "lilac.dispatch",
              "POST /v1/receipts": "lilac.dispatch",
              "POST /v1/tickets": "lilac.dispatch",
              "POST /v1/tickets/:ticket_id/transitions": "lilac.dispatch",
              "POST /v1/fanouts": "lilac.dispatch",
              "GET /v1/tickets/:ticket_id/timeline": "lilac.dispatch",
              "GET /v1/parity": "lilac.dispatch",
            },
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
              res.setHeader("Content-Type", "application/json; charset=utf-8");
              res.statusCode = status;
              res.end(JSON.stringify({ error: message }));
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
