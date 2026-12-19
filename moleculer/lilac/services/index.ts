// Service index — moleculer-runner loads services via the package.json
// glob "services/**/*.service.ts" (compiled: dist/services/**/*.service.js).
import { Service, ServiceBroker } from "moleculer";
import ApiService from "./api.service.js";
import LilacService from "./lilac.service.js";

export function makeServices(broker: ServiceBroker): Service[] {
  return [new ApiService(broker), new LilacService(broker)];
}

export { ApiService, LilacService };
