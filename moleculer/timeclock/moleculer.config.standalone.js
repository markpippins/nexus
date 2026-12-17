/**
 * STANDALONE broker config for side-by-side canary runs against python/timeclock.
 * Run from moleculer/timeclock after `npm run build` (fleet convention: this
 * file stays at the twin root, uncompiled):
 *   SERVICE_PORT=4112 npx moleculer-runner --config moleculer.config.standalone.js \
 *     dist/services/api.service.js dist/services/timeclock.service.js
 */
module.exports = {
  namespace: "timeclock",
  nodeID: "timeclock-standalone-1",
  transporter: null,
  logger: {
    type: "Console",
    options: { level: "warn", colors: true },
  },
  requestTimeout: 10 * 1000,
};
