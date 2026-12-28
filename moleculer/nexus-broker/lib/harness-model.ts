/**
 * harness-model.ts — model-id resolution and failover ladder construction
 * for worker.harness (side-effect-free).
 *
 * Key invariant:
 *   - `harn-opencode` (binary `opencode`) expects provider-qualified wire ids
 *     (`<opencode-provider>/<model_identifier>`, e.g. `nvidia/z-ai/glm-5.3-flash`).
 *   - `harn-agy-cli` (binary `agy`), `harn-codex-cli` (binary `codex`), and
 *     `harn-ollama` (binary `ollama`) expect the BARE `model_identifier`
 *     (e.g. `gemini-4-carbon-medium`, `gpt-5.6-luna`, `qwen2.5-coder`), NOT an
 *     opencode-prefixed `provider/model`.
 *   - Every rung in the failover ladder carries and preserves its own
 *     `harness_id` rather than hardcoding `'harn-opencode'`.
 */

export const OPENCODE_PROVIDER_BY_TACKLE: Record<string, string> = {
  "prov-1783906359513": "nvidia",
  "prov-1782144397043": "openrouter",
  "prov-opencode-go": "opencode-go",
  "prov-opencode": "opencode",
  "prov-ollama": "ollama",
  "prov-deepseek": "deepseek",
};

export const PROVIDER_RANK: Record<string, number> = {
  "prov-nvidia": 0,
  "prov-1783906359513": 0,
  "prov-openrouter": 1,
  "prov-1782144397043": 1,
  "prov-opencode-go": 2,
  "prov-opencode": 3,
  "prov-ollama": 4,
  "prov-deepseek": 5,
};

/** Harnesses that take the bare model_identifier rather than opencode's provider/model. */
export const BARE_MODEL_HARNESS_IDS: ReadonlySet<string> = new Set([
  "harn-agy-cli",
  "harn-codex-cli",
  "harn-ollama",
]);

/** True when a harness/binary expects the bare model_identifier without an opencode provider prefix. */
export function usesBareModelIdentifier(
  harnessId?: string | null,
  binary?: string | null,
): boolean {
  const h = (harnessId ?? "").trim();
  if (BARE_MODEL_HARNESS_IDS.has(h)) return true;
  const b = (binary ?? "").trim();
  return b === "agy" || b === "codex" || b === "ollama";
}

export function opencodeProviderFromConfig(configJson: unknown): string | undefined {
  if (!configJson) return undefined;
  try {
    const parsed =
      typeof configJson === "string"
        ? (JSON.parse(configJson) as Record<string, unknown>)
        : (configJson as Record<string, unknown>);
    const name = parsed?.opencodeProvider;
    return typeof name === "string" && name.length > 0 ? name : undefined;
  } catch {
    return undefined;
  }
}

export function opencodeModelId(
  providerId: string,
  modelIdentifier: string,
  override?: string,
): string {
  const provider = override || OPENCODE_PROVIDER_BY_TACKLE[providerId];
  if (provider) return `${provider}/${modelIdentifier}`;
  const slash = modelIdentifier.indexOf("/");
  if (slash > 0) return modelIdentifier.slice(0, slash) + "/" + modelIdentifier;
  return modelIdentifier;
}

/**
 * Resolve the model value to pass on the wire for a specific harness/binary.
 *
 * Returns bare `modelIdentifier` (stripped of any leading provider prefix for
 * `harn-agy-cli`/`harn-codex-cli`) for `harn-agy-cli`, `harn-codex-cli`, and
 * `harn-ollama` (or binaries `agy`/`codex`/`ollama`); returns the
 * opencode-prefixed wire id otherwise.
 */
export function resolveHarnessModelId(params: {
  harnessId?: string | null;
  binary?: string | null;
  providerId?: string | null;
  modelIdentifier: string;
  opencodeProviderOverride?: string;
}): string {
  const { harnessId, binary, providerId, modelIdentifier, opencodeProviderOverride } = params;
  if (usesBareModelIdentifier(harnessId, binary)) {
    const h = (harnessId ?? "").trim().toLowerCase();
    const b = (binary ?? "").trim().toLowerCase();
    if (h === "harn-agy-cli" || h === "harn-codex-cli" || b === "agy" || b === "codex") {
      const trimmed = modelIdentifier.trim();
      const slash = trimmed.lastIndexOf("/");
      const bare = slash >= 0 ? trimmed.slice(slash + 1).trim() : trimmed;
      return bare || trimmed;
    }
    return modelIdentifier;
  }
  return opencodeModelId(providerId ?? "", modelIdentifier, opencodeProviderOverride);
}

export interface RawConfigBundleRow {
  model_identifier: string;
  provider_id?: string | null;
  provider_name?: string | null;
  provider_type?: string | null;
  api_key?: string | null;
  provider_config_json?: unknown;
  endpoint_url?: string | null;
  harness_id?: string | null;
  harness_name?: string | null;
  invocation_semantics?: unknown;
  invocation_mode?: string | null;
  priority?: number | null;
}

export interface ResolvedFallbackModel {
  priority: number;
  model_identifier: string;
  opencode_model_id: string;
  provider_id: string;
  provider_config_json: unknown;
  provider_type: string;
  api_key: string | null;
  endpoint_url: string | null;
  harness_id: string;
  harness_name: string;
  invocation_semantics: Record<string, any>;
  invocation_mode: string;
}

export interface ResolvedModelConfig {
  model_identifier: string;
  provider_id: string;
  provider_name: string;
  provider_type: string;
  provider_config_json: unknown;
  api_key: string | null;
  endpoint_url: string | null;
  harness_id: string;
  harness_name: string;
  invocation_semantics: Record<string, any>;
  invocation_mode: string;
  fallback_models: ResolvedFallbackModel[];
  /** Effective model wire id for the primary harness (bare for agy/codex/ollama, prefixed for opencode). */
  opencode_model_id: string;
}

function parseJsonObject(v: unknown): Record<string, any> {
  if (!v) return {};
  if (typeof v === "string") {
    try {
      return JSON.parse(v) as Record<string, any>;
    } catch {
      return {};
    }
  }
  return typeof v === "object" ? (v as Record<string, any>) : {};
}

/**
 * Pure row-to-model-config builder shared by `HarnessWorker.resolveRoleModel`
 * and unit tests.
 */
export function buildResolvedModelConfig(
  rows: RawConfigBundleRow[],
): ResolvedModelConfig | null {
  if (rows.length === 0) return null;

  const sorted = [...rows].sort(
    (a, b) =>
      (a.priority ?? 0) - (b.priority ?? 0) ||
      (PROVIDER_RANK[a.provider_id ?? ""] ?? 6) - (PROVIDER_RANK[b.provider_id ?? ""] ?? 6),
  );

  const primary = sorted[0];
  const primarySemantics = parseJsonObject(primary.invocation_semantics);
  const primaryHarnessId = primary.harness_id ?? "";

  const fallbacks: ResolvedFallbackModel[] = sorted.slice(1).map((f) => {
    const semantics = parseJsonObject(f.invocation_semantics);
    const fallbackHarnessId = f.harness_id ?? "";
    return {
      priority: f.priority ?? 0,
      model_identifier: f.model_identifier,
      opencode_model_id: resolveHarnessModelId({
        harnessId: fallbackHarnessId,
        binary: semantics?.binary,
        providerId: f.provider_id ?? "",
        modelIdentifier: f.model_identifier,
        opencodeProviderOverride: opencodeProviderFromConfig(f.provider_config_json),
      }),
      provider_id: f.provider_id ?? "",
      provider_config_json: f.provider_config_json ?? null,
      provider_type: f.provider_type ?? "",
      api_key: f.api_key ?? null,
      endpoint_url: f.endpoint_url ?? null,
      harness_id: fallbackHarnessId,
      harness_name: f.harness_name ?? "",
      invocation_semantics: semantics,
      invocation_mode: f.invocation_mode ?? "",
    };
  });

  return {
    model_identifier: primary.model_identifier,
    provider_id: primary.provider_id ?? "",
    provider_name: primary.provider_name ?? "",
    provider_type: primary.provider_type ?? "",
    provider_config_json: primary.provider_config_json ?? null,
    api_key: primary.api_key ?? null,
    endpoint_url: primary.endpoint_url ?? null,
    harness_id: primaryHarnessId,
    harness_name: primary.harness_name ?? "",
    invocation_semantics: primarySemantics,
    invocation_mode: primary.invocation_mode ?? "",
    fallback_models: fallbacks,
    opencode_model_id: resolveHarnessModelId({
      harnessId: primaryHarnessId,
      binary: primarySemantics?.binary,
      providerId: primary.provider_id ?? "",
      modelIdentifier: primary.model_identifier,
      opencodeProviderOverride: opencodeProviderFromConfig(primary.provider_config_json),
    }),
  };
}

export interface HarnessLadderRung {
  model: string | undefined;
  model_identifier: string | undefined;
  harness_id: string;
  source: "primary" | "fallback";
}

/**
 * Build the failover attempt ladder for a run.
 *
 * - Primary rung uses `harnessIdOverride` (if given), else the primary bundle's
 *   `harness_id`, else `defaultHarnessId`.
 * - Each fallback rung keeps its own `harness_id` (falling back only to
 *   `defaultHarnessId` when unset — never hardcoded `'harn-opencode'`).
 * - Model wire id is resolved per rung against that rung's effective
 *   `harness_id` so `harn-agy-cli` / `harn-codex-cli` / `harn-ollama` always
 *   receive the bare `model_identifier` while `harn-opencode` receives the
 *   opencode-prefixed id.
 */
export function buildAttemptLadder(params: {
  resolvedModel: ResolvedModelConfig | null;
  defaultHarnessId: string;
  harnessIdOverride?: string | null;
}): HarnessLadderRung[] {
  const { resolvedModel, defaultHarnessId, harnessIdOverride } = params;
  const primaryHarnessId =
    (harnessIdOverride && harnessIdOverride.trim()) ||
    resolvedModel?.harness_id ||
    defaultHarnessId;

  if (!resolvedModel) {
    return [
      {
        model: undefined,
        model_identifier: undefined,
        harness_id: primaryHarnessId,
        source: "primary",
      },
    ];
  }

  const ladder: HarnessLadderRung[] = [];
  const seen = new Set<string>();

  const pushRung = (rung: HarnessLadderRung) => {
    const key = `${rung.harness_id.trim().toLowerCase()}::${(rung.model ?? "").trim().toLowerCase()}`;
    if (seen.has(key)) return;
    seen.add(key);
    ladder.push(rung);
  };

  // Re-resolve primary model against primaryHarnessId so an explicit
  // harnessIdOverride (e.g. forcing harn-agy-cli or harn-codex-cli) still gets
  // the bare model_identifier rather than an opencode-prefixed string.
  const primaryBinary =
    harnessIdOverride && harnessIdOverride.trim() && harnessIdOverride !== resolvedModel.harness_id
      ? undefined
      : resolvedModel.invocation_semantics?.binary;
  pushRung({
    model: resolveHarnessModelId({
      harnessId: primaryHarnessId,
      binary: primaryBinary,
      providerId: resolvedModel.provider_id,
      modelIdentifier: resolvedModel.model_identifier,
      opencodeProviderOverride: opencodeProviderFromConfig(resolvedModel.provider_config_json),
    }),
    model_identifier: resolvedModel.model_identifier,
    harness_id: primaryHarnessId,
    source: "primary",
  });

  for (const f of resolvedModel.fallback_models ?? []) {
    const fallbackHarnessId = f.harness_id || defaultHarnessId;
    pushRung({
      model: resolveHarnessModelId({
        harnessId: fallbackHarnessId,
        binary: f.invocation_semantics?.binary,
        providerId: f.provider_id,
        modelIdentifier: f.model_identifier,
        opencodeProviderOverride: opencodeProviderFromConfig(f.provider_config_json),
      }),
      model_identifier: f.model_identifier,
      harness_id: fallbackHarnessId,
      source: "fallback",
    });
  }

  return ladder;
}
