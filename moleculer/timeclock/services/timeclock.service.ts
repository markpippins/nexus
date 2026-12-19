import { Service, ServiceBroker, Errors } from "moleculer";
import app from "./app.js";
import { dispatch } from "./dispatch.js";
import { pool } from "./db.js";

/**
 * timeclock — moleculer port of python/timeclock (:3600 → canary :4112).
 *
 * Agent Timeclock FastAPI service: clock-in/out, heartbeat, active sessions,
 * session log, aggregate stats and timeout cleanup over tackle.agent_timeclock.
 * Every gateway alias funnels through timeclock.dispatch into the Express
 * equivalent of the FastAPI surface.
 */
export default class TimeclockService extends Service {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "timeclock",
      actions: {
        dispatch: {
          handler: async (ctx: any) => {
            const req = ctx.meta.$req;
            const res = ctx.meta.$res;
            if (!req || !res) {
              throw new Errors.MoleculerError(
                "dispatch requires $req/$res from the gateway onBeforeCall",
                500,
                "TIMECLOCK_DISPATCH_NO_REQ",
              );
            }
            await dispatch(app, req, res);
          },
        },
      },
      async started() {
        this.logger.info("[timeclock twin] PostgreSQL pool ready (lazy connect)");
      },
      async stopped() {
        await pool.end().catch(() => {});
        this.logger.info("[timeclock twin] closed");
      },
    });
  }
}
