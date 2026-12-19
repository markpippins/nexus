/**
 * Pure PEB domain types — port of python/peb-kernel/src/peb_kernel/domain.py.
 *
 * No framework or database imports here: the governance rules are exercised
 * deterministically in isolation. Field names and wire shapes match the
 * Python FastAPI kernel exactly (camelCase transaction payloads, snake_case
 * admission responses).
 */
import { createHash, randomUUID } from "node:crypto";

export const ADMISSION_PATHS = ["VALIDATE", "MUTATE", "REPORT_VIOLATION", "UNKNOWN"] as const;
export type AdmissionPathName = (typeof ADMISSION_PATHS)[number];

export const ADMISSION_RESULTS = ["ALLOWED", "REJECTED", "ROUTED"] as const;
export type AdmissionResultName = (typeof ADMISSION_RESULTS)[number];

export class AdmissionPath {
  readonly value: AdmissionPathName;

  private constructor(value: AdmissionPathName) {
    this.value = value;
  }

  static VALIDATE = new AdmissionPath("VALIDATE");
  static MUTATE = new AdmissionPath("MUTATE");
  static REPORT_VIOLATION = new AdmissionPath("REPORT_VIOLATION");
  static UNKNOWN = new AdmissionPath("UNKNOWN");

  static fromToolName(toolName: string | null | undefined): AdmissionPath {
    if (toolName === null || toolName === undefined) return AdmissionPath.UNKNOWN;
    if (
      toolName === "peb_validate_transition" ||
      toolName === "peb_check_invariants" ||
      toolName === "peb_validate_transform"
    ) {
      return AdmissionPath.VALIDATE;
    }
    if (
      toolName === "peb_record_decision" ||
      toolName === "peb_append_trace_segment" ||
      toolName === "peb_request_clarification" ||
      toolName === "peb_extension_proposal" ||
      toolName === "peb_admit_git_execution_claim"
    ) {
      return AdmissionPath.MUTATE;
    }
    if (toolName === "peb_report_violation") return AdmissionPath.REPORT_VIOLATION;
    return AdmissionPath.UNKNOWN;
  }

  defaultAdmissionResult(): AdmissionResultName {
    if (this.value === "VALIDATE" || this.value === "MUTATE") return "ALLOWED";
    if (this.value === "REPORT_VIOLATION") return "REJECTED";
    return "ROUTED";
  }

  is(other: AdmissionPath): boolean {
    return this.value === other.value;
  }
}

export const DECISION_STATUSES = ["DRAFT", "ACCEPTED", "SUPERSEDED", "REJECTED"] as const;
export type DecisionStatusName = (typeof DECISION_STATUSES)[number];

export const ENTROPY_CLASSES = ["COLLAPSER", "SHAPER", "NEUTRAL"] as const;
export type EntropyClassName = (typeof ENTROPY_CLASSES)[number];

export const VIOLATION_SEVERITIES = ["HARD", "SOFT"] as const;
export type ViolationSeverityName = (typeof VIOLATION_SEVERITIES)[number];

export const VIOLATION_TYPES = [
  "AUTHORITY_LEAKAGE",
  "STATE_DEPENDENCY",
  "SEMANTIC_NORMALIZATION",
  "RCL",
  "TRANSFORM_INVALID",
] as const;
export type ViolationTypeName = (typeof VIOLATION_TYPES)[number];

export const VIOLATION_RESOLUTIONS = ["REJECTED", "ROUTED", "CLARIFIED"] as const;
export type ViolationResolutionName = (typeof VIOLATION_RESOLUTIONS)[number];

export class MalformedAdmissionRequest extends Error {
  constructor(message: string) {
    super(message);
    this.name = "MalformedAdmissionRequest";
  }
}

export class ContractRefusalError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ContractRefusalError";
  }
}

export function violationSeverityFromMcp(raw: string | null | undefined): ViolationSeverityName {
  if (raw === null || raw === undefined || !raw.trim()) {
    throw new MalformedAdmissionRequest("severity is required and cannot be blank");
  }
  const normalized = raw.trim().toUpperCase();
  if (!(VIOLATION_SEVERITIES as readonly string[]).includes(normalized)) {
    throw new MalformedAdmissionRequest(`severity is not a known ViolationSeverity: ${raw}`);
  }
  return normalized as ViolationSeverityName;
}

export function violationTypeFromMcp(raw: string | null | undefined): ViolationTypeName {
  if (raw === null || raw === undefined || !raw.trim()) {
    throw new MalformedAdmissionRequest("violation_type is required and cannot be blank");
  }
  let normalized = raw.trim().toUpperCase();
  if (normalized.endsWith("_VIOLATION")) {
    normalized = normalized.slice(0, -"_VIOLATION".length);
  }
  if (!(VIOLATION_TYPES as readonly string[]).includes(normalized)) {
    throw new MalformedAdmissionRequest(`violation_type is not a known ViolationType: ${raw}`);
  }
  return normalized as ViolationTypeName;
}

/** Python's str() of an error, used in error envelopes. */
export function pyError(exc: unknown): string {
  if (exc instanceof Error) return exc.message || exc.name;
  return String(exc);
}

export function utcNow(): Date {
  return new Date();
}

/** Python datetime.now(timezone.utc).isoformat() — six-digit microseconds. */
export function pythonIsoFromDate(date: Date): string {
  const iso = date.toISOString(); // YYYY-MM-DDTHH:MM:SS.mmmZ
  const base = iso.slice(0, 19);
  const millis = iso.slice(20, 23);
  return `${base}.${millis}000+00:00`;
}

/**
 * Convert a PostgreSQL timestamptz text value (e.g. "2026-08-23 13:11:53.089205+00")
 * to Python datetime.isoformat() output ("2026-08-23T13:11:53.089205+00:00").
 */
export function pythonIsoFromPg(raw: string | Date | null | undefined): string | null {
  if (raw === null || raw === undefined) return null;
  if (raw instanceof Date) return pythonIsoFromDate(raw);
  const text = String(raw).trim();
  if (!text) return null;
  const m = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$/.exec(text);
  if (!m) return text;
  const [, date, time, fracRaw, tzRaw] = m;
  let frac = "";
  if (fracRaw) {
    const padded = (fracRaw + "000000").slice(0, 6);
    if (padded !== "000000") frac = "." + padded;
  }
  let offset = "+00:00";
  if (tzRaw) {
    if (tzRaw === "Z") offset = "+00:00";
    else {
      const sign = tzRaw[0];
      const digits = tzRaw.slice(1).replace(":", "");
      offset = `${sign}${digits.slice(0, 2)}:${(digits.slice(2, 4) || "00").padEnd(2, "0")}`;
    }
  }
  return `${date}T${time}${frac}${offset}`;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function parseUuid(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "object" && value !== null && "value" in (value as any)) {
    // tolerate UUID-like objects
    return parseUuid((value as any).value);
  }
  let text = String(value).trim();
  if (text.startsWith("urn:uuid:")) text = text.slice("urn:uuid:".length);
  if (text.startsWith("{") && text.endsWith("}")) text = text.slice(1, -1);
  if (!UUID_RE.test(text)) {
    throw new Error("badly formed hexadecimal UUID string");
  }
  return text.toLowerCase();
}

export function newUuid(): string {
  return randomUUID();
}

/** Stable JSON (sort_keys, compact) — Python canonical_json. */
export function canonicalJson(value: unknown): string {
  return JSON.stringify(sortValue(value));
}

function sortValue(value: unknown): unknown {
  if (value === null || value === undefined) return null;
  if (Array.isArray(value)) return value.map(sortValue);
  if (typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(value as Record<string, unknown>).sort()) {
      out[key] = sortValue((value as Record<string, unknown>)[key]);
    }
    return out;
  }
  return value;
}

export function deepEqual(a: unknown, b: unknown): boolean {
  return canonicalJson(a) === canonicalJson(b);
}

export function sha256Hex(content: string): string {
  return createHash("sha256").update(content, "utf8").digest("hex");
}

export class PebStateHash {
  readonly value: string;

  constructor(value: string) {
    if (!/^[a-f0-9]{64}$/.test(value)) {
      throw new Error(`Hash must be 64-char lowercase hex string: ${value}`);
    }
    this.value = value;
  }

  static compute(content: string): PebStateHash {
    return new PebStateHash(sha256Hex(content));
  }

  static computeJson(content: unknown): PebStateHash {
    return PebStateHash.compute(canonicalJson(content));
  }

  prefixed(): string {
    return `sha256:${this.value}`;
  }
}

export interface PebTransaction {
  id: string | null;
  idempotencyKey: string;
  entityId: string;
  toolName: string;
  input: any;
  admissionResult: AdmissionResultName | null;
  output: any;
  beforeHash: string | null;
  afterHash: string | null;
  stateDelta: any;
  createdAt: string | null;
  committedAt: string | null;
  kernelEventId: string | null;
  kernelEventType: string | null;
  envelopeId: string | null;
  evaluationFingerprint: string | null;
  contractDigest: string | null;
}

export function newTransaction(fields: Partial<PebTransaction> & {
  idempotencyKey: string;
  entityId: string;
  toolName: string;
  input: any;
}): PebTransaction {
  return {
    id: fields.id ?? null,
    idempotencyKey: fields.idempotencyKey,
    entityId: fields.entityId,
    toolName: fields.toolName,
    input: fields.input,
    admissionResult: fields.admissionResult ?? null,
    output: fields.output ?? null,
    beforeHash: fields.beforeHash ?? null,
    afterHash: fields.afterHash ?? null,
    stateDelta: fields.stateDelta ?? null,
    createdAt: fields.createdAt ?? null,
    committedAt: fields.committedAt ?? null,
    kernelEventId: fields.kernelEventId ?? null,
    kernelEventType: fields.kernelEventType ?? null,
    envelopeId: fields.envelopeId ?? null,
    evaluationFingerprint: fields.evaluationFingerprint ?? null,
    contractDigest: fields.contractDigest ?? null,
  };
}

export function transactionOnCreate(tx: PebTransaction): void {
  if (tx.id === null || tx.id === undefined) tx.id = newUuid();
  if (tx.createdAt === null || tx.createdAt === undefined) tx.createdAt = pythonIsoFromDate(utcNow());
}

export function transactionFromPayload(payload: Record<string, any>): PebTransaction {
  const get = (name: string, alternate?: string): any => {
    if (Object.prototype.hasOwnProperty.call(payload, name)) return payload[name];
    if (alternate) return payload[alternate];
    return null;
  };
  return newTransaction({
    idempotencyKey: get("idempotencyKey", "idempotency_key"),
    entityId: get("entityId", "entity_id"),
    toolName: get("toolName", "tool_name"),
    input: payload.input === undefined ? null : payload.input,
    id: parseUuid(payload.id),
    envelopeId: parseUuid(payload.envelope_id),
    evaluationFingerprint: payload.evaluation_fingerprint ?? null,
    contractDigest: payload.contract_digest ?? null,
  });
}

export function transactionToDict(tx: PebTransaction): Record<string, any> {
  return {
    id: tx.id ? String(tx.id) : null,
    envelope_id: tx.envelopeId ? String(tx.envelopeId) : null,
    evaluation_fingerprint: tx.evaluationFingerprint,
    contract_digest: tx.contractDigest,
    idempotencyKey: tx.idempotencyKey,
    entityId: tx.entityId,
    toolName: tx.toolName,
    input: tx.input,
    admissionResult: tx.admissionResult,
    output: tx.output,
    beforeHash: tx.beforeHash,
    afterHash: tx.afterHash,
    stateDelta: tx.stateDelta,
    createdAt: tx.createdAt,
    committedAt: tx.committedAt,
    kernelEventId: tx.kernelEventId ? String(tx.kernelEventId) : null,
    kernelEventType: tx.kernelEventType,
  };
}

export interface PebState {
  id: string | null;
  key: string;
  content: any;
  checksum: string;
  metadata: any;
  version: number;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface PebDecision {
  id: string | null;
  transactionId: string;
  adrNumber: string | null;
  title: string;
  status: DecisionStatusName | null;
  summary: any;
  affectedKeys: string[];
  entropyClass: EntropyClassName | null;
  beforeHash: string | null;
  afterHash: string | null;
  authorId: string;
  parentDecisionId: string | null;
  rollbackOf: string | null;
  createdAt: string | null;
}

export interface PebViolation {
  id: string | null;
  transactionId: string | null;
  violationType: ViolationTypeName;
  severity: ViolationSeverityName;
  entityId: string | null;
  capabilityAttempted: string | null;
  context: any;
  resolution: ViolationResolutionName | null;
  createdAt: string | null;
}

export interface PebCapability {
  id: string | null;
  entityId: string;
  capability: string;
  grantedBy: string | null;
  expiresAt: string | null;
  createdAt: string | null;
  active: boolean;
}

export interface AdmissionResponse {
  message: string;
  admitted: boolean;
}

export function acceptedResponse(message: string): AdmissionResponse {
  return { message, admitted: true };
}

export function deniedResponse(message: string): AdmissionResponse {
  return { message, admitted: false };
}

export interface PebAdmissionResult {
  transaction_id: string;
  envelope_id: string | null;
  evaluation_fingerprint: string | null;
  admission_result: AdmissionResultName;
  message: string;
  admitted: boolean;
}

export function admissionResultFromTransaction(
  tx: PebTransaction,
  message: string,
  admitted: boolean,
): PebAdmissionResult {
  return {
    transaction_id: String(tx.id),
    envelope_id: tx.envelopeId ? String(tx.envelopeId) : null,
    evaluation_fingerprint: tx.evaluationFingerprint,
    admission_result: tx.admissionResult ?? "ROUTED",
    message,
    admitted,
  };
}

export interface ExecutionClaimAdmission {
  admitted: boolean;
  reason: string | null;
  resolutionReceiptId: string | null;
}

export function claimAdmitted(reason: string, receiptId: string | null = null): ExecutionClaimAdmission {
  return { admitted: true, reason, resolutionReceiptId: receiptId };
}

export function claimRejected(reason: string): ExecutionClaimAdmission {
  return { admitted: false, reason, resolutionReceiptId: null };
}
