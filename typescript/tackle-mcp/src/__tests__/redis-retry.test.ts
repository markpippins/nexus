import { describe, it, expect, vi } from "vitest";

const captured = vi.hoisted(() => ({ opts: undefined as any }));

vi.mock("ioredis", () => ({
  default: vi.fn(function MockRedis(_url: string, opts: any) {
    captured.opts = opts;
    return { on: vi.fn(), connect: vi.fn(), quit: vi.fn(), get: vi.fn(), keys: vi.fn() };
  }),
}));

vi.mock("pg", () => ({
  Pool: vi.fn(function MockPool() {
    return { query: vi.fn() };
  }),
}));

import { redisRetryDelay } from "../memory";

describe("tackle-mcp Redis reconnect policy (plan 8261684)", () => {
  it("never gives up: delay is a number for any attempt count", () => {
    for (const times of [0, 1, 2, 5, 6, 50, 10_000]) {
      const delay = redisRetryDelay(times);
      expect(typeof delay).toBe("number");
      expect(delay).toBeGreaterThan(0);
      expect(delay).toBeLessThanOrEqual(2000);
    }
  });

  it("uses capped exponential-ish backoff", () => {
    expect(redisRetryDelay(1)).toBe(200);
    expect(redisRetryDelay(3)).toBe(600);
    expect(redisRetryDelay(6)).toBe(1200);
    expect(redisRetryDelay(11)).toBe(2000);
  });

  it("is the retryStrategy wired into the ioredis client", () => {
    expect(captured.opts?.retryStrategy).toBe(redisRetryDelay);
    expect(captured.opts.retryStrategy(6)).not.toBeNull();
  });
});
