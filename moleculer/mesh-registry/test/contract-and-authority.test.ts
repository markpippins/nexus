import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { ServiceBroker } from "moleculer";
import ApiService from "../services/api.service";

const APP_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(__dirname, "../../..");

const EXPECTED_ROUTES = [
  "GET /api/health",
  "GET /api/status",
  "POST /api/probe",
  "POST /api/catalog/sync",
  "POST /api/reconcile",
  "POST /api/heartbeat",
  "POST /api/deregister",
];

function openapiRoutes(): string[] {
  const text = readFileSync(path.join(APP_DIR, "openapi.yaml"), "utf-8");
  const routes: string[] = [];
  let currentPath: string | null = null;
  for (const line of text.split(/\r?\n/)) {
    const p = line.match(/^ {2}(\/api\/[^:]+):\s*$/);
    if (p) {
      currentPath = p[1];
      continue;
    }
    if (currentPath) {
      const m = line.match(/^ {4}(get|post|put|patch|delete):\s*$/);
      if (m) {
        routes.push(`${m[1].toUpperCase()} ${currentPath}`);
      }
    }
  }
  return routes.sort();
}

describe("mesh-registry own contract", () => {
  it("matches the TypeSpec operations, OpenAPI spec, and gateway aliases", () => {
    const operations = readFileSync(
      path.join(REPO_ROOT, "typespec", "v1", "mesh-registry", "typescript", "operations.tsp"),
      "utf-8"
    );
    const tspRoutes = Array.from(operations.matchAll(/@route\("([^"]+)"\)\s*\n\s*@(get|post)/g)).map(
      (m) => `${m[2].toUpperCase()} ${m[1]}`
    );
    expect(tspRoutes.sort()).toEqual([...EXPECTED_ROUTES].sort());
    expect(openapiRoutes()).toEqual([...EXPECTED_ROUTES].sort());

    const apiSource = readFileSync(path.join(APP_DIR, "services", "api.service.ts"), "utf-8");
    expect(apiSource).toContain('path: "/api"');
    for (const route of EXPECTED_ROUTES) {
      const [, method, aliasPath] = route.match(/^(\w+) (\/api\/.+)$/)!;
      expect(apiSource).toContain(`"${method} ${aliasPath.replace(/^\/api/, "")}"`);
    }
  });

  it("configures the gateway service name, port default, and route aliases", () => {
    const previousPort = process.env.SERVICE_PORT;
    process.env.SERVICE_PORT = "45982";
    const broker = new ServiceBroker({
      logger: false,
      transporter: null,
      internalServices: false,
      internalMiddlewares: true,
    });
    try {
      const service = broker.createService(ApiService) as any;
      expect(service.name).toBe("api");
      expect(service.settings.port).toBe(45982);
      const route = service.settings.routes.find((r: any) => r.path === "/api");
      expect(route).toBeDefined();
      expect(route.whitelist).toEqual(expect.arrayContaining(["mesh.**", "api.*"]));
      expect(Object.keys(route.aliases)).toHaveLength(EXPECTED_ROUTES.length);
    } finally {
      if (previousPort === undefined) {
        delete process.env.SERVICE_PORT;
      } else {
        process.env.SERVICE_PORT = previousPort;
      }
    }
  });
});

describe("catalog authority guards", () => {
  function serviceFiles(dir: string): string[] {
    const out: string[] = [];
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        out.push(...serviceFiles(full));
      } else if (entry.name.endsWith(".ts") && !entry.name.endsWith(".d.ts")) {
        out.push(full);
      }
    }
    return out;
  }

  it("contains no direct SQL writes to registry.* or terrain.* and no pg dependency", () => {
    const files = serviceFiles(path.join(APP_DIR, "services"));
    expect(files.length).toBeGreaterThan(0);
    for (const file of files) {
      const text = readFileSync(file, "utf-8");
      expect(text).not.toMatch(/\bINSERT\s+INTO\b/i);
      expect(text).not.toMatch(/\bUPDATE\s+[a-z_]+\s+SET\b/i);
      expect(text).not.toMatch(/\bDELETE\s+FROM\b/i);
      expect(text).not.toMatch(/\.query\s*\(/);
    }
    const pkg = JSON.parse(readFileSync(path.join(APP_DIR, "package.json"), "utf-8"));
    const deps = { ...(pkg.dependencies || {}), ...(pkg.devDependencies || {}) };
    expect(Object.keys(deps).filter((name) => name === "pg" || name.startsWith("pg-"))).toEqual([]);
  });

  it("writes application catalog only through Registry HTTP endpoints", () => {
    const registryClient = readFileSync(
      path.join(APP_DIR, "services", "registry-client.ts"),
      "utf-8"
    );
    expect(registryClient).toContain("/api/v1/registry/register");
    expect(registryClient).toContain("/api/v1/registry/heartbeat/");
    expect(registryClient).toContain("/api/v1/registry/deregister/");
    expect(registryClient).not.toContain("/api/v1/runnable-services");
    expect(registryClient).not.toContain("/api/v1/mcp-servers");

    const reconcileSource = readFileSync(
      path.join(APP_DIR, "services", "reconcile.ts"),
      "utf-8"
    );
    expect(reconcileSource).not.toMatch(/method:\s*"POST"/);
  });
});
