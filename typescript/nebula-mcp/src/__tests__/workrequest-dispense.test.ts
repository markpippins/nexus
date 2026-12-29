/**
 * Hermetic contract tests for the `work_request_dispense` MCP tool.
 *
 * Verifies tool registration, Zod input schema validation, and exact argument
 * pass-through to `NebulaClient.dispenseWorkRequest`.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { z } from "zod";
import { registerTools } from "../tools/index.js";
import { NebulaClient } from "../api/nebulaClient.js";

vi.mock("../api/nebulaClient.js", () => ({
  NebulaClient: {
    dispenseWorkRequest: vi.fn(async () => ({
      dispensed: true,
      scope: "default",
      claim: {
        claimId: "abcdef12-3456-4789-8abc-def012345678",
        requestId: "11111111-1111-4111-8111-111111111111",
        role: "engineer",
      },
      recommendedWorktree: "/home/codex/dev/nexus-worktrees/wr-abcdef12-345",
      outcomeEndpoint: "/api/work-requests/11111111-1111-4111-8111-111111111111/outcome",
    })),
  },
}));

type Handler = (args: Record<string, unknown>) => Promise<unknown>;

function captureTools() {
  const captured = new Map<string, { schema: Record<string, z.ZodTypeAny>; handler: Handler }>();
  const stub = {
    tool(
      name: string,
      _desc: string,
      schema: Record<string, z.ZodTypeAny>,
      handler: Handler
    ) {
      captured.set(name, { schema, handler });
      return stub;
    },
  };
  registerTools(stub as never);
  return captured;
}

describe("work_request_dispense MCP tool", () => {
  beforeEach(() => {
    vi.mocked(NebulaClient.dispenseWorkRequest).mockClear();
  });

  it("registers the work_request_dispense tool with the expected Zod schema", () => {
    const tools = captureTools();
    const tool = tools.get("work_request_dispense");
    expect(tool).toBeDefined();

    const parsedSchema = z.object(tool!.schema);
    expect(
      parsedSchema.safeParse({
        role: "engineer",
        leaseSeconds: 600,
        holderSessionId: "agy-sess-1",
        campaign: "track-4",
        consumeRoleLease: true,
        scope: "interactive",
      }).success
    ).toBe(true);

    expect(parsedSchema.safeParse({ role: "" }).success).toBe(false);
    expect(parsedSchema.safeParse({ role: "engineer", leaseSeconds: -5 }).success).toBe(false);
    expect(parsedSchema.safeParse({ role: "engineer", leaseSeconds: 100000 }).success).toBe(false);
  });

  it("forwards all arguments to NebulaClient.dispenseWorkRequest and returns JSON text", async () => {
    const tool = captureTools().get("work_request_dispense")!;
    const result = (await tool.handler({
      role: "engineer",
      leaseSeconds: 600,
      holderSessionId: "freebuff-1",
      campaign: "pez-dispenser",
      consumeRoleLease: true,
      scope: "interactive",
    })) as { content: { type: string; text: string }[] };

    expect(NebulaClient.dispenseWorkRequest).toHaveBeenCalledTimes(1);
    expect(NebulaClient.dispenseWorkRequest).toHaveBeenCalledWith({
      role: "engineer",
      leaseSeconds: 600,
      holderSessionId: "freebuff-1",
      campaign: "pez-dispenser",
      consumeRoleLease: true,
      scope: "interactive",
    });

    const parsed = JSON.parse(result.content[0].text);
    expect(parsed.dispensed).toBe(true);
    expect(parsed.recommendedWorktree).toBe(
      "/home/codex/dev/nexus-worktrees/wr-abcdef12-345"
    );
  });

  it("passes through queue_empty response cleanly", async () => {
    vi.mocked(NebulaClient.dispenseWorkRequest).mockResolvedValueOnce({
      dispensed: false,
      reason: "queue_empty",
      role: "reviewer",
      scope: "default",
    });

    const tool = captureTools().get("work_request_dispense")!;
    const result = (await tool.handler({ role: "reviewer" })) as {
      content: { type: string; text: string }[];
    };

    expect(NebulaClient.dispenseWorkRequest).toHaveBeenCalledWith({
      role: "reviewer",
      leaseSeconds: undefined,
      holderSessionId: undefined,
      campaign: undefined,
      consumeRoleLease: undefined,
      scope: undefined,
    });
    const parsed = JSON.parse(result.content[0].text);
    expect(parsed).toEqual({
      dispensed: false,
      reason: "queue_empty",
      role: "reviewer",
      scope: "default",
    });
  });
});
