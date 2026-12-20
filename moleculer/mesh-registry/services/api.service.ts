import { Service, ServiceBroker } from "moleculer";
import ApiGateway from "moleculer-web";
import type { ApiSettingsSchema } from "moleculer-web";
import { SELF_IDENTITY } from "./ownership.js";

/**
 * Broker HTTP gateway for the mesh-registry platform service.
 *
 * The REST surface is the app's own contract (typespec/v1/mesh-registry/
 * typescript/), not an incumbent mirror. Health/status reads are safe;
 * probe/reconcile are read-only; catalog.sync/heartbeat/deregister write only
 * when writes are enabled and the identity is in the cutover ownership list.
 */
export default class ApiService extends Service<ApiSettingsSchema> {
  constructor(broker: ServiceBroker) {
    super(broker);

    this.parseServiceSchema({
      name: "api",
      mixins: [ApiGateway],

      settings: {
        port: Number(process.env.SERVICE_PORT) || 4102,
        ip: "0.0.0.0",

        routes: [
          {
            path: "/api",
            whitelist: ["mesh.**", "api.*"],
            aliases: {
              "GET /health": "api.health",
              "GET /status": "mesh.status",
              "POST /probe": "mesh.probe",
              "POST /catalog/sync": "mesh.catalog.sync",
              "POST /reconcile": "mesh.reconcile",
              "POST /heartbeat": "mesh.heartbeat.send",
              "POST /deregister": "mesh.deregister",
            },
            bodyParsers: {
              json: { strict: false, limit: "1MB" },
              urlencoded: { extended: true, limit: "1MB" },
            },
            cors: {
              origin: "*",
              methods: ["GET", "POST", "OPTIONS"],
              allowedHeaders: "*",
              credentials: false,
              maxAge: 3600,
            },
          },
        ],

        log4XXResponses: false,
        logRequestParams: "info",
        logResponseData: "info",
      },

      actions: {
        health: {
          handler() {
            return {
              status: "ok",
              timestamp: new Date().toISOString(),
              service: SELF_IDENTITY,
              mode: process.env.MESH_REGISTRY_WRITES === "true" ? "live" : "shadow",
            };
          },
        },
      },
    });
  }
}
