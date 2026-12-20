// Service entrypoint for programmatic consumers. moleculer-runner loads the
// services/**/*.service.ts glob directly in development and dist/services in
// production.
import { ServiceBroker } from "moleculer";
import ApiService from "./api.service.js";
import MeshService from "./mesh.service.js";

export function makeServices(broker: ServiceBroker): Array<ApiService | MeshService> {
  return [new ApiService(broker), new MeshService(broker)];
}

export { ApiService, MeshService };
