/** Service-registry heartbeat gate for tackle-srv.
 *
 * The heartbeat-client posts to the service-registry on port 8085. When the
 * registry is not part of the local stack, set TACKLE_SRV_SERVICE_ID=0 to
 * disable the heartbeat (same pattern as semantics-srv and resolution-srv).
 * Default: 119 (the registered tackle-srv service id).
 */
export function heartbeatServiceId(env: NodeJS.ProcessEnv = process.env): number {
  const parsed = parseInt(env.TACKLE_SRV_SERVICE_ID || "119", 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}
