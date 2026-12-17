import { Service, ServiceBroker, Errors } from "moleculer";
import app from "./express-app.js";
import { dispatch } from "./dispatch.js";
import { pool } from "./db.js";

/**
 * lilac — moleculer port of typescript/lilac-srv (:3172 → canary :4172).
 *
 * Typed, idempotent HTTP surface for Lilac Resolution persistence over the
 * canonical resolution.* tables: receipt issuance, ticket lifecycle,
 * transitions, fanouts, ticket timeline, parity diagnostics. The Express app
 * is the incumbent's verbatim route stack; the gateway aliases funnel every
 * request through `lilac.dispatch`.
 */
export default class LilacService extends Service {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "lilac",
      actions: {
        dispatch: {
          handler: async (ctx: any) => {
            const req = ctx.meta.$req;
            const res = ctx.meta.$res;
            if (!req || !res) {
              throw new Errors.MoleculerError(
                "dispatch requires $req/$res from the gateway onBeforeCall",
                500,
                "LILAC_DISPATCH_NO_REQ",
              );
            }
            await dispatch(app, req, res);
          },
        },
      },
      async started() {
        this.logger.info("[lilac twin] PostgreSQL pool ready (lazy connect)");
      },
      async stopped() {
        await pool.end().catch(() => {});
        this.logger.info("[lilac twin] closed");
      },
    });
  }
}
