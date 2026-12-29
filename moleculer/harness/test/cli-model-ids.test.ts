import {
  AGY_DEFAULT_MODEL,
  agyArgs,
  agyModelFromEnv,
  buildAgySpawnEnv,
  stripAgyModelPrefix,
} from "../services/agy-cli";
import {
  CODEX_DEFAULT_MODEL,
  codexArgs,
  codexModelFromEnv,
  stripCodexModelPrefix,
} from "../services/codex-cli";
import { resolveBundleModelId } from "../services/model";

describe("moleculer/harness CLI model prefix stripping", () => {
  test("agyModelFromEnv and agyArgs strip leading provider prefixes", () => {
    expect(stripAgyModelPrefix("google/gemini-4-neon-high")).toBe("gemini-4-neon-high");
    expect(stripAgyModelPrefix("agy/gemini-4-carbon-medium")).toBe("gemini-4-carbon-medium");
    expect(stripAgyModelPrefix("gemini-4-neon-high")).toBe("gemini-4-neon-high");
    expect(agyModelFromEnv("google/gemini-4-neon-high")).toBe("gemini-4-neon-high");
    expect(agyModelFromEnv("google/")).toBe(AGY_DEFAULT_MODEL);
    expect(agyArgs({ model: "google/gemini-4-neon-high", prompt: "hi" }).slice(2, 4)).toEqual([
      "--model",
      "gemini-4-neon-high",
    ]);
    expect(agyArgs({ model: "gemini-4-carbon-medium", prompt: "hi" }).slice(2, 4)).toEqual([
      "--model",
      "gemini-4-carbon-medium",
    ]);
  });

  test("buildAgySpawnEnv sets synthetic SSH_CONNECTION on headless Linux", () => {
    const env = buildAgySpawnEnv({ PATH: "/usr/bin" }, "linux");
    expect(env.SSH_CONNECTION).toBe("127.0.0.1 0 127.0.0.1 22");
  });

  test("codexModelFromEnv and codexArgs strip leading codex/ and openai/ prefixes", () => {
    expect(stripCodexModelPrefix("codex/gpt-5.6-luna")).toBe("gpt-5.6-luna");
    expect(stripCodexModelPrefix("openai/gpt-5.6-luna")).toBe("gpt-5.6-luna");
    expect(stripCodexModelPrefix("gpt-5.6-luna")).toBe("gpt-5.6-luna");
    expect(codexModelFromEnv("codex/gpt-5.6-luna")).toBe("gpt-5.6-luna");
    expect(codexModelFromEnv("openai/gpt-5.6-luna")).toBe("gpt-5.6-luna");
    expect(codexModelFromEnv("codex/")).toBe(CODEX_DEFAULT_MODEL);
    expect(codexArgs({ workDir: "/workspace/wd", model: "codex/gpt-5.6-luna" }).slice(5, 7)).toEqual([
      "--model",
      "gpt-5.6-luna",
    ]);
    expect(codexArgs({ workDir: "/workspace/wd", model: "openai/gpt-5.6-luna" }).slice(5, 7)).toEqual([
      "--model",
      "gpt-5.6-luna",
    ]);
  });

  test("resolveBundleModelId keeps bare ids for agy/codex and qualifies opencode", () => {
    expect(resolveBundleModelId("harn-agy-cli", "prov-google", "gemini-4-neon-high", "google")).toBe(
      "gemini-4-neon-high"
    );
    expect(resolveBundleModelId("harn-codex-cli", "prov-codex", "gpt-5.6-luna", "codex")).toBe(
      "gpt-5.6-luna"
    );
    expect(resolveBundleModelId("harn-codex-cli", "prov-openai", "openai/gpt-5.6-luna", "openai")).toBe(
      "gpt-5.6-luna"
    );
    expect(resolveBundleModelId("harn-opencode", "prov-1783906359513", "z-ai/glm-5.3-flash", "nvidia")).toBe(
      "nvidia/z-ai/glm-5.3-flash"
    );
  });
});
