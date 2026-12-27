/**
 * Unit test: widening the failover ladder (src/ladder.ts).
 *
 * The property that was missing on 2026-11-06: a role's ladder was exactly its
 * configured bundles, so a role whose three providers were dead had three
 * dead rungs — while nvidia answered in ten seconds the whole time.
 *
 * Usage: npx tsx tests/ladder.test.ts
 */

import {
  CATALOG_HARNESS_ID,
  DEFAULT_CATALOG,
  DEFAULT_MAX_RUNGS,
  catalogFromEnv,
  maxRungsFromEnv,
  mergeLadder,
  providerRankOfModel,
  rankLadderRung,
} from "../src/ladder";

let passed = 0;
let failed = 0;

function check(name: string, cond: boolean, detail?: unknown) {
  if (cond) {
    passed++;
  } else {
    failed++;
    console.error(`FAIL ${name}${detail === undefined ? "" : ` — ${JSON.stringify(detail)}`}`);
  }
}

const rung = (model: string, source: "configured" | "catalog" = "catalog") => ({ model, source });

// ── provider preference ─────────────────────────────────────────────
check("nvidia ranks first", providerRankOfModel("nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b") === 0);
check("opencode ranks second", providerRankOfModel("opencode/big-pickle") === 1);
check("opencode-go ranks third", providerRankOfModel("opencode-go/glm-5.3-flash") === 2);
check("openrouter ranks fourth", providerRankOfModel("openrouter/openrouter/free") === 3);
check("ollama ranks fifth", providerRankOfModel("ollama/qwen2.5-coder") === 4);
check("unknown provider ranks last", providerRankOfModel("someprovider/model") === 6);
check("null model ranks last", providerRankOfModel(null) === 6);
check("prefix match is on the first slash", providerRankOfModel("nvidia/z-ai/glm-5.3-flash") === 0);

// ── catalog parsing ────────────────────────────────────────────────
check("unset catalog uses the default", catalogFromEnv(undefined).length === DEFAULT_CATALOG.length);
check("empty catalog is an explicit opt-out", catalogFromEnv("").length === 0);
check(
  "catalog entries are trimmed and blanks dropped",
  JSON.stringify(catalogFromEnv(" a , b ,, ")) === JSON.stringify(["a", "b"]),
);
check(
  "default catalog starts with nvidia",
  DEFAULT_CATALOG[0].startsWith("nvidia/"),
  DEFAULT_CATALOG[0],
);
check("default catalog includes the openrouter free router", DEFAULT_CATALOG.includes("openrouter/openrouter/free"));
check(
  "default catalog excludes deprecated opencode/glm-5.3-flash-free",
  !DEFAULT_CATALOG.includes("opencode/glm-5.3-flash-free"),
  DEFAULT_CATALOG,
);
check(
  "default catalog includes active opencode/big-pickle",
  DEFAULT_CATALOG.includes("opencode/big-pickle"),
  DEFAULT_CATALOG,
);

check("unset rung cap uses the default", maxRungsFromEnv(undefined) === DEFAULT_MAX_RUNGS);
check("zero rung cap falls back to the default", maxRungsFromEnv("0") === DEFAULT_MAX_RUNGS);
check("garbage rung cap falls back to the default", maxRungsFromEnv("nope") === DEFAULT_MAX_RUNGS);
check("explicit rung cap is honored", maxRungsFromEnv("3") === 3);

// ── merge rules ────────────────────────────────────────────────────
const configured = [
  rung("opencode/big-pickle", "configured"), // primary (currently rate-limited)
  rung("openrouter/openai/gpt-oss-120b", "configured"),
];

const merged = mergeLadder(configured, DEFAULT_CATALOG, (m) => rung(m), DEFAULT_MAX_RUNGS);

check("configured primary stays first", merged[0].model === "opencode/big-pickle", merged[0]);
check("the ladder is widened", merged.length > configured.length, merged.length);
check("the cap is respected", merged.length <= DEFAULT_MAX_RUNGS, merged.length);
check("nvidia is reachable before the openrouter fallback", merged.slice(1).some((r) => r.model.startsWith("nvidia/")));
check(
  "a catalog rung sorts ahead of a lower-ranked configured fallback",
  merged.findIndex((r) => r.model.startsWith("nvidia/")) < merged.findIndex((r) => r.model === "openrouter/openai/gpt-oss-120b"),
  merged.map((r) => r.model),
);
check(
  "configured fallbacks are not dropped while under the cap",
  merged.some((r) => r.model === "openrouter/openai/gpt-oss-120b"),
);
check(
  "no model appears twice",
  new Set(merged.map((r) => r.model)).size === merged.length,
  merged.map((r) => r.model),
);

// A configured rung that is already in the catalog must not be duplicated.
const overlap = mergeLadder(
  [rung("opencode/nemotron-3.5-lightning-free"), rung("opencode/nemotron-3.5-lightning-free")],
  DEFAULT_CATALOG,
  (m) => rung(m),
  10,
);
check(
  "duplicate configured rungs collapse to one",
  overlap.filter((r) => r.model === "opencode/nemotron-3.5-lightning-free").length === 1,
  overlap.map((r) => r.model),
);

// Order within one provider is preserved (configured order, not catalog order).
const sameProvider = mergeLadder(
  [rung("opencode/primary"), rung("opencode/second"), rung("opencode/third")],
  [],
  (m) => rung(m),
  10,
);
check(
  "configured order survives inside one provider",
  sameProvider.map((r) => r.model).join(",") === "opencode/primary,opencode/second,opencode/third",
  sameProvider.map((r) => r.model),
);

// The cap removes from the END of the preference order, never the primary.
const capped = mergeLadder(configured, DEFAULT_CATALOG, (m) => rung(m), 3);
check("cap keeps the primary", capped[0].model === "opencode/big-pickle");
check("cap yields exactly the cap", capped.length === 3, capped.length);

// No configured bundle → no ladder. Admission rejects this upstream; inventing
// a primary here would bypass it.
check("an empty configured ladder stays empty", mergeLadder([], DEFAULT_CATALOG, (m) => rung(m)).length === 0);

// An unset primary model is preserved rather than silently dropped.
const unsetPrimary = mergeLadder([{ model: undefined }, { model: "opencode/big-pickle" }], [], (m) => rung(m), 5);
check("an unset primary keeps its slot", unsetPrimary.length === 2 && unsetPrimary[0].model === undefined);
check("an unset primary does not block dedupe of the fallback", unsetPrimary[1].model === "opencode/big-pickle");

// Opting out of the catalog leaves the configured ladder as-is.
check(
  "empty catalog leaves the configured ladder untouched",
  JSON.stringify(mergeLadder(configured, [], (m) => rung(m), 5)) === JSON.stringify(configured),
);

// ── harness-aware ranking & mixed-harness ladders ──────────────────
const harnessRung = (
  model: string,
  harness_id: string,
  source: "configured" | "catalog" = "catalog",
) => ({ model, harness_id, source });

check("catalog harness id is harn-opencode", CATALOG_HARNESS_ID === "harn-opencode");
check(
  "harn-agy-cli bare model ranks ahead of harn-codex-cli",
  rankLadderRung({ model: "gemini-4-carbon-medium", harness_id: "harn-agy-cli" }) <
    rankLadderRung({ model: "gpt-5.6-luna", harness_id: "harn-codex-cli" }),
);
check(
  "harn-codex-cli bare model ranks ahead of nvidia opencode catalog rung",
  rankLadderRung({ model: "gpt-5.6-luna", harness_id: "harn-codex-cli" }) <
    rankLadderRung({ model: "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", harness_id: "harn-opencode" }),
);
check(
  "harn-opencode preserves provider order",
  rankLadderRung({ model: "nvidia/z-ai/glm-5.3-flash", harness_id: "harn-opencode" }) <
    rankLadderRung({ model: "opencode/big-pickle", harness_id: "harn-opencode" }) &&
    rankLadderRung({ model: "opencode/big-pickle", harness_id: "harn-opencode" }) <
      rankLadderRung({ model: "openrouter/openrouter/free", harness_id: "harn-opencode" }),
);
check(
  "harn-ollama bare model matches ollama provider tier",
  rankLadderRung({ model: "qwen2.5-coder", harness_id: "harn-ollama" }) ===
    rankLadderRung({ model: "ollama/qwen2.5-coder", harness_id: "harn-opencode" }),
);

// Mixed ladder 1: agy primary + codex fallback + opencode fallbacks + DEFAULT_CATALOG.
const agyPrimaryConfigured = [
  harnessRung("gemini-4-carbon-medium", "harn-agy-cli", "configured"),
  harnessRung("gemini-4-carbon-high", "harn-agy-cli", "configured"),
  harnessRung("gpt-5.6-luna", "harn-codex-cli", "configured"),
  harnessRung("openrouter/openai/gpt-oss-120b", "harn-opencode", "configured"),
];
const agyPrimaryMerged = mergeLadder(
  agyPrimaryConfigured,
  DEFAULT_CATALOG,
  (m) => harnessRung(m, CATALOG_HARNESS_ID, "catalog"),
  DEFAULT_MAX_RUNGS,
);
check("agy primary stays first", agyPrimaryMerged[0].model === "gemini-4-carbon-medium", agyPrimaryMerged[0]);
check(
  "secondary agy fallback stays at index 1 ahead of codex and catalog",
  agyPrimaryMerged[1].model === "gemini-4-carbon-high",
  agyPrimaryMerged.map((r) => `${r.harness_id}:${r.model}`),
);
check(
  "codex fallback stays at index 2 ahead of all opencode catalog rungs",
  agyPrimaryMerged[2].model === "gpt-5.6-luna" && agyPrimaryMerged[2].harness_id === "harn-codex-cli",
  agyPrimaryMerged.map((r) => `${r.harness_id}:${r.model}`),
);
check(
  "codex fallback beats first nvidia catalog rung",
  agyPrimaryMerged.findIndex((r) => r.model === "gpt-5.6-luna") <
    agyPrimaryMerged.findIndex((r) => r.source === "catalog"),
  agyPrimaryMerged.map((r) => `${r.source}:${r.model}`),
);
check(
  "configured openrouter fallback survives alongside catalog under DEFAULT_MAX_RUNGS",
  agyPrimaryMerged.some((r) => r.model === "openrouter/openai/gpt-oss-120b"),
  agyPrimaryMerged.map((r) => r.model),
);
check(
  "catalog rungs carry harn-opencode harness_id",
  agyPrimaryMerged.filter((r) => r.source === "catalog").every((r) => r.harness_id === "harn-opencode"),
  agyPrimaryMerged.filter((r) => r.source === "catalog"),
);

// Mixed ladder 2: opencode primary + agy/codex fallbacks + DEFAULT_CATALOG.
const opencodePrimaryConfigured = [
  harnessRung("opencode/big-pickle", "harn-opencode", "configured"),
  harnessRung("gpt-5.6-luna", "harn-codex-cli", "configured"),
  harnessRung("gemini-4-carbon-medium", "harn-agy-cli", "configured"),
];
const opencodePrimaryMerged = mergeLadder(
  opencodePrimaryConfigured,
  DEFAULT_CATALOG,
  (m) => harnessRung(m, CATALOG_HARNESS_ID, "catalog"),
  DEFAULT_MAX_RUNGS,
);
check(
  "opencode primary stays first",
  opencodePrimaryMerged[0].model === "opencode/big-pickle",
  opencodePrimaryMerged[0],
);
check(
  "agy fallback sorts ahead of codex fallback and all catalog rungs",
  opencodePrimaryMerged[1].model === "gemini-4-carbon-medium" &&
    opencodePrimaryMerged[1].harness_id === "harn-agy-cli",
  opencodePrimaryMerged.map((r) => `${r.harness_id}:${r.model}`),
);
check(
  "codex fallback sorts right after agy and ahead of all catalog rungs",
  opencodePrimaryMerged[2].model === "gpt-5.6-luna" &&
    opencodePrimaryMerged[2].harness_id === "harn-codex-cli",
  opencodePrimaryMerged.map((r) => `${r.harness_id}:${r.model}`),
);
check(
  "catalog nvidia rungs start only after agy and codex fallbacks",
  opencodePrimaryMerged[3].model.startsWith("nvidia/") && opencodePrimaryMerged[3].source === "catalog",
  opencodePrimaryMerged.map((r) => `${r.source}:${r.model}`),
);

// Tight maxRungs cap must never drop agy or codex fallbacks in favor of catalog rungs.
const mixedCapped = mergeLadder(
  opencodePrimaryConfigured,
  DEFAULT_CATALOG,
  (m) => harnessRung(m, CATALOG_HARNESS_ID, "catalog"),
  3,
);
check(
  "tight maxRungs=3 keeps opencode primary, agy fallback, and codex fallback",
  JSON.stringify(mixedCapped.map((r) => r.model)) ===
    JSON.stringify(["opencode/big-pickle", "gemini-4-carbon-medium", "gpt-5.6-luna"]),
  mixedCapped.map((r) => r.model),
);

console.log(`\n${passed} passed, ${failed} failed`);
if (failed > 0) process.exit(1);
