/**
 * Content-addressed doctrine snapshots — port of
 * python/peb-kernel/src/peb_kernel/doctrine.py (used by the keychains outbox
 * provenance path).
 */
import { canonicalJson, sha256Hex } from "./domain.js";

export const SNAPSHOT_SCHEMA_VERSION = 1;
const SHA256_RE = /^sha256:[0-9a-f]{64}$/;

function contentHash(value: unknown): string {
  if (typeof value === "string" && SHA256_RE.test(value)) return value;
  const raw = typeof value === "string" ? value : canonicalJson(value);
  return "sha256:" + sha256Hex(raw);
}

function requireHash(value: unknown, field: string): string {
  if (typeof value !== "string" || !SHA256_RE.test(value)) {
    throw new Error(`${field} must be a sha256:<64 lowercase hex> reference`);
  }
  return value;
}

export interface DoctrineSnapshot {
  schema_version: number;
  snapshot_id: string;
  system_prompt_hash: string;
  bootstrap_hash: string;
  active_procedure_cards: string[];
}

export function buildDoctrineSnapshot(input: {
  system_prompt?: unknown;
  bootstrap?: unknown;
  active_procedure_cards?: unknown;
}): DoctrineSnapshot {
  const systemPrompt = input.system_prompt;
  const bootstrap = input.bootstrap;
  const cardsRaw = input.active_procedure_cards;
  if (typeof systemPrompt !== "string" || typeof bootstrap !== "string") {
    throw new TypeError("system_prompt and bootstrap must be strings");
  }
  if (
    typeof cardsRaw === "string" ||
    Buffer.isBuffer(cardsRaw) ||
    (cardsRaw !== null && typeof cardsRaw === "object" && !Array.isArray(cardsRaw))
  ) {
    throw new TypeError("active_procedure_cards must be a sequence of card contents");
  }
  const cards = [...new Set((cardsRaw as unknown[]).map((card) => contentHash(card)))].sort();
  const systemPromptHash = contentHash(systemPrompt);
  const bootstrapHash = contentHash(bootstrap);
  const payload = {
    schema_version: SNAPSHOT_SCHEMA_VERSION,
    system_prompt_hash: systemPromptHash,
    bootstrap_hash: bootstrapHash,
    active_procedure_cards: cards,
  };
  return {
    ...payload,
    snapshot_id: contentHash(payload),
  };
}

export function doctrineSnapshotFromDict(raw: unknown): DoctrineSnapshot {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error("doctrine snapshot must be an object");
  }
  const obj = raw as Record<string, unknown>;
  if (obj.schema_version !== SNAPSHOT_SCHEMA_VERSION) {
    throw new Error("unsupported doctrine snapshot schema version");
  }
  const snapshotId = requireHash(obj.snapshot_id, "doctrine_snapshot_id");
  const systemPromptHash = requireHash(obj.system_prompt_hash, "system_prompt_hash");
  const bootstrapHash = requireHash(obj.bootstrap_hash, "bootstrap_hash");
  const cards = obj.active_procedure_cards;
  if (!Array.isArray(cards)) throw new Error("active_procedure_cards must be an array");
  const normalized = cards.map((card) => requireHash(card, "active_procedure_cards[]"));
  if (new Set(normalized).size !== normalized.length) {
    throw new Error("active_procedure_cards must not contain duplicates");
  }
  if (JSON.stringify([...normalized].sort()) !== JSON.stringify(normalized)) {
    throw new Error("active_procedure_cards must be sorted");
  }
  const expected = buildDoctrineSnapshot({
    system_prompt: systemPromptHash,
    bootstrap: bootstrapHash,
    active_procedure_cards: normalized,
  });
  if (expected.snapshot_id !== snapshotId) {
    throw new Error("doctrine snapshot content address mismatch");
  }
  return expected;
}
