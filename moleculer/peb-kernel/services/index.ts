// Service index — moleculer-runner loads services via the package.json
// glob "services/**/*.service.ts" (compiled: dist/services/**/*.service.js).
// (This file uses line comments because the glob literal contains the
// sequence star-slash, which terminates a block comment early.)
import { Service, ServiceBroker } from "moleculer";
import ApiService from "./api.service.js";
import KernelService from "./peb-kernel.service.js";

export function makeServices(broker: ServiceBroker): Service[] {
  return [
    new ApiService(broker),
    new KernelService(broker),
  ];
}

export { ApiService, KernelService };
