/**
 * cli-invocation.ts — pure builders for spawning harness CLIs from
 * `POST /config/ai/test` and `POST /config/ai/verify`.
 *
 * Kept dependency-free so every harness's binary, argument vector, working
 * directory, stdin payload, and model-id qualification rule can be unit-tested
 * without a database or child process.
 */

export type HarnessCliType = "agy" | "codex" | "ollama" | "opencode";
export type CliHarnessType = HarnessCliType;

export const AGY_HEADLESS_SSH_CONNECTION = "127.0.0.1 0 127.0.0.1 22";

export interface CliInvocation {
  binary: string;
  args: string[];
  cwd: string;
  stdinText: string | null;
}

export interface ModelRef {
  model_identifier: string;
}

export interface ProviderRef {
  type?: string | null;
  config_json?: string | null;
}

/**
 * Classify a harness row's `invocation_semantics` JSON into the CLI family
 * used to spawn test/verify runs.
 */
export function detectHarnessType(
  invocationSemantics: string | null | undefined,
): HarnessCliType {
  try {
    const sem = JSON.parse(invocationSemantics || "{}");
    const binary = String(sem?.binary || "opencode").toLowerCase();
    if (binary.includes("agy")) return "agy";
    if (binary.includes("codex")) return "codex";
    if (binary.includes("ollama")) return "ollama";
    return "opencode";
  } catch {
    return "opencode";
  }
}

// opencode resolves models as `<providerKey>/<modelId>` (e.g.
// ollama/qwen2.5-coder, nvidia/z-ai/glm-5.2, openrouter/~anthropic/...).
// Passing the bare identifier makes opencode treat the whole string as the
// provider name → ProviderModelNotFoundError "<id>/." — the classic
// "model not found" failure.
//
// The provider key is the models.dev provider id (nvidia, openrouter,
// mistral, opencode-go, ...) — which is NOT expressible in tackle's
// providers.type (CHECK-constrained to openai/anthropic/google/ollama/
// opencode/codex/...). bin/sync_modelsdev_models.py stores the key in
// config_json.opencodeProvider; the type is the fallback for the built-ins
// whose type already matches their models.dev key.
const OPENCODE_PROVIDER_TYPES = [
  "ollama",
  "openai",
  "anthropic",
  "google",
  "codex",
  "opencode",
];

export function opencodeProviderKey(
  provider: ProviderRef | null | undefined,
): string | null {
  if (!provider) return null;
  try {
    const cfg = JSON.parse(provider.config_json || "{}");
    if (cfg?.opencodeProvider) return String(cfg.opencodeProvider);
  } catch {
    /* malformed config_json — fall through to type */
  }
  const t = provider.type ? String(provider.type).toLowerCase() : "";
  return OPENCODE_PROVIDER_TYPES.includes(t) ? t : null;
}

// The canonical reference is ALWAYS `providerKey/modelId` — prefix
// unconditionally. models.dev ids may themselves contain a provider/org
// path (nvidia ids like `z-ai/glm-5.2` or `nvidia/nemotron-3-ultra-
// 550b-a55b`, openrouter ids like `~anthropic/...` or the literal
// `openrouter/free` router) — opencode splits at the first slash and passes
// the remainder to the provider API verbatim, so the identifier must never
// be rewritten or stripped.
export function openCodeModelArg(
  model: ModelRef,
  provider: ProviderRef | null | undefined,
): string {
  const id = model.model_identifier;
  const key = opencodeProviderKey(provider);
  if (!key) return id;
  return `${key}/${id}`;
}

/**
 * Resolve the `--model` argument for a given harness family.
 *
 * `agy` and `codex` take bare `model.model_identifier` values; `opencode`
 * requires `<providerKey>/<modelId>` qualification via `openCodeModelArg`.
 */
export function resolveCliModelId(
  harnessType: HarnessCliType,
  model: ModelRef,
  provider: ProviderRef | null | undefined,
): string {
  if (harnessType === "agy" || harnessType === "codex") {
    return model.model_identifier;
  }
  return openCodeModelArg(model, provider);
}

/**
 * Build the binary, argv, working directory, and optional stdin payload for a
 * single-shot harness CLI invocation.
 */
export function buildCliInvocation(
  harnessType: HarnessCliType,
  modelId: string,
  projectRoot: string,
  prompt: string,
): CliInvocation {
  switch (harnessType) {
    case "agy":
      return {
        binary: "agy",
        args: [
          "--output-format",
          "stream-json",
          "--model",
          modelId,
          "--dangerously-skip-permissions",
          "--print",
          prompt,
        ],
        cwd: projectRoot,
        stdinText: null,
      };
    case "codex":
      return {
        binary: "codex",
        args: [
          "exec",
          "--json",
          "--skip-git-repo-check",
          "--cd",
          projectRoot,
          "--model",
          modelId,
          "--sandbox",
          "read-only",
          "--ephemeral",
          "-",
        ],
        cwd: projectRoot,
        stdinText: prompt,
      };
    case "ollama":
    case "opencode":
    default:
      return {
        binary: harnessType,
        args: [
          "run",
          "--model",
          modelId,
          "--dir",
          projectRoot,
          "--print-logs",
          "--log-level",
          "ERROR",
          prompt,
        ],
        cwd: projectRoot,
        stdinText: null,
      };
  }
}

/**
 * Build the child environment for spawning a harness CLI.
 *
 * On headless Linux (e.g. `systemd --user` services with neither `SSH_CONNECTION`
 * nor `SSH_TTY` set), `agy`'s `composite_token_storage` tries to unlock GNOME
 * keyring and fails as `not signed in` instead of reading its file-based OAuth
 * token store. Setting a synthetic loopback `SSH_CONNECTION` steers `agy` to
 * the file store without mutating the caller's environment.
 */
export function buildCliSpawnEnv(
  harnessType: CliHarnessType,
  baseEnv: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...baseEnv };
  if (
    harnessType === "agy" &&
    platform === "linux" &&
    !env.SSH_CONNECTION?.trim() &&
    !env.SSH_TTY?.trim()
  ) {
    env.SSH_CONNECTION = AGY_HEADLESS_SSH_CONNECTION;
  }
  return env;
}
