/**
 * STANDALONE broker config for side-by-side canary runs against lilac-srv.
 * Run from moleculer/lilac after `npm run build` (fleet convention: this
 * file stays at the twin root, uncompiled):
 *   SERVICE_PORT=4172 npx moleculer-runner --config moleculer.config.standalone.js \
 *     dist/services/api.service.js dist/services/lilac.service.js
 */
module.exports = {
  namespace: "lilac",
  nodeID: "lilac-standalone-1",
  transporter: null,
  logger: {
    type: "Console",
    options: { level: "warn", colors: true },
  },
  requestTimeout: 10 * 1000,
};
