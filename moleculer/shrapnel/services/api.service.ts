import { Service, ServiceBroker } from "moleculer";
import ApiGateway from "moleculer-web";
import type { ApiSettingsSchema } from "moleculer-web";

/**
 * Broker HTTP gateway for the shrapnel-srv twin.
 *
 * Dispatch-through-Express (fleet twin pattern): every incumbent route —
 * root /health, /api/health, field-types, fields, objects, encode,
 * stereotypes and the full sheets surface — funnels through one
 * `shrapnel.dispatch` action into the verbatim Express app so parsing,
 * envelopes ({error:{message}}, sheets 503), and rate-limit headers stay
 * byte-identical.
 *
 * Canary posture: reads + validation negatives ONLY — write routes are
 * exercised only with malformed bodies/ids that reject before any DB work.
 */
export default class ApiService extends Service<ApiSettingsSchema> {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "api",
      mixins: [ApiGateway],
      settings: {
        port:
          process.env.SERVICE_PORT !== undefined && process.env.SERVICE_PORT !== ""
            ? Number(process.env.SERVICE_PORT)
            : 4119,
        ip: "0.0.0.0",
        routes: [
          {
            path: "/",
            whitelist: ["shrapnel.**"],
            bodyParsers: { json: { limit: "4mb" } },
            aliases: {
              "GET /health": "shrapnel.dispatch",
              "GET /api/health": "shrapnel.dispatch",

              "GET /api/field-types": "shrapnel.dispatch",
              "GET /api/field-types/:code": "shrapnel.dispatch",

              "GET /api/fields": "shrapnel.dispatch",
              "POST /api/fields": "shrapnel.dispatch",
              "GET /api/fields/:id": "shrapnel.dispatch",

              "GET /api/objects": "shrapnel.dispatch",
              "POST /api/objects": "shrapnel.dispatch",
              "DELETE /api/objects/:id": "shrapnel.dispatch",
              "GET /api/objects/:id": "shrapnel.dispatch",
              "GET /api/objects/:id/conformance": "shrapnel.dispatch",
              "POST /api/objects/:id/classify": "shrapnel.dispatch",
              "GET /api/objects/:id/values": "shrapnel.dispatch",

              "POST /api/encode": "shrapnel.dispatch",

              "GET /api/stereotypes": "shrapnel.dispatch",
              "POST /api/stereotypes/revisions": "shrapnel.dispatch",
              "GET /api/stereotypes/:name": "shrapnel.dispatch",
              "GET /api/stereotypes/:name/chain": "shrapnel.dispatch",
              "GET /api/stereotypes/:name/contract": "shrapnel.dispatch",

              "GET /api/sheets": "shrapnel.dispatch",
              "POST /api/sheets": "shrapnel.dispatch",
              "POST /api/sheets/encode": "shrapnel.dispatch",
              "GET /api/sheets/:id": "shrapnel.dispatch",
              "DELETE /api/sheets/:id": "shrapnel.dispatch",
              "GET /api/sheets/:id/columns": "shrapnel.dispatch",
              "POST /api/sheets/:id/columns": "shrapnel.dispatch",
              "DELETE /api/sheets/:id/columns/:fieldId": "shrapnel.dispatch",
              "GET /api/sheets/:id/rows": "shrapnel.dispatch",
              "POST /api/sheets/:id/rows": "shrapnel.dispatch",
              "DELETE /api/sheets/:id/rows/:objectId": "shrapnel.dispatch",
              "POST /api/sheets/:id/rows/:objectId/move": "shrapnel.dispatch",
              "GET /api/sheets/:id/grid": "shrapnel.dispatch",
              "GET /api/sheets/:id/cells": "shrapnel.dispatch",
              "PUT /api/sheets/:id/rows/:objectId/fields/:fieldId": "shrapnel.dispatch",
              "DELETE /api/sheets/:id/rows/:objectId/fields/:fieldId": "shrapnel.dispatch",
            },
            onBeforeCall(ctx: any, _route: any, req: any, res: any) {
              ctx.meta.$req = req;
              ctx.meta.$res = res;
            },
            onError(_req: any, res: any, err: any) {
              const status =
                Number.isInteger((err as any)?.code) &&
                (err as any).code >= 400 &&
                (err as any).code < 600
                  ? (err as any).code
                  : 500;
              const message = (err as any)?.message ?? String(err);
              if (status === 404 && (err as any)?.name === "NotFoundError") {
                // The incumbent's catch-all emits {error:{message:'not_found'}}.
                res.setHeader("Content-Type", "application/json; charset=utf-8");
                res.statusCode = 404;
                res.end(JSON.stringify({ error: { message: "not_found" } }));
                return;
              }
              res.setHeader("Content-Type", "application/json; charset=utf-8");
              res.statusCode = status;
              res.end(JSON.stringify({ error: { message } }));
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
