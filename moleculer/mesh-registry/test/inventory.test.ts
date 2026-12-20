import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { loadInventory, parsePortsYaml } from "../services/inventory";

const APP_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(__dirname, "../../..");

describe("inventory parsing and derivation", () => {
  it("parses infra and canary rows from a ports.yaml fixture", () => {
    const rows = parsePortsYaml(`
infra:
  - port: 4050
    name: "search"
    namespace: "search"
canary:
  - port: 4101
    name: "nebula"
    namespace: "nebula"
    incumbent: "typescript/nebula-srv"
    incumbent_port: 3101
  - port: 4112
    name: "timeclock"
    incumbent: "python/timeclock"
    incumbent_port: 3600
`);
    expect(rows).toHaveLength(3);
    expect(rows[0]).toMatchObject({ section: "infra", port: 4050, name: "search" });
    expect(rows[1]).toMatchObject({
      section: "canary",
      port: 4101,
      name: "nebula",
      incumbent: "typescript/nebula-srv",
      incumbentPort: 3101,
    });
    expect(rows[2]).toMatchObject({ section: "canary", name: "timeclock", incumbentPort: 3600 });
  });

  it("derives all moleculer canary twins plus non-twin entries from the repo files", () => {
    const entries = loadInventory({
      portsYamlPath: path.join(REPO_ROOT, "moleculer", "ports.yaml"),
      inventoryPath: path.join(APP_DIR, "inventory.json"),
    });
    const twins = entries.filter((entry) => entry.source === "ports.yaml");
    expect(twins).toHaveLength(23);
    expect(twins.every((entry) => entry.kind === "moleculer-twin")).toBe(true);
    expect(twins.every((entry) => entry.registryName.startsWith("moleculer-"))).toBe(true);
    expect(twins.every((entry) => entry.probeScope === "http")).toBe(true);

    const nebula = entries.find((entry) => entry.name === "nebula");
    expect(nebula).toMatchObject({
      registryName: "moleculer-nebula",
      twinName: "nebula",
      incumbent: "typescript/nebula-srv",
      incumbentPort: 3101,
      port: 4101,
      healthPath: "/health",
      healthUrl: "http://localhost:4101/health",
    });

    const timeclock = entries.find((entry) => entry.name === "timeclock");
    expect(timeclock?.healthPath).toBe("/healthz");
    expect(timeclock?.healthUrl).toBe("http://localhost:4112/healthz");

    const redis = entries.find((entry) => entry.name === "redis");
    expect(redis).toMatchObject({
      kind: "infrastructure",
      probeScope: "host",
      source: "inventory.json",
    });
    expect(redis?.healthCmd).toContain("redis-cli");
    expect(entries.some((entry) => entry.name === "search")).toBe(false);
  });

  it("uses targetHost and inventory overrides for non-twin entries", () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "mesh-inv-"));
    try {
      const portsPath = path.join(dir, "ports.yaml");
      const invPath = path.join(dir, "inventory.json");
      writeFileSync(
        portsPath,
        `canary:\n  - port: 4101\n    name: "nebula"\n    incumbent: "typescript/nebula-srv"\n    incumbent_port: 3101\n`
      );
      writeFileSync(
        invPath,
        JSON.stringify({
          targetHost: "mesh-host",
          entries: [
            { name: "terrain", port: 8084, kind: "application", probeScope: "http", healthPath: "/health" },
            { name: "host-only", kind: "mcp_server", probeScope: "host", healthCmd: "systemctl --user is-active x" },
          ],
        })
      );
      const entries = loadInventory({
        portsYamlPath: portsPath,
        inventoryPath: invPath,
        targetHost: "override-host",
      });
      expect(entries.find((e) => e.name === "nebula")?.healthUrl).toBe(
        "http://override-host:4101/health"
      );
      expect(entries.find((e) => e.name === "terrain")?.healthUrl).toBe(
        "http://override-host:8084/health"
      );
      const hostOnly = entries.find((e) => e.name === "host-only");
      expect(hostOnly?.healthUrl).toBe("");
      expect(hostOnly?.probeScope).toBe("host");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
