/**
 * moleculer 0.15 closes `ServiceSettingSchema` to the framework's own keys, so
 * custom gateway settings (`port`, `ip`, `routes`, `logRequest`, ...) fail
 * excess-property checks. moleculer-web only augments `rest`; every service in
 * this directory types its gateway settings inline. Re-open the schema exactly
 * as 0.14 exposed it — type-only, no runtime effect.
 */
import "moleculer";

declare module "moleculer" {
  interface ServiceSettingSchema {
    [key: string]: unknown;
  }
}
