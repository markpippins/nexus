import { describe, it, expect } from "vitest";
import { heartbeatServiceId } from "../heartbeat";

describe("heartbeatServiceId", () => {
  it("defaults to 119 when TACKLE_SRV_SERVICE_ID is unset", () => {
    expect(heartbeatServiceId({} as NodeJS.ProcessEnv)).toBe(119);
  });

  it("returns 0 when TACKLE_SRV_SERVICE_ID is 0 (heartbeat disabled)", () => {
    expect(heartbeatServiceId({ TACKLE_SRV_SERVICE_ID: "0" } as NodeJS.ProcessEnv)).toBe(0);
  });

  it("uses a configured positive service id", () => {
    expect(heartbeatServiceId({ TACKLE_SRV_SERVICE_ID: "42" } as NodeJS.ProcessEnv)).toBe(42);
  });

  it("returns 0 for an invalid or non-positive value", () => {
    expect(heartbeatServiceId({ TACKLE_SRV_SERVICE_ID: "abc" } as NodeJS.ProcessEnv)).toBe(0);
    expect(heartbeatServiceId({ TACKLE_SRV_SERVICE_ID: "-1" } as NodeJS.ProcessEnv)).toBe(0);
  });
});
