import { BrokerOptions } from "moleculer";

const brokerConfig: BrokerOptions = {
  namespace: "mesh-registry",
  nodeID: "mesh-registry-node-1",
  logger: {
    type: "Console",
    options: {
      level: "info",
      colors: true,
    },
  },
  transporter: null,
  requestTimeout: 10 * 1000,
  retryPolicy: {
    enabled: false,
    retries: 0,
  },
  maxCallLevel: 100,
  heartbeatInterval: 10,
  heartbeatTimeout: 30,
  tracking: {
    enabled: false,
    shutdownTimeout: 5000,
  },
  disableBalancer: false,
  registry: {
    strategy: "RoundRobin",
    preferLocal: true,
  },
  circuitBreaker: {
    enabled: false,
  },
  bulkhead: {
    enabled: false,
  },
  validator: true,
  metrics: {
    enabled: true,
  },
  tracing: {
    enabled: false,
  },
  internalServices: true,
  internalMiddlewares: true,
};

export = brokerConfig;
