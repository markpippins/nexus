import { Service, ServiceBroker, Errors } from "moleculer";
import app from "./express-app.js";
import { dispatch } from "./dispatch.js";
import { pool } from "./db.js";

/**
 * shrapnel — moleculer port of typescript/shrapnel (:3118 → canary :4119).
 *
 * Shrapnel Relational Object Store / EAV REST API over the shrapnel.* schema:
 * health, field types, fields, objects + encode/decode, stereotypes and the
 * sheet surface. The Express app is the incumbent's route stack (verbatim
 * files, sole edits: .js→.ts rename and the index.js-to-express-app split).
 */
export default class ShrapnelService extends Service {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "shrapnel",
      actions: {
        dispatch: {
          handler: async (ctx: any) => {
            const req = ctx.meta.$req;
            const res = ctx.meta.$res;
            if (!req || !res) {
              throw new Errors.MoleculerError(
                "dispatch requires $req/$res from the gateway onBeforeCall",
                500,
                "SHRAPNEL_DISPATCH_NO_REQ",
              );
            }
            await dispatch(app, req, res);
          },
        },
      },
      async started() {
        this.logger.info("[shrapnel twin] PostgreSQL pool ready (lazy connect)");
      },
      async stopped() {
        await pool.end().catch(() => {});
        this.logger.info("[shrapnel twin] closed");
      },
    });
  }
}
