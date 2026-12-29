/**
 * Unit tests for Track 2 (V247) scoped role leases and scoped inbox MCP tools:
 *   - role_lease_issue accepts channel 'ui-fleet' & 'workrequest', plus scope & holder_session_id
 *   - role_lease_status & role_lease_active forward scope and channel filters
 *   - nebula_get_inbox / nebula_get_inbox_pointer / nebula_set_inbox_pointer forward scope when non-default
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { z } from "zod";
import { registerTools } from "../tools/index.js";
import { NebulaClient } from "../api/nebulaClient.js";

vi.mock("../api/nebulaClient.js", () => ({
  NebulaClient: {
    issueRoleLease: vi.fn(async (body) => ({ id: "lease-1", ...body })),
    listRoleLeases: vi.fn(async () => ({ items: [] })),
    getInboxPointer: vi.fn(async () => ({ role: "planner", pointer: "2026-12-01T00:00:00.000Z" })),
    setInboxPointer: vi.fn(async () => ({ ok: true })),
    listAgentRecords: vi.fn(async () => ({
      items: [{ id: "rec-1", createdAt: 1796169600000, title: "Scoped msg" }],
      total: 1,
    })),
  },
}));

type Handler = (args: Record<string, unknown>) => Promise<unknown>;

function captureTools() {
  const captured = new Map<string, { schema: Record<string, z.ZodTypeAny>; handler: Handler }>();
  const stub = {
    tool(name: string, _desc: string, schema: Record<string, z.ZodTypeAny>, handler: Handler) {
      captured.set(name, { schema, handler });
      return stub;
    },
  };
  registerTools(stub as never);
  return captured;
}

describe("V247 scoped role_lease and inbox MCP tools", () => {
  beforeEach(() => vi.clearAllMocks());

  it("role_lease_issue schema accepts ui-fleet, workrequest, scope, and holder_session_id", async () => {
    const tools = captureTools();
    const issue = tools.get("role_lease_issue")!;
    const schema = z.object(issue.schema);

    expect(
      schema.safeParse({
        role: "planner",
        channel: "interactive",
        scope: "gestalt",
        holder_session_id: "planner:gestalt:123",
      }).success
    ).toBe(true);
    expect(schema.safeParse({ role: "operator", channel: "ui-fleet" }).success).toBe(true);
    expect(schema.safeParse({ role: "builder", channel: "workrequest", scope: "slot-1" }).success).toBe(true);
    expect(schema.safeParse({ role: "builder", channel: "invalid-chan" }).success).toBe(false);

    await issue.handler({
      role: "planner",
      channel: "interactive",
      scope: "gestalt",
      holder_session_id: "planner:gestalt:123",
    });
    expect(NebulaClient.issueRoleLease).toHaveBeenCalledWith({
      role: "planner",
      channel: "interactive",
      scope: "gestalt",
      holder_session_id: "planner:gestalt:123",
    });
  });

  it("role_lease_status and role_lease_active forward scope and channel", async () => {
    const tools = captureTools();
    const status = tools.get("role_lease_status")!;
    const active = tools.get("role_lease_active")!;

    await status.handler({ role: "planner", status: "ACTIVE", channel: "interactive", scope: "rust" });
    expect(NebulaClient.listRoleLeases).toHaveBeenCalledWith({
      role: "planner",
      status: "ACTIVE",
      channel: "interactive",
      scope: "rust",
    });

    await active.handler({ role: "planner", scope: "gestalt" });
    expect(NebulaClient.listRoleLeases).toHaveBeenCalledWith({
      role: "planner",
      scope: "gestalt",
      status: "ACTIVE",
    });
  });

  it("nebula_get_inbox / pointer tools forward non-default scope and keep default unscoped", async () => {
    const tools = captureTools();
    const getInbox = tools.get("nebula_get_inbox")!;
    const getPtr = tools.get("nebula_get_inbox_pointer")!;
    const setPtr = tools.get("nebula_set_inbox_pointer")!;

    await getInbox.handler({ role: "planner", scope: "gestalt", advance: true });
    expect(NebulaClient.getInboxPointer).toHaveBeenCalledWith("planner", "gestalt");
    expect(NebulaClient.setInboxPointer).toHaveBeenCalledWith("planner", "2026-12-02T00:00:00.000Z", "gestalt");

    await getPtr.handler({ role: "Planner", scope: "rust" });
    expect(NebulaClient.getInboxPointer).toHaveBeenCalledWith("planner", "rust");

    await setPtr.handler({ role: "Planner", timestamp: "2026-12-02T00:00:00.000Z", scope: "rust" });
    expect(NebulaClient.setInboxPointer).toHaveBeenCalledWith("planner", "2026-12-02T00:00:00.000Z", "rust");
  });
});
