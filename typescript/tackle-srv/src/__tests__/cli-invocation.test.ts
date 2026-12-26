import { describe, expect, it } from "vitest";
import {
  AGY_HEADLESS_SSH_CONNECTION,
  buildCliInvocation,
  buildCliSpawnEnv,
  detectHarnessType,
  openCodeModelArg,
  resolveCliModelId,
} from "../cli-invocation.js";

describe("detectHarnessType", () => {
  it("recognizes agy binaries", () => {
    expect(detectHarnessType(JSON.stringify({ binary: "agy" }))).toBe("agy");
    expect(detectHarnessType(JSON.stringify({ binary: "/usr/local/bin/agy" }))).toBe("agy");
    expect(detectHarnessType(JSON.stringify({ binary: "AGY-CLI" }))).toBe("agy");
  });

  it("recognizes codex binaries", () => {
    expect(detectHarnessType(JSON.stringify({ binary: "codex" }))).toBe("codex");
    expect(detectHarnessType(JSON.stringify({ binary: "/opt/bin/codex" }))).toBe("codex");
  });

  it("recognizes ollama binaries", () => {
    expect(detectHarnessType(JSON.stringify({ binary: "ollama" }))).toBe("ollama");
  });

  it("falls back to opencode for opencode, missing, or malformed semantics", () => {
    expect(detectHarnessType(JSON.stringify({ binary: "opencode" }))).toBe("opencode");
    expect(detectHarnessType(JSON.stringify({}))).toBe("opencode");
    expect(detectHarnessType(null)).toBe("opencode");
    expect(detectHarnessType(undefined)).toBe("opencode");
    expect(detectHarnessType("{not-json")).toBe("opencode");
  });
});

describe("resolveCliModelId & openCodeModelArg", () => {
  const googleProvider = { type: "google", config_json: "{}" };
  const openaiProvider = { type: "openai", config_json: "{}" };
  const nvidiaProvider = {
    type: "openai-compat",
    config_json: JSON.stringify({ opencodeProvider: "nvidia" }),
  };

  it("returns bare model_identifier for agy even when provider has a key", () => {
    expect(
      resolveCliModelId("agy", { model_identifier: "gemini-3-pro-high" }, googleProvider),
    ).toBe("gemini-3-pro-high");
    expect(
      resolveCliModelId("agy", { model_identifier: "claude-opus-4-6" }, nvidiaProvider),
    ).toBe("claude-opus-4-6");
  });

  it("returns bare model_identifier for codex even when provider has a key", () => {
    expect(
      resolveCliModelId("codex", { model_identifier: "gpt-5.3-codex" }, openaiProvider),
    ).toBe("gpt-5.3-codex");
    expect(
      resolveCliModelId("codex", { model_identifier: "o4-mini" }, nvidiaProvider),
    ).toBe("o4-mini");
  });

  it("provider-qualifies model_identifier for opencode", () => {
    expect(
      resolveCliModelId("opencode", { model_identifier: "z-ai/glm-5.2" }, nvidiaProvider),
    ).toBe("nvidia/z-ai/glm-5.2");
    expect(
      resolveCliModelId("opencode", { model_identifier: "qwen2.5-coder" }, {
        type: "ollama",
        config_json: "{}",
      }),
    ).toBe("ollama/qwen2.5-coder");
  });

  it("leaves model_identifier bare for opencode when provider has no opencode key", () => {
    expect(
      openCodeModelArg({ model_identifier: "custom-model" }, null),
    ).toBe("custom-model");
    expect(
      resolveCliModelId("opencode", { model_identifier: "custom-model" }, {
        type: "custom",
        config_json: "{}",
      }),
    ).toBe("custom-model");
  });
});

describe("buildCliInvocation", () => {
  const projectRoot = "/home/codex/dev";
  const prompt = "Reply with the single word OK and nothing else.";

  it("builds agy invocation with stream-json and positional --print prompt", () => {
    const inv = buildCliInvocation("agy", "gemini-3-pro-high", projectRoot, prompt);
    expect(inv).toEqual({
      binary: "agy",
      args: [
        "--output-format",
        "stream-json",
        "--model",
        "gemini-3-pro-high",
        "--dangerously-skip-permissions",
        "--print",
        prompt,
      ],
      cwd: projectRoot,
      stdinText: null,
    });
  });

  it("builds codex invocation with exec flags and prompt piped via stdin", () => {
    const inv = buildCliInvocation("codex", "gpt-5.3-codex", projectRoot, prompt);
    expect(inv).toEqual({
      binary: "codex",
      args: [
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--cd",
        projectRoot,
        "--model",
        "gpt-5.3-codex",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "-",
      ],
      cwd: projectRoot,
      stdinText: prompt,
    });
  });

  it("preserves exact opencode invocation args and qualified model id", () => {
    const inv = buildCliInvocation("opencode", "nvidia/z-ai/glm-5.2", projectRoot, prompt);
    expect(inv).toEqual({
      binary: "opencode",
      args: [
        "run",
        "--model",
        "nvidia/z-ai/glm-5.2",
        "--dir",
        projectRoot,
        "--print-logs",
        "--log-level",
        "ERROR",
        prompt,
      ],
      cwd: projectRoot,
      stdinText: null,
    });
  });
});

describe("buildCliSpawnEnv", () => {
  it("sets synthetic SSH_CONNECTION for headless Linux agy when SSH_CONNECTION and SSH_TTY are absent", () => {
    const base: NodeJS.ProcessEnv = { PATH: "/usr/bin", HOME: "/home/codex" };
    const env = buildCliSpawnEnv("agy", base, "linux");
    expect(env).toEqual({
      PATH: "/usr/bin",
      HOME: "/home/codex",
      SSH_CONNECTION: AGY_HEADLESS_SSH_CONNECTION,
    });
    expect(env.SSH_CONNECTION).toBe("127.0.0.1 0 127.0.0.1 22");
    expect(base.SSH_CONNECTION).toBeUndefined();
  });

  it("sets synthetic SSH_CONNECTION for headless Linux agy when SSH_CONNECTION and SSH_TTY are empty", () => {
    const base: NodeJS.ProcessEnv = { SSH_CONNECTION: "", SSH_TTY: "   " };
    const env = buildCliSpawnEnv("agy", base, "linux");
    expect(env.SSH_CONNECTION).toBe("127.0.0.1 0 127.0.0.1 22");
    expect(base.SSH_CONNECTION).toBe("");
  });

  it("preserves existing SSH_CONNECTION on Linux agy", () => {
    const base: NodeJS.ProcessEnv = { SSH_CONNECTION: "10.0.0.1 51234 10.0.0.2 22" };
    const env = buildCliSpawnEnv("agy", base, "linux");
    expect(env).toEqual({ SSH_CONNECTION: "10.0.0.1 51234 10.0.0.2 22" });
    expect(env).not.toBe(base);
  });

  it("leaves SSH_CONNECTION unset when SSH_TTY is present on Linux agy", () => {
    const base: NodeJS.ProcessEnv = { SSH_TTY: "/dev/pts/1" };
    const env = buildCliSpawnEnv("agy", base, "linux");
    expect(env).toEqual({ SSH_TTY: "/dev/pts/1" });
    expect(env.SSH_CONNECTION).toBeUndefined();
  });

  it("leaves env unchanged on non-Linux platforms", () => {
    const base: NodeJS.ProcessEnv = { HOME: "/Users/codex" };
    expect(buildCliSpawnEnv("agy", base, "darwin")).toEqual({ HOME: "/Users/codex" });
    expect(buildCliSpawnEnv("agy", base, "win32")).toEqual({ HOME: "/Users/codex" });
  });

  it("leaves env unchanged for non-agy harnesses on Linux", () => {
    const base: NodeJS.ProcessEnv = { PATH: "/usr/bin" };
    expect(buildCliSpawnEnv("codex", base, "linux")).toEqual({ PATH: "/usr/bin" });
    expect(buildCliSpawnEnv("opencode", base, "linux")).toEqual({ PATH: "/usr/bin" });
    expect(buildCliSpawnEnv("ollama", base, "linux")).toEqual({ PATH: "/usr/bin" });
  });
});
