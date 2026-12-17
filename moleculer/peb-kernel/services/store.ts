/**
 * PEB persistence adapters — port of python/peb-kernel/src/peb_kernel/store.py.
 *
 * InMemoryPebStore: deterministic, thread-safe rollback semantics matching the
 * engine boundary (used by hermetic tests and PEB_STORE=memory).
 * PostgresPebStore: pg-backed adapter over the Java kernel's `peb` schema.
 *
 * Timestamps are kept in PostgreSQL text form and converted with
 * pythonIsoFromPg() so list/state envelopes match the Python kernel's
 * datetime.isoformat() output byte-for-byte.
 */
import { AsyncLocalStorage } from "node:async_hooks";
import { randomUUID } from "node:crypto";
import { Pool, types } from "pg";
import type { PoolClient } from "pg";
import {
  AdmissionResultName,
  DecisionStatusName,
  EntropyClassName,
  PebCapability,
  PebDecision,
  PebState,
  PebTransaction,
  PebViolation,
  pythonIsoFromDate,
  pythonIsoFromPg,
  transactionOnCreate,
  utcNow,
} from "./domain.js";

// Keep timestamps as raw PostgreSQL text so six-digit microsecond precision
// survives the round-trip (JS Date truncates to milliseconds).
types.setTypeParser(types.builtins.TIMESTAMPTZ, (val: string) => val);
types.setTypeParser(types.builtins.TIMESTAMP, (val: string) => val);

export interface PebStore {
  transaction<T>(fn: (conn: PoolClient | null) => Promise<T> | T): Promise<T>;
  saveTransaction(transaction: PebTransaction): Promise<PebTransaction>;
  saveViolation(violation: PebViolation): Promise<PebViolation>;
  findByIdempotencyKey(key: string): Promise<PebTransaction | null>;
  listStates(): Promise<PebState[]>;
  latestDecision(): Promise<PebDecision | null>;
  saveState(state: PebState): Promise<PebState>;
  saveDecision(decision: PebDecision): Promise<PebDecision>;
  saveCapability(capability: PebCapability): Promise<PebCapability>;
  listCapabilities(): Promise<PebCapability[]>;
  recordKernelEvent(transaction: PebTransaction): Promise<PebTransaction | null>;
  health(): Promise<Record<string, any>>;
  connection(): PoolClient | null;
  close(): Promise<void>;
  dsn?: string;
}

export class InMemoryPebStore implements PebStore {
  private transactionsMap = new Map<string, PebTransaction>();
  private violationsMap = new Map<string, PebViolation>();
  private statesMap = new Map<string, PebState>();
  private decisionsMap = new Map<string, PebDecision>();
  private capabilitiesMap = new Map<string, PebCapability>();
  private inTransaction = false;

  async transaction<T>(fn: (conn: PoolClient | null) => Promise<T> | T): Promise<T> {
    if (this.inTransaction) return fn(null);
    this.inTransaction = true;
    const snapshot = structuredClone({
      transactions: [...this.transactionsMap.entries()],
      violations: [...this.violationsMap.entries()],
      states: [...this.statesMap.entries()],
      decisions: [...this.decisionsMap.entries()],
      capabilities: [...this.capabilitiesMap.entries()],
    });
    try {
      return await fn(null);
    } catch (err) {
      this.transactionsMap = new Map(snapshot.transactions);
      this.violationsMap = new Map(snapshot.violations);
      this.statesMap = new Map(snapshot.states);
      this.decisionsMap = new Map(snapshot.decisions);
      this.capabilitiesMap = new Map(snapshot.capabilities);
      throw err;
    } finally {
      this.inTransaction = false;
    }
  }

  async saveTransaction(transaction: PebTransaction): Promise<PebTransaction> {
    transactionOnCreate(transaction);
    const existing = [...this.transactionsMap.values()].find(
      (item) => item.idempotencyKey === transaction.idempotencyKey,
    );
    if (existing && existing.id !== transaction.id) {
      throw new Error(`duplicate idempotency key: ${transaction.idempotencyKey}`);
    }
    this.transactionsMap.set(transaction.id as string, transaction);
    return transaction;
  }

  async findByIdempotencyKey(key: string): Promise<PebTransaction | null> {
    return (
      [...this.transactionsMap.values()].find((item) => item.idempotencyKey === key) ?? null
    );
  }

  async saveViolation(violation: PebViolation): Promise<PebViolation> {
    if (!violation.id) violation.id = randomUUID();
    if (!violation.createdAt) violation.createdAt = pythonIsoFromDate(utcNow());
    if (violation.transactionId) {
      const duplicate = [...this.violationsMap.values()].find(
        (item) => item.transactionId === violation.transactionId,
      );
      if (duplicate && duplicate.id !== violation.id) {
        throw new Error(`duplicate violation for transaction: ${violation.transactionId}`);
      }
    }
    this.violationsMap.set(violation.id as string, violation);
    return violation;
  }

  async saveState(state: PebState): Promise<PebState> {
    if (!state.id) state.id = randomUUID();
    const now = pythonIsoFromDate(utcNow());
    state.createdAt = state.createdAt || now;
    state.updatedAt = now;
    this.statesMap.set(state.key, state);
    return state;
  }

  async saveDecision(decision: PebDecision): Promise<PebDecision> {
    if (!decision.id) decision.id = randomUUID();
    decision.createdAt = decision.createdAt || pythonIsoFromDate(utcNow());
    this.decisionsMap.set(decision.id, decision);
    return decision;
  }

  async saveCapability(capability: PebCapability): Promise<PebCapability> {
    if (!capability.id) capability.id = randomUUID();
    capability.createdAt = capability.createdAt || pythonIsoFromDate(utcNow());
    this.capabilitiesMap.set(capability.id, capability);
    return capability;
  }

  async listCapabilities(): Promise<PebCapability[]> {
    return [...this.capabilitiesMap.values()];
  }

  async recordKernelEvent(_transaction: PebTransaction): Promise<PebTransaction | null> {
    return null;
  }

  async listStates(): Promise<PebState[]> {
    return [...this.statesMap.values()];
  }

  async latestDecision(): Promise<PebDecision | null> {
    const all = [...this.decisionsMap.values()];
    if (all.length === 0) return null;
    return all.reduce((latest, item) => {
      const a = item.createdAt || "";
      const b = latest.createdAt || "";
      return a > b ? item : latest;
    });
  }

  async health(): Promise<Record<string, any>> {
    return { status: "UP", database: "reachable", schema: "peb" };
  }

  connection(): null {
    return null;
  }

  async close(): Promise<void> {
    /* nothing to close */
  }

  get transactions(): PebTransaction[] {
    return [...this.transactionsMap.values()];
  }

  get violations(): PebViolation[] {
    return [...this.violationsMap.values()];
  }
}

export class PostgresPebStore implements PebStore {
  readonly dsn: string;
  private pool: Pool;
  private als = new AsyncLocalStorage<{ client: PoolClient }>();

  constructor(dsn?: string) {
    this.dsn =
      dsn || process.env.PEB_DATABASE_URL || "postgresql://pguser:pgpass@localhost:5432/nexus";
    this.pool = new Pool({
      connectionString: this.dsn,
      max: 10,
      idleTimeoutMillis: 30000,
    });
    this.pool.on("error", (err: Error) => {
      console.error("[peb-kernel twin] idle client error:", err.message);
    });
  }

  private client(): PoolClient {
    const store = this.als.getStore();
    if (!store) {
      throw new Error("PEB store operation must run inside store.transaction()");
    }
    return store.client;
  }

  connection(): PoolClient | null {
    const store = this.als.getStore();
    return store ? store.client : null;
  }

  async transaction<T>(fn: (conn: PoolClient | null) => Promise<T> | T): Promise<T> {
    const existing = this.als.getStore();
    if (existing) return fn(existing.client);
    const client = await this.pool.connect();
    await client.query("BEGIN");
    try {
      const result = await this.als.run({ client }, () => fn(client));
      await client.query("COMMIT");
      return result;
    } catch (err) {
      try {
        await client.query("ROLLBACK");
      } catch {
        /* connection already gone */
      }
      throw err;
    } finally {
      client.release();
    }
  }

  async saveTransaction(transaction: PebTransaction): Promise<PebTransaction> {
    transactionOnCreate(transaction);
    await this.client().query(
      `INSERT INTO peb.transactions
         (id, idempotency_key, entity_id, admission_result, tool_name, input,
          output, before_hash, after_hash, state_delta, created_at, committed_at,
          kernel_event_id, kernel_event_type)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
       ON CONFLICT (id) DO UPDATE SET
         admission_result = EXCLUDED.admission_result,
         output = EXCLUDED.output,
         after_hash = EXCLUDED.after_hash,
         state_delta = EXCLUDED.state_delta,
         committed_at = EXCLUDED.committed_at,
         kernel_event_id = EXCLUDED.kernel_event_id,
         kernel_event_type = EXCLUDED.kernel_event_type`,
      [
        transaction.id,
        transaction.idempotencyKey,
        transaction.entityId,
        transaction.admissionResult,
        transaction.toolName,
        transaction.input === undefined ? null : transaction.input,
        transaction.output === undefined ? null : transaction.output,
        transaction.beforeHash,
        transaction.afterHash,
        transaction.stateDelta === undefined ? null : transaction.stateDelta,
        transaction.createdAt,
        transaction.committedAt,
        transaction.kernelEventId,
        transaction.kernelEventType,
      ],
    );
    return transaction;
  }

  async saveViolation(violation: PebViolation): Promise<PebViolation> {
    if (!violation.id) violation.id = randomUUID();
    if (!violation.createdAt) violation.createdAt = pythonIsoFromDate(utcNow());
    await this.client().query(
      `INSERT INTO peb.violations
         (id, transaction_id, violation_type, severity, entity_id,
          capability_attempted, context, resolution, created_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)`,
      [
        violation.id,
        violation.transactionId,
        violation.violationType,
        violation.severity,
        violation.entityId,
        violation.capabilityAttempted,
        violation.context === undefined ? null : violation.context,
        violation.resolution,
        violation.createdAt,
      ],
    );
    return violation;
  }

  async findByIdempotencyKey(key: string): Promise<PebTransaction | null> {
    return this.transaction(async () => {
      const res = await this.client().query(
        `SELECT id, idempotency_key, entity_id, admission_result, tool_name,
                input, output, before_hash, after_hash, state_delta,
                created_at, committed_at, kernel_event_id, kernel_event_type
         FROM peb.transactions WHERE idempotency_key = $1 LIMIT 1`,
        [key],
      );
      const row = res.rows[0];
      if (!row) return null;
      const r = (row as any);
      return {
        id: String(r.id),
        idempotencyKey: r.idempotency_key,
        entityId: r.entity_id,
        admissionResult: (r.admission_result || null) as AdmissionResultName | null,
        toolName: r.tool_name,
        input: r.input,
        output: r.output,
        beforeHash: r.before_hash,
        afterHash: r.after_hash,
        stateDelta: r.state_delta,
        createdAt: r.created_at,
        committedAt: r.committed_at,
        kernelEventId: r.kernel_event_id ? String(r.kernel_event_id) : null,
        kernelEventType: r.kernel_event_type,
        envelopeId: null,
        evaluationFingerprint: null,
        contractDigest: null,
      };
    });
  }

  async saveState(state: PebState): Promise<PebState> {
    if (!state.id) state.id = randomUUID();
    const now = pythonIsoFromDate(utcNow());
    state.createdAt = state.createdAt || now;
    state.updatedAt = now;
    await this.client().query(
      `INSERT INTO peb.state
         (id, key, content, metadata, checksum, version, created_at, updated_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
       ON CONFLICT (key) DO UPDATE SET content = EXCLUDED.content,
         metadata = EXCLUDED.metadata, checksum = EXCLUDED.checksum,
         version = peb.state.version + 1, updated_at = EXCLUDED.updated_at`,
      [
        state.id,
        state.key,
        state.content === undefined ? null : state.content,
        state.metadata === undefined ? null : state.metadata,
        state.checksum,
        state.version,
        state.createdAt,
        state.updatedAt,
      ],
    );
    return state;
  }

  async saveDecision(decision: PebDecision): Promise<PebDecision> {
    if (!decision.id) decision.id = randomUUID();
    decision.createdAt = decision.createdAt || pythonIsoFromDate(utcNow());
    await this.client().query(
      `INSERT INTO peb.decisions
         (id, transaction_id, adr_number, title, status, summary, affected_keys,
          entropy_class, before_hash, after_hash, author_id, parent_decision_id,
          rollback_of, created_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)`,
      [
        decision.id,
        decision.transactionId,
        decision.adrNumber,
        decision.title,
        decision.status ?? "DRAFT",
        decision.summary === undefined ? null : decision.summary,
        decision.affectedKeys ?? [],
        decision.entropyClass,
        decision.beforeHash,
        decision.afterHash,
        decision.authorId,
        decision.parentDecisionId,
        decision.rollbackOf,
        decision.createdAt,
      ],
    );
    return decision;
  }

  async saveCapability(capability: PebCapability): Promise<PebCapability> {
    if (!capability.id) capability.id = randomUUID();
    capability.createdAt = capability.createdAt || pythonIsoFromDate(utcNow());
    await this.client().query(
      `INSERT INTO peb.capabilities
         (id, entity_id, capability, granted_by, expires_at, created_at, active)
       VALUES ($1, $2, $3, $4, $5, $6, $7)`,
      [
        capability.id,
        capability.entityId,
        capability.capability,
        capability.grantedBy,
        capability.expiresAt,
        capability.createdAt,
        capability.active,
      ],
    );
    return capability;
  }

  async listCapabilities(): Promise<PebCapability[]> {
    const res = await this.client().query(
      `SELECT id, entity_id, capability, granted_by, expires_at, created_at, active
       FROM peb.capabilities ORDER BY created_at`,
    );
    return res.rows.map((row: any) => ({
      id: String(row.id),
      entityId: row.entity_id,
      capability: row.capability,
      grantedBy: row.granted_by,
      expiresAt: pythonIsoFromPg(row.expires_at),
      createdAt: pythonIsoFromPg(row.created_at),
      active: Boolean(row.active),
    }));
  }

  async recordKernelEvent(transaction: PebTransaction): Promise<PebTransaction | null> {
    if (!transaction.admissionResult) return null;
    const allowed = transaction.admissionResult === "ALLOWED";
    const eventType = allowed ? "observation.captured" : "policy.violated";
    const payload: Record<string, any> = {
      toolName: transaction.toolName,
      entityId: transaction.entityId,
      admissionResult: transaction.admissionResult,
      idempotencyKey: transaction.idempotencyKey,
    };
    if (!allowed) {
      payload.violation_type = "ADMISSION_REJECTED";
      payload.severity = "HIGH";
    }
    await this.client().query("SAVEPOINT peb_kernel_event");
    try {
      const res = await this.client().query(
        `SELECT event_id, event_type
         FROM kernel.sys_transition(
           $1::kernel.event_type,
           $2, $3, $4, $5::jsonb, $6)`,
        [
          eventType,
          "peb_transaction",
          String(transaction.id),
          "peb-kernel",
          payload,
          transaction.toolName,
        ],
      );
      await this.client().query("RELEASE SAVEPOINT peb_kernel_event");
      const row = res.rows[0] as any;
      if (!row) return null;
      transaction.kernelEventId = String(row.event_id);
      transaction.kernelEventType = String(row.event_type);
      return transaction;
    } catch (err) {
      try {
        await this.client().query("ROLLBACK TO SAVEPOINT peb_kernel_event");
        await this.client().query("RELEASE SAVEPOINT peb_kernel_event");
      } catch {
        /* ignore savepoint cleanup failure */
      }
      throw err;
    }
  }

  async listStates(): Promise<PebState[]> {
    const res = await this.client().query(
      "SELECT id, key, content, metadata, checksum, version, created_at, updated_at FROM peb.state",
    );
    return res.rows.map((row: any) => ({
      id: String(row.id),
      key: row.key,
      content: row.content,
      metadata: row.metadata,
      checksum: row.checksum,
      version: Number(row.version),
      createdAt: pythonIsoFromPg(row.created_at),
      updatedAt: pythonIsoFromPg(row.updated_at),
    }));
  }

  async latestDecision(): Promise<PebDecision | null> {
    const res = await this.client().query(
      `SELECT id, transaction_id, adr_number, title, status, summary,
              affected_keys, entropy_class, before_hash, after_hash, author_id,
              parent_decision_id, rollback_of, created_at
       FROM peb.decisions ORDER BY created_at DESC LIMIT 1`,
    );
    const r = res.rows[0] as any;
    if (!r) return null;
    const status = (r.status && ["DRAFT", "ACCEPTED", "SUPERSEDED", "REJECTED"].includes(r.status))
      ? (r.status as DecisionStatusName)
      : null;
    const entropyClass = (r.entropy_class && ["COLLAPSER", "SHAPER", "NEUTRAL"].includes(r.entropy_class))
      ? (r.entropy_class as EntropyClassName)
      : null;
    return {
      id: String(r.id),
      transactionId: String(r.transaction_id),
      adrNumber: r.adr_number,
      title: r.title,
      status,
      summary: r.summary,
      affectedKeys: r.affected_keys || [],
      entropyClass,
      beforeHash: r.before_hash,
      afterHash: r.after_hash,
      authorId: r.author_id,
      parentDecisionId: r.parent_decision_id ? String(r.parent_decision_id) : null,
      rollbackOf: r.rollback_of ? String(r.rollback_of) : null,
      createdAt: pythonIsoFromPg(r.created_at),
    };
  }

  async health(): Promise<Record<string, any>> {
    const client = await this.pool.connect();
    try {
      const res = await client.query("SELECT current_database()");
      const catalog = res.rows[0]?.current_database;
      return { status: "UP", database: "reachable", schema: "peb", catalog };
    } finally {
      client.release();
    }
  }

  async close(): Promise<void> {
    await this.pool.end();
  }
}

export function storeFromEnvironment(): InMemoryPebStore | PostgresPebStore {
  if ((process.env.PEB_STORE || "postgres").toLowerCase() === "memory") {
    return new InMemoryPebStore();
  }
  return new PostgresPebStore();
}
