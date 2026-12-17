import { Service, ServiceBroker, Errors } from "moleculer";
import type { Express } from "express";
import app from "./express-app.js";
import { dispatch } from "./dispatch.js";
import { storeFromEnvironment } from "./store.js";

/**
 * peb-kernel — moleculer port of python/peb-kernel (:8098 -> canary :4113).
 *
 * Persistent Engineering Brain governance kernel: transaction admission over
 * the peb schema (validate/mutate/report-violation paths, idempotent replay,
 * capability registry gate, execution-claim admission, deterministic sorted-
 * leaf Merkle state hash). The Express app reproduces the FastAPI surface.
 */
export default class KernelService extends Service {
  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "kernel",
      actions: {
        dispatch: {
          handler: async (ctx: any) => {
            const req = ctx.meta.$req;
            const res = ctx.meta.$res;
            if (!req || !res) {
              throw new Errors.MoleculerError(
                "dispatch requires $req/$res from the gateway onBeforeCall",
                500,
                "PEB_KERNEL_DISPATCH_NO_REQ",
              );
            }
            await dispatch(app as Express, req, res);
          },
        },
      },
      async started() {
        const store = storeFromEnvironment();
        this.logger.info(
          `[peb-kernel twin] store=${store.constructor.name} ready (lazy connect where pg-backed)`,
        );
      },
      async stopped() {
        this.logger.info("[peb-kernel twin] closed");
      },
    });
  }
}
