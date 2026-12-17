import { Service, ServiceBroker } from "moleculer";
import ApiGateway from "moleculer-web";
import type { ApiSettingsSchema } from "moleculer-web";

const ROUTE_METHODS: Record<string, string[]> = {
  "/healthz": ["GET"],
  "/": ["GET"],
  "/clock-in": ["POST"],
  "/clock-out": ["POST"],
  "/heartbeat": ["POST"],
  "/active": ["GET"],
  "/log": ["GET"],
  "/stats": ["GET"],
  "/timeout-cleanup": ["POST"],
};

/**
 * Broker HTTP gateway for the timeclock twin.
 *
 * Dispatch-through-Express: every literal alias funnels through
 * timeclock.dispatch so FastAPI-compatible envelopes and validation errors
 * stay verbatim.
 */
export default class ApiService extends Service<ApiSettingsSchema> {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "api",
      mixins: [ApiGateway],
      settings: {
        port: Number(process.env.SERVICE_PORT) || 4112,
        ip: "0.0.0.0",
        routes: [
          {
            path: "/",
            whitelist: ["timeclock.**"],
            bodyParsers: { json: { limit: "1mb" } },
            aliases: {
              "GET /healthz": "timeclock.dispatch",
              "GET /": "timeclock.dispatch",
              "POST /clock-in": "timeclock.dispatch",
              "POST /clock-out": "timeclock.dispatch",
              "POST /heartbeat": "timeclock.dispatch",
              "GET /active": "timeclock.dispatch",
              "GET /log": "timeclock.dispatch",
              "GET /stats": "timeclock.dispatch",
              "POST /timeout-cleanup": "timeclock.dispatch",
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
              res.setHeader("Content-Type", "application/json; charset=utf-8");
              res.statusCode = status;
              if (status === 404 && (err as any)?.name === "NotFoundError") {
                // Gateway routing miss (no alias for this method+path). Match
                // FastAPI: known path + wrong method → 405 with Allow; else 404.
                const path = String(req?.url || "").split("?")[0];
                const methods = ROUTE_METHODS[path];
                if (methods && !methods.includes(String(req?.method || "").toUpperCase())) {
                  res.statusCode = 405;
                  res.setHeader("Allow", methods.join(", "));
                  res.end(JSON.stringify({ detail: "Method Not Allowed" }));
                  return;
                }
                res.end(JSON.stringify({ detail: "Not Found" }));
                return;
              }
              res.end(JSON.stringify({ detail: (err as any)?.message ?? String(err) }));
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
