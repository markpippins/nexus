/**
 * PROD broker config — moleculer-runner loads moleculer.config.js/.json from
 * cwd, not moleculer.config.ts. Keep namespace and nodeID in sync with the .ts
 * file. The app starts standalone (transporter: null); joining the NATS mesh
 * is a separate deployment decision.
 */
module.exports = {
  namespace: "mesh-registry",
  nodeID: "mesh-registry-node-1",
  transporter: null,
  logger: {
    type: "Console",
    options: {
      level: "info",
      colors: true,
    },
  },
  requestTimeout: 10 * 1000,
  validator: true,
  metrics: {
    enabled: true,
  },
};
