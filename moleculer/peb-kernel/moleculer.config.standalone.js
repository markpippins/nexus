/**
 * STANDALONE broker config for side-by-side canary runs against peb-kernel
 * (python FastAPI :8098). Run from moleculer/peb-kernel after `npm run build`
 * (fleet convention: this file stays at the twin root, uncompiled):
 *   SERVICE_PORT=4113 npx moleculer-runner --config moleculer.config.standalone.js \
 *     dist/services/api.service.js dist/services/peb-kernel.service.js
 */
module.exports = {
  namespace: "peb-kernel",
  nodeID: "peb-kernel-standalone-1",
  transporter: null,
  logger: {
    type: "Console",
    options: { level: "warn", colors: true },
  },
  requestTimeout: 10 * 1000,
};
