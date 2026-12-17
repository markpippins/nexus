/**
 * STANDALONE broker config for side-by-side canary runs against shrapnel-srv.
 * Run from moleculer/shrapnel after `npm run build` (fleet convention: this
 * file stays at the twin root, uncompiled):
 *   SERVICE_PORT=4119 npx moleculer-runner --config moleculer.config.standalone.js \
 *     dist/services/api.service.js dist/services/shrapnel.service.js
 */
module.exports = {
  namespace: "shrapnel",
  nodeID: "shrapnel-standalone-1",
  transporter: null,
  logger: {
    type: "Console",
    options: { level: "warn", colors: true },
  },
  requestTimeout: 10 * 1000,
};
