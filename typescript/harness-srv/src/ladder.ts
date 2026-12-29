/**
 * ladder.ts — widening the failover ladder beyond a role's configured bundles.
 *
 * Why this exists (2026-11-06): the ladder was exactly what
 * tackle.config_bundle contained. A role with three configured rungs had
 * three rungs, and when all three were dead the job died with them — even
 * though the machine had a dozen working providers. The tester bundle spent
 * hours rotating through glm-5.3-flash-free → big-pickle → gpt-oss-120b while
 * `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` answered in ten seconds the
 * whole time. Configuring a role is an expression of intent, not an inventory
 * of what the machine can run.
 *
 * What this adds is a CATALOG: known-good opencode rungs appended to every
 * ladder and ordered by harness + provider preference —
 *
 *     harn-agy-cli → harn-codex-cli → nvidia → opencode → opencode-go → openrouter → ollama → everything else
 *
 * Dedicated CLI harnesses (`harn-agy-cli`, `harn-codex-cli`) use bare model
 * ids without an opencode `<provider>/` prefix, so ranking is harness-aware.
 * Configured `config_bundle` rungs ALWAYS preserve their explicit database
 * `priority` order (`ORDER BY priority ASC`), never reordered by `HARNESS_RANK`
 * or `PROVIDER_MODEL_RANK` — those ranks apply ONLY to unconfigured
 * catalog-appended fallback rungs or exact `priority` ties among configured
 * fallbacks. The configured PRIMARY is never moved: whoever configured the role
 * chose it, and silently replacing or reordering deliberate config_bundle
 * choices would turn explicit database priority into a suggestion.
 *
 * Everything here is pure (no db/redis/env reads apart from the two parsers
 * that take their raw value as an argument) so the ordering rules can be
 * tested without a live database — mirrors run-budget.ts and rung-cooldown.ts.
 */

/**
 * Catalog used when HARNESS_LADDER_CATALOG is unset. Every id below was
 * verified present in `opencode models` on 2026-11-06 — a catalog entry that
 * does not exist burns a rung, which is the exact failure this module is
 * meant to remove.
 *
 * Ordered by the preference rule above; the merge re-sorts by provider rank
 * anyway, so this order only decides ties within one provider.
 */
export const DEFAULT_CATALOG: readonly string[] = [
  // Three Nvidia rungs, not every Nvidia model that was listed: the cap is
  // shared with the configured fallbacks, and a catalog that is all one
  // provider is a single outage away from being useless again.
  "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
  "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
  "nvidia/z-ai/glm-5.3-flash",
  "opencode/nemotron-3.5-lightning-free",
  "opencode/nemotron-3.5-super-vl-free",
  "opencode/big-pickle",
  "opencode-go/glm-5.3-flash",
  // OpenRouter's free-models router: one rung that fans out server-side, so it
  // is a cheap hedge when every named provider is rate-limited.
  "openrouter/openrouter/free",
] as const;

/**
 * Total rungs a ladder may reach. The run's timeout_ms is shared across the
 * whole ladder (see run-budget.ts), so an unbounded catalog would let the
 * widening eat the budget: six is enough to cross the dead providers and
 * still leave the last rung a real slice.
 */
export const DEFAULT_MAX_RUNGS = 6;

/**
 * Harness id for DEFAULT_CATALOG entries: every entry in DEFAULT_CATALOG is an
 * opencode wire model id (`<provider>/<model>`), so catalog rungs execute on
 * `harn-opencode` even when the role's primary harness is `harn-agy-cli` or
 * `harn-codex-cli`.
 */
export const CATALOG_HARNESS_ID = "harn-opencode";

/**
 * opencode provider prefix → preference rank (lower is tried earlier).
 *
 * Nvidia is first because it is the reliable primary here; `opencode` and
 * `opencode-go` follow in that order, then OpenRouter, then local ollama
 * (slow), then anything unrecognised. DeepSeek's own provider is last: its
 * key has been invalid for months, so a rung there is a guaranteed failure.
 */
const PROVIDER_MODEL_RANK: Record<string, number> = {
  nvidia: 0,
  opencode: 1,
  "opencode-go": 2,
  openrouter: 3,
  ollama: 4,
  deepseek: 5,
  "deepseek-ai": 5,
};

const UNKNOWN_PROVIDER_RANK = 6;

/**
 * Harness-level preference rank for dedicated CLI harnesses that use bare model
 * ids (without an opencode `<provider>/` prefix). Ranking them ahead of the
 * opencode provider scale (`HARNESS_RANK_OFFSET + providerRankOfModel(...)`)
 * guarantees configured agy/codex failover rungs never sort behind opencode
 * catalog rungs.
 */
const HARNESS_RANK: Record<string, number> = {
  "harn-agy-cli": 0,
  "harn-codex-cli": 1,
};

const HARNESS_RANK_OFFSET = 2;

/**
 * Preference rank of an opencode wire model id, read from its provider
 * prefix. `nvidia/nvidia/nemotron-…` and `opencode/big-pickle` both split on
 * the FIRST slash, which is the opencode provider in both cases.
 */
export function providerRankOfModel(model: string | null | undefined): number {
  if (!model) return UNKNOWN_PROVIDER_RANK;
  const slash = model.indexOf("/");
  const provider = (slash > 0 ? model.slice(0, slash) : model).trim().toLowerCase();
  return PROVIDER_MODEL_RANK[provider] ?? UNKNOWN_PROVIDER_RANK;
}

/**
 * Harness-aware preference rank for a ladder rung (lower is tried earlier):
 *
 *   harn-agy-cli (0) → harn-codex-cli (1) → opencode providers (2 + providerRankOfModel):
 *     nvidia (2) → opencode (3) → opencode-go (4) → openrouter (5) → ollama (6) → deepseek (7) → unknown (8)
 *
 * For rungs with no `harness_id` or `harn-opencode`, relative ordering matches
 * `providerRankOfModel(rung.model)` identically.
 */
export function rankLadderRung(rung: {
  model?: string | null;
  harness_id?: string | null;
}): number {
  const harness = (rung.harness_id ?? "").trim().toLowerCase();
  if (harness && harness in HARNESS_RANK) {
    return HARNESS_RANK[harness];
  }
  if (harness === "harn-ollama") {
    return HARNESS_RANK_OFFSET + PROVIDER_MODEL_RANK.ollama;
  }
  return HARNESS_RANK_OFFSET + providerRankOfModel(rung.model);
}

/**
 * The catalog from the environment.
 *
 *   unset            → DEFAULT_CATALOG
 *   ""               → empty (explicit opt-out: ladder is config-bundle-only)
 *   "a,b , c"        → ["a", "b", "c"]
 *
 * Blank entries are dropped rather than becoming a rung with no model name.
 */
export function catalogFromEnv(value: string | undefined): string[] {
  if (value === undefined) return [...DEFAULT_CATALOG];
  return value
    .split(",")
    .map((m) => m.trim())
    .filter((m) => m.length > 0);
}

/**
 * The rung cap from the environment. A non-positive or unparseable value uses
 * the default rather than silently disabling the ladder.
 */
export function maxRungsFromEnv(value: string | undefined): number {
  if (value === undefined || value.trim() === "") return DEFAULT_MAX_RUNGS;
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 1) return DEFAULT_MAX_RUNGS;
  return Math.floor(parsed);
}

/** Two ids naming the same model differ by case/whitespace at most. */
function modelKey(model: string | null | undefined): string {
  return (model ?? "").trim().toLowerCase();
}

/** Normalize an optional numeric priority (finite numbers only). */
function finitePriority(priority: number | null | undefined): number | null {
  return typeof priority === "number" && Number.isFinite(priority) ? priority : null;
}

/**
 * Merge catalog rungs into a configured ladder.
 *
 * Rules:
 *  - The configured primary (index 0) stays first, always.
 *  - Configured fallbacks (`configured[1..]`) stay ahead of unconfigured
 *    catalog rungs and preserve their explicit database `priority` order
 *    (`ORDER BY priority ASC`). When `priority` is omitted on configured rungs,
 *    their input order is preserved verbatim. `rankLadderRung` (`HARNESS_RANK`
 *    / `PROVIDER_MODEL_RANK`) is ONLY used to break exact `priority` ties
 *    between configured fallbacks and to order unconfigured catalog-appended
 *    rungs.
 *  - Unconfigured catalog rungs are appended AFTER all configured rungs and
 *    ordered by `rankLadderRung` (`nvidia → opencode → opencode-go →
 *    openrouter → ollama → deepseek → unknown`), then by catalog position.
 *  - A model appears once: a catalog entry equal to a configured rung is
 *    dropped, not duplicated.
 *  - At most `maxRungs` rungs are returned, counting the primary. When the cap
 *    binds, CATALOG rungs are dropped first: a configured rung is an explicit
 *    choice by whoever configured the role, and widening the ladder must not
 *    silently delete it to make room for a default.
 *  - An empty configured ladder stays empty: a role with no bundle has no
 *    model to run, and inventing a primary here would bypass admission
 *    (the routes reject NO_CONFIG before this runs).
 *
 * `makeRung` builds a ladder entry for a catalog model id, so this module
 * never needs to know how attempts carry their harness or provider.
 */
export function mergeLadder<
  T extends { model?: string | null; harness_id?: string | null; priority?: number | null },
>(
  configured: readonly T[],
  catalog: readonly string[],
  makeRung: (model: string) => T,
  maxRungs: number = DEFAULT_MAX_RUNGS,
): T[] {
  if (configured.length === 0) return [];

  const cap = Number.isFinite(maxRungs) && maxRungs >= 1 ? Math.floor(maxRungs) : DEFAULT_MAX_RUNGS;
  const [primary, ...rest] = configured;
  const seen = new Set<string>();
  const primaryKey = modelKey(primary.model);
  if (primaryKey) seen.add(primaryKey);

  const configuredFallbacks: Array<{
    rung: T;
    priority: number | null;
    rank: number;
    index: number;
  }> = [];
  rest.forEach((rung, index) => {
    const key = modelKey(rung.model);
    // A duplicate of the primary (or an earlier fallback) would pay twice for
    // the same provider answer.
    if (key) {
      if (seen.has(key)) return;
      seen.add(key);
    }
    configuredFallbacks.push({
      rung,
      priority: finitePriority(rung.priority),
      rank: rankLadderRung(rung),
      index,
    });
  });

  // Preserve explicit config_bundle priority order; use rankLadderRung ONLY to
  // break exact priority ties. When priority is omitted on either rung, keep
  // the caller's configured array order (which already came from ORDER BY priority ASC).
  configuredFallbacks.sort((a, b) => {
    if (a.priority !== null && b.priority !== null) {
      if (a.priority !== b.priority) return a.priority - b.priority;
      return a.rank - b.rank || a.index - b.index;
    }
    if (a.priority !== null) return -1;
    if (b.priority !== null) return 1;
    return a.index - b.index;
  });

  const catalogFallbacks: Array<{ rung: T; rank: number; index: number }> = [];
  let catalogIndex = 0;
  for (const model of catalog) {
    const key = modelKey(model);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    const catalogRung = makeRung(model);
    catalogFallbacks.push({
      rung: catalogRung,
      rank: rankLadderRung(catalogRung),
      index: catalogIndex++,
    });
  }

  catalogFallbacks.sort((a, b) => a.rank - b.rank || a.index - b.index);

  // Configured rungs always claim capacity ahead of catalog additions, in their
  // explicit priority order; remaining slots up to `cap` are filled from the
  // rank-sorted catalog.
  return [
    primary,
    ...configuredFallbacks.map((c) => c.rung),
    ...catalogFallbacks.map((c) => c.rung),
  ].slice(0, cap);
}
