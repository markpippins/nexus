/**
 * Framework-free HTTP controller — port of AdmissionController in
 * python/peb-kernel/src/peb_kernel/api.py.
 */
import {
  AdmissionPath,
  MalformedAdmissionRequest,
  PebAdmissionResult,
  PebCapability,
  PebStateHash,
  PebTransaction,
  admissionResultFromTransaction,
  deepEqual,
  pyError,
  pythonIsoFromDate,
  transactionFromPayload,
} from "./domain.js";
import { PebGovernanceEngine } from "./engine.js";
import type { PebStore } from "./store.js";

export interface ApiResult {
  statusCode: number;
  body: Record<string, any>;
}

function isMapping(value: unknown): value is Record<string, any> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function pyTruthy(value: unknown): boolean {
  if (value === null || value === undefined || value === false) return false;
  if (typeof value === "number") return value !== 0;
  if (typeof value === "string") return value.length > 0;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === "object") return Object.keys(value as object).length > 0;
  return Boolean(value);
}

function firstPresent(payload: Record<string, any>, names: string[]): any {
  for (const name of names) {
    if (Object.prototype.hasOwnProperty.call(payload, name)) return payload[name];
  }
  return null;
}

function parseExpiresAt(raw: unknown): { ok: true; value: string | null } | { ok: false } {
  if (typeof raw !== "string" || !raw) return { ok: true, value: null };
  const normalized = raw.replace(/Z/g, "+00:00");
  const isoRe = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:[+-]\d{2}:?\d{2})?$/;
  if (!isoRe.test(normalized)) return { ok: false };
  const hasOffset = /[+-]\d{2}:?\d{2}$/.test(normalized);
  const date = new Date(hasOffset ? normalized : normalized + "Z");
  if (Number.isNaN(date.getTime())) return { ok: false };
  return { ok: true, value: pythonIsoFromDate(date) };
}

export class AdmissionController {
  static readonly REQUIRED_FIELDS = ["idempotencyKey", "entityId", "toolName", "input"];

  constructor(readonly governanceEngine: PebGovernanceEngine) {}

  private get store(): PebStore {
    return this.governanceEngine.store;
  }

  static missingFields(payload: Record<string, any>): string[] {
    const missing: string[] = [];
    const aliases: Record<string, string[]> = {
      idempotencyKey: ["idempotencyKey", "idempotency_key"],
      entityId: ["entityId", "entity_id"],
      toolName: ["toolName", "tool_name"],
      input: ["input"],
    };
    for (const canonical of AdmissionController.REQUIRED_FIELDS) {
      const value = firstPresent(payload, aliases[canonical]);
      if (canonical === "input") {
        if (value === null || value === undefined) missing.push(canonical);
      } else if (typeof value !== "string" || !value.trim()) {
        missing.push(canonical);
      }
    }
    return missing;
  }

  async submitTransaction(payload: Record<string, any> | null | undefined): Promise<ApiResult> {
    if (payload === null || payload === undefined) {
      return {
        statusCode: 400,
        body: {
          message: "Malformed admission request: missing required field(s): transaction body",
        },
      };
    }

    const missing = AdmissionController.missingFields(payload);
    if (missing.length > 0) {
      return {
        statusCode: 400,
        body: {
          message:
            "Malformed admission request: missing required field(s): " + missing.join(", "),
        },
      };
    }

    const transaction: PebTransaction = transactionFromPayload(payload);
    const path = AdmissionPath.fromToolName(transaction.toolName);

    // Idempotent replay (JVM kernel parity; ruling 6677c394)
    const existing = await this.store.findByIdempotencyKey(transaction.idempotencyKey);
    if (existing !== null) {
      const samePayload = deepEqual(existing.input, transaction.input);
      if (samePayload) {
        let replayAdmitted: boolean;
        let message: string;
        if (existing.toolName === "peb_report_violation") {
          replayAdmitted = true;
          message = "Idempotent replay: violation already recorded";
        } else {
          const recorded = existing.admissionResult;
          replayAdmitted = recorded !== null && recorded === "ALLOWED";
          message = `Idempotent replay: recorded admission result ${recorded ?? "UNKNOWN"}`;
        }
        const result: PebAdmissionResult = admissionResultFromTransaction(
          existing,
          message,
          replayAdmitted,
        );
        return { statusCode: replayAdmitted ? 200 : 422, body: result as any };
      }
      return {
        statusCode: 409,
        body: {
          message:
            "Conflicting replay: idempotency key already used with a different payload",
          transaction_id: String(existing.id),
        },
      };
    }

    let response;
    try {
      response = await this.governanceEngine.processForPath(transaction, path);
    } catch (exc) {
      if (exc instanceof MalformedAdmissionRequest) {
        const result = admissionResultFromTransaction(
          transaction,
          `Malformed admission request: ${exc.message}`,
          false,
        );
        return { statusCode: 422, body: result as any };
      }
      throw exc;
    }

    const result = admissionResultFromTransaction(
      transaction,
      response.message,
      response.admitted,
    );
    return { statusCode: result.admitted ? 200 : 422, body: result as any };
  }

  async registerCapability(payload: Record<string, any> | null | undefined): Promise<ApiResult> {
    if (!isMapping(payload)) {
      return { statusCode: 400, body: { message: "capability body required" } };
    }
    const capability = payload.capability || payload.name;
    const entityId = payload.entityId || payload.entity_id;
    if (typeof capability !== "string" || !capability.trim()) {
      return { statusCode: 400, body: { message: "capability (string) is required" } };
    }
    if (typeof entityId !== "string" || !entityId.trim()) {
      return { statusCode: 400, body: { message: "entityId (string) is required" } };
    }
    const expiresRaw = payload.expiresAt || payload.expires_at;
    const parsed = parseExpiresAt(expiresRaw);
    if (!parsed.ok) {
      return {
        statusCode: 400,
        body: { message: `invalid expiresAt: ${expiresRaw}` },
      };
    }
    const record: PebCapability = {
      id: null,
      entityId,
      capability,
      grantedBy: typeof payload.grantedBy === "string" ? payload.grantedBy : null,
      expiresAt: parsed.value,
      createdAt: null,
      active: Object.prototype.hasOwnProperty.call(payload, "active")
        ? pyTruthy(payload.active)
        : true,
    };
    let saved: PebCapability;
    let activeCount: number;
    try {
      const out = await this.store.transaction(async () => {
        const savedCap = await this.store.saveCapability(record);
        const caps = await this.store.listCapabilities();
        return { savedCap, count: caps.filter((c) => c.active).length };
      });
      saved = out.savedCap;
      activeCount = out.count;
    } catch (exc) {
      return {
        statusCode: 503,
        body: { message: `capability registry write failed: ${pyError(exc)}` },
      };
    }
    return {
      statusCode: 201,
      body: {
        id: String(saved.id),
        entityId: saved.entityId,
        capability: saved.capability,
        active: saved.active,
        activeCapabilities: activeCount,
      },
    };
  }

  async listCapabilities(): Promise<ApiResult> {
    let caps: PebCapability[];
    try {
      caps = await this.store.transaction(() => this.store.listCapabilities());
    } catch (exc) {
      return {
        statusCode: 503,
        body: { message: `capability registry read failed: ${pyError(exc)}` },
      };
    }
    return {
      statusCode: 200,
      body: {
        items: caps.map((c) => ({
          id: String(c.id),
          entityId: c.entityId,
          capability: c.capability,
          grantedBy: c.grantedBy,
          expiresAt: c.expiresAt,
          createdAt: c.createdAt,
          active: c.active,
        })),
        total: caps.length,
      },
    };
  }

  async stateHash(): Promise<ApiResult> {
    const store = this.store;
    const hashService = this.governanceEngine.transactionEngine.hashService;
    let states: any[];
    let latestDecision: any;
    try {
      const out = await store.transaction(async () => ({
        states: await store.listStates(),
        latestDecision: await store.latestDecision(),
      }));
      states = out.states;
      latestDecision = out.latestDecision;
    } catch (exc) {
      return {
        statusCode: 503,
        body: {
          status: "DOWN",
          database: "unreachable",
          schema: "peb",
          error: pyError(exc),
        },
      };
    }
    const systemHash = hashService.computeSystemHash(states, latestDecision).value;
    const documentHashes: Record<string, string> = {};
    const sortedStates = [...states].sort((a, b) => {
      const ak = a.key || "";
      const bk = b.key || "";
      return ak < bk ? -1 : ak > bk ? 1 : 0;
    });
    for (const state of sortedStates) documentHashes[state.key] = state.checksum;
    let lastDecisionHash = "";
    if (latestDecision) {
      lastDecisionHash = latestDecision.afterHash || latestDecision.beforeHash || "";
    }
    const thoughtContextHash = PebStateHash.compute(
      `${systemHash}:${lastDecisionHash}`,
    ).value;
    return {
      statusCode: 200,
      body: {
        peb_state_hash: systemHash,
        document_hashes: documentHashes,
        last_decision_hash: lastDecisionHash,
        thought_context_hash: thoughtContextHash,
        cognitive_mode: "operational",
      },
    };
  }

  async health(): Promise<ApiResult> {
    try {
      const health = await this.store.health();
      return { statusCode: 200, body: health };
    } catch (exc) {
      return {
        statusCode: 503,
        body: {
          status: "DOWN",
          database: "unreachable",
          schema: "peb",
          error: pyError(exc),
        },
      };
    }
  }
}

