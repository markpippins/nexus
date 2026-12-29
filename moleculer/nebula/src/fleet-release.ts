/**
 * fleet-release.ts — Fleet Release & Reconciliation Control Plane API
 * (Plan #8261681 Slice 1, V246 `deploy` schema).
 *
 * Canonical HTTP surface mounted under `/api/fleet/*` on both
 * `typescript/nebula-srv` and its `moleculer/nebula` twin.
 *
 * Authority model:
 *   - PostgreSQL `deploy.releases`, `deploy.service_specs`, `deploy.receipts`,
 *     and `deploy.v_fleet_release_status` own release state & audit receipts.
 *   - Runtime host membership is derived dynamically from `terrain.servers`
 *     (`active_flag IS TRUE`) and `terrain.service_endpoints` — never hardcoded.
 *   - `GET /api/fleet/drain-status` performs read-only server-side checks on
 *     `nebula.harness_jobs`, `execution.attempts`, and `execution.leases` so
 *     host reconcilers stay DB-credential-free.
 */

import type { Request, Response } from 'express';
import type { Pool, PoolClient } from 'pg';

export const RELEASE_STATES = [
  'draft',
  'approved',
  'running',
  'halted',
  'succeeded',
  'failed',
  'cancelled',
] as const;
export type ReleaseState = (typeof RELEASE_STATES)[number];

export const RESTART_POLICIES = [
  'halt_on_failure',
  'retry_once',
  'manual',
] as const;
export type RestartPolicy = (typeof RESTART_POLICIES)[number];

export const RECEIPT_OUTCOMES = [
  'pass',
  'skipped',
  'drain_timeout',
  'build_failed',
  'restart_failed',
  'health_failed',
  'contract_failed',
  'self_update_failed',
  'halted',
  'rolled_back',
] as const;
export type ReceiptOutcome = (typeof RECEIPT_OUTCOMES)[number];

const FAILURE_OUTCOMES = new Set<string>([
  'drain_timeout',
  'build_failed',
  'restart_failed',
  'health_failed',
  'contract_failed',
  'self_update_failed',
  'halted',
]);

const TERMINAL_RELEASE_STATES = new Set<string>(['succeeded', 'failed', 'cancelled']);
const RELEASE_STATE_SET = new Set<string>(RELEASE_STATES);
const RESTART_POLICY_SET = new Set<string>(RESTART_POLICIES);
const RECEIPT_OUTCOME_SET = new Set<string>(RECEIPT_OUTCOMES);

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SHA_RE = /^[0-9a-f]{7,64}$/;
const MIGRATION_LABEL_RE = /^V[0-9]+__[A-Za-z0-9_.-]+$/;

type ErrorCode =
  | 'validation_failed'
  | 'not_found'
  | 'conflict'
  | 'gate_failed'
  | 'halted'
  | 'drain_timeout'
  | 'service_unavailable'
  | 'internal_error';

function sendError(
  res: Response,
  status: number,
  error: ErrorCode,
  message: string,
  extra?: Record<string, unknown>,
) {
  return res.status(status).json({ error, message, ...(extra ?? {}) });
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID_RE.test(value.trim());
}

function trimString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function normalizeSha(value: unknown): string | null {
  const s = trimString(value).toLowerCase();
  return SHA_RE.test(s) ? s : null;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function parseIso(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value.toISOString();
  if (typeof value === 'string' && value.trim()) {
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? null : d.toISOString();
  }
  return null;
}

function parseIntParam(
  value: unknown,
  fallback: number,
  min: number,
  max: number,
): number | null {
  if (value === undefined || value === null || value === '') return fallback;
  if (typeof value !== 'string' && typeof value !== 'number') return null;
  const raw = String(value).trim();
  if (!/^-?\d+$/.test(raw)) return null;
  const n = Number.parseInt(raw, 10);
  if (n < min || n > max) return null;
  return n;
}

function parseOptionalBoolean(value: unknown): boolean | null | 'invalid' {
  if (value === undefined || value === null || value === '') return null;
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string') {
    const low = value.trim().toLowerCase();
    if (low === 'true' || low === '1') return true;
    if (low === 'false' || low === '0') return false;
  }
  return 'invalid';
}

function readIdempotencyKey(req: Request): string | null {
  const headerVal = trimString(req.header('idempotency-key'));
  if (headerVal) return headerVal;
  const body = isPlainObject(req.body) ? req.body : {};
  const bodyVal = trimString(body.idempotencyKey ?? body.idempotency_key);
  return bodyVal || null;
}

function formatRelease(row: any) {
  const state = String(row.state);
  const approvedAt = parseIso(row.approved_at);
  const createdAt = parseIso(row.created_at);
  const updatedAt = parseIso(row.updated_at);
  return {
    id: row.release_id,
    releaseId: row.release_id,
    releaseKey: row.release_key,
    repository: row.repository,
    branch: row.branch,
    mergedSha: row.merged_sha,
    desiredSha: row.desired_sha,
    sourceSha: row.desired_sha,
    minMigrationLabel: row.min_migration_label ?? null,
    ciRunId: row.ci_run_id ?? null,
    state,
    status: state.toUpperCase(),
    requestedBy: row.requested_by ?? null,
    approvedBy: row.approved_by ?? null,
    approvedAt,
    reason: row.reason ?? null,
    idempotencyKey: row.idempotency_key ?? null,
    rollbackOfReleaseId: row.rollback_of_release_id ?? null,
    wavePolicy: isPlainObject(row.wave_policy) ? row.wave_policy : {},
    haltedReason: row.halted_reason ?? null,
    merged: {
      state: row.ci_run_id ? 'VERIFIED' : 'PENDING',
      sha: row.merged_sha,
      ciRunId: row.ci_run_id ?? null,
    },
    approved: {
      state:
        state === 'cancelled'
          ? 'REJECTED'
          : row.approved_by && approvedAt
            ? 'APPROVED'
            : 'PENDING',
      by: row.approved_by ?? null,
      at: approvedAt,
    },
    halt: {
      active: state === 'halted',
      reason: row.halted_reason ?? null,
      at: state === 'halted' ? updatedAt : null,
    },
    createdAt,
    updatedAt,
  };
}

function formatServiceSpec(row: any) {
  return {
    serviceName: row.service_name,
    service: row.service_name,
    enabled: Boolean(row.enabled),
    buildCommand: row.build_command ?? null,
    unitName: row.unit_name ?? null,
    wave: Number(row.wave),
    dependencies: Array.isArray(row.dependencies) ? row.dependencies : [],
    restartPolicy: row.restart_policy,
    healthUrl: row.health_url ?? null,
    healthTimeoutMs: Number(row.health_timeout_ms),
    healthRetries: Number(row.health_retries),
    contractProbe: isPlainObject(row.contract_probe) ? row.contract_probe : {},
    drainMetadata: isPlainObject(row.drain_metadata) ? row.drain_metadata : {},
    metadataJson: isPlainObject(row.metadata_json) ? row.metadata_json : {},
    createdAt: parseIso(row.created_at),
    updatedAt: parseIso(row.updated_at),
  };
}

function formatReceipt(row: any) {
  return {
    receiptId: row.receipt_id,
    id: row.receipt_id,
    releaseId: row.release_id,
    host: row.host,
    hostId: row.host,
    service: row.service,
    attempt: Number(row.attempt),
    fromSha: row.from_sha ?? null,
    toSha: row.to_sha,
    buildMs: row.build_ms === null || row.build_ms === undefined ? null : Number(row.build_ms),
    drainedOk: row.drained_ok === null || row.drained_ok === undefined ? null : Boolean(row.drained_ok),
    healthOk: row.health_ok === null || row.health_ok === undefined ? null : Boolean(row.health_ok),
    probeOk: row.probe_ok === null || row.probe_ok === undefined ? null : Boolean(row.probe_ok),
    outcome: row.outcome,
    verifiedAt: parseIso(row.verified_at),
    detailJson: isPlainObject(row.detail_json) ? row.detail_json : {},
    recordedAt: parseIso(row.recorded_at),
  };
}

interface ParsedReceiptItem {
  service: string;
  fromSha: string | null;
  toSha: string;
  buildMs: number | null;
  drainedOk: boolean | null;
  healthOk: boolean | null;
  probeOk: boolean | null;
  outcome: ReceiptOutcome;
  verifiedAt: string | null;
  detailJson: Record<string, unknown>;
}

function normalizeOutcome(raw: unknown): ReceiptOutcome | null {
  const s = trimString(raw).toLowerCase();
  return RECEIPT_OUTCOME_SET.has(s) ? (s as ReceiptOutcome) : null;
}

function parseBoolOrNull(value: unknown, fallback: boolean | null = null): boolean | null | 'invalid' {
  if (value === undefined || value === null) return fallback;
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string') {
    const low = value.trim().toLowerCase();
    if (low === 'pass' || low === 'true') return true;
    if (low === 'fail' || low === 'failed' || low === 'false') return false;
  }
  return 'invalid';
}

function parseReceiptServiceItem(
  item: Record<string, unknown>,
  defaults: {
    outcome?: unknown;
    observedAt?: unknown;
    drainedOk?: boolean | null;
    extraDetail?: Record<string, unknown>;
  },
): { ok: true; value: ParsedReceiptItem } | { ok: false; message: string } {
  const service = trimString(item.service ?? item.serviceName ?? item.service_name);
  if (!service) return { ok: false, message: 'service is required on each receipt item' };

  const toSha = normalizeSha(
    item.toSha ?? item.to_sha ?? item.afterSha ?? item.after_sha ?? item.desiredSha ?? item.desired_sha,
  );
  if (!toSha) {
    return { ok: false, message: `to_sha must be a 7-64 character lowercase hex SHA for service '${service}'` };
  }

  const rawFrom = item.fromSha ?? item.from_sha ?? item.beforeSha ?? item.before_sha;
  let fromSha: string | null = null;
  if (rawFrom !== undefined && rawFrom !== null && String(rawFrom).trim() !== '') {
    fromSha = normalizeSha(rawFrom);
    if (!fromSha) {
      return { ok: false, message: `from_sha must be a 7-64 character lowercase hex SHA for service '${service}'` };
    }
  }

  const rawOutcome = item.outcome ?? defaults.outcome;
  const outcome = normalizeOutcome(rawOutcome);
  if (!outcome) {
    return {
      ok: false,
      message: `outcome must be one of: ${RECEIPT_OUTCOMES.join(', ')}`,
    };
  }

  const rawBuildMs = item.buildMs ?? item.build_ms;
  let buildMs: number | null = null;
  if (rawBuildMs !== undefined && rawBuildMs !== null && rawBuildMs !== '') {
    const parsed = parseIntParam(rawBuildMs, 0, 0, 86_400_000);
    if (parsed === null) {
      return { ok: false, message: `build_ms must be a non-negative integer for service '${service}'` };
    }
    buildMs = parsed;
  }

  const drainedOk = parseBoolOrNull(item.drainedOk ?? item.drained_ok, defaults.drainedOk ?? null);
  if (drainedOk === 'invalid') {
    return { ok: false, message: `drained_ok must be boolean for service '${service}'` };
  }
  const healthOk = parseBoolOrNull(item.healthOk ?? item.health_ok ?? item.health, null);
  if (healthOk === 'invalid') {
    return { ok: false, message: `health_ok must be boolean for service '${service}'` };
  }
  const probeOk = parseBoolOrNull(item.probeOk ?? item.probe_ok ?? item.contract, null);
  if (probeOk === 'invalid') {
    return { ok: false, message: `probe_ok must be boolean for service '${service}'` };
  }

  const rawVerifiedAt = item.verifiedAt ?? item.verified_at ?? (outcome === 'pass' ? defaults.observedAt : null);
  let verifiedAt: string | null = null;
  if (rawVerifiedAt !== undefined && rawVerifiedAt !== null && String(rawVerifiedAt).trim() !== '') {
    verifiedAt = parseIso(rawVerifiedAt);
    if (!verifiedAt) {
      return { ok: false, message: `verified_at must be a valid ISO timestamp for service '${service}'` };
    }
  } else if (outcome === 'pass') {
    verifiedAt = new Date().toISOString();
  }

  const rawDetail = item.detailJson ?? item.detail_json;
  if (rawDetail !== undefined && rawDetail !== null && !isPlainObject(rawDetail)) {
    return { ok: false, message: `detail_json must be a JSON object for service '${service}'` };
  }
  const detailJson: Record<string, unknown> = {
    ...(defaults.extraDetail ?? {}),
    ...(isPlainObject(rawDetail) ? rawDetail : {}),
  };
  if (item.build !== undefined) detailJson.build = item.build;
  if (item.restart !== undefined) detailJson.restart = item.restart;
  if (item.error !== undefined && item.error !== null) detailJson.error = item.error;

  return {
    ok: true,
    value: {
      service,
      fromSha,
      toSha,
      buildMs,
      drainedOk,
      healthOk,
      probeOk,
      outcome,
      verifiedAt,
      detailJson,
    },
  };
}

function buildWavesFromSpecs(specs: any[]) {
  const byWave = new Map<number, string[]>();
  for (const s of specs) {
    const w = Number(s.wave);
    const arr = byWave.get(w) ?? [];
    arr.push(String(s.service_name));
    byWave.set(w, arr);
  }
  return Array.from(byWave.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([number, services]) => ({
      number,
      purpose: number === 0 ? 'migration' : number === 1 ? 'apis' : number === 2 ? 'uis' : 'workers',
      services,
    }));
}

async function withTransaction<T>(
  pool: Pool,
  fn: (client: PoolClient) => Promise<T>,
): Promise<T> {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    const result = await fn(client);
    await client.query('COMMIT');
    return result;
  } catch (err) {
    try {
      await client.query('ROLLBACK');
    } catch {
      // ignore rollback errors on broken connection
    }
    throw err;
  } finally {
    client.release();
  }
}

export function fleetReleaseHandlers(pool: Pool) {
  // ── GET /api/fleet/releases ─────────────────────────────────────────────
  async function listReleases(req: Request, res: Response) {
    try {
      const rawState = trimString(req.query.state ?? req.query.status).toLowerCase();
      if (rawState && !RELEASE_STATE_SET.has(rawState)) {
        return sendError(
          res,
          400,
          'validation_failed',
          `Invalid state/status '${rawState}'. Allowed: ${RELEASE_STATES.join(', ')}`,
        );
      }

      const rawSha = trimString(req.query.sourceSha ?? req.query.desiredSha ?? req.query.mergedSha);
      let shaFilter: string | null = null;
      if (rawSha) {
        shaFilter = normalizeSha(rawSha);
        if (!shaFilter) {
          return sendError(res, 400, 'validation_failed', 'sourceSha must be a 7-64 char hex SHA');
        }
      }

      const limit = parseIntParam(req.query.limit, 50, 1, 200);
      if (limit === null) {
        return sendError(res, 400, 'validation_failed', 'limit must be an integer between 1 and 200');
      }
      const offset = parseIntParam(req.query.offset ?? req.query.cursor, 0, 0, 1_000_000);
      if (offset === null) {
        return sendError(res, 400, 'validation_failed', 'offset/cursor must be a non-negative integer');
      }

      const conditions: string[] = [];
      const params: unknown[] = [];
      if (rawState) {
        params.push(rawState);
        conditions.push(`state = $${params.length}`);
      }
      if (shaFilter) {
        params.push(shaFilter);
        conditions.push(`(desired_sha = $${params.length} OR merged_sha = $${params.length})`);
      }

      const where = conditions.length ? `WHERE ${conditions.join(' AND ')}` : '';
      const listParams = [...params, limit, offset];

      const [dataRes, countRes] = await Promise.all([
        pool.query(
          `SELECT * FROM deploy.releases ${where}
            ORDER BY created_at DESC, release_id DESC
            LIMIT $${params.length + 1} OFFSET $${params.length + 2}`,
          listParams,
        ),
        pool.query(
          `SELECT COUNT(*)::int AS total FROM deploy.releases ${where}`,
          params,
        ),
      ]);

      const total = Number(countRes.rows[0]?.total ?? 0);
      const items = dataRes.rows.map(formatRelease);
      const nextCursor = offset + items.length < total ? String(offset + items.length) : null;

      return res.json({ items, total, limit, offset, nextCursor });
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── POST /api/fleet/releases ────────────────────────────────────────────
  async function createRelease(req: Request, res: Response) {
    try {
      const body = isPlainObject(req.body) ? req.body : {};
      const source = isPlainObject(body.source) ? body.source : {};

      const repository = trimString(source.repository ?? body.repository) || 'markpippins/nexus';
      const branch = trimString(source.branch ?? body.branch) || 'main';

      const mergedSha = normalizeSha(
        body.mergedSha ?? body.merged_sha ?? source.sha ?? body.sourceSha ?? body.source_sha ?? body.desiredSha ?? body.desired_sha,
      );
      const desiredSha = normalizeSha(
        body.desiredSha ?? body.desired_sha ?? source.sha ?? body.sourceSha ?? body.source_sha ?? body.mergedSha ?? body.merged_sha,
      );

      if (!mergedSha || !desiredSha) {
        return sendError(
          res,
          400,
          'validation_failed',
          'mergedSha/desiredSha (or source.sha) is required and must be a 7-64 char lowercase hex SHA',
        );
      }

      const rawKey = trimString(body.releaseKey ?? body.release_key);
      const releaseKey = rawKey || `${branch}@${desiredSha.slice(0, 12)}`;

      const rawMinMig = trimString(body.minMigrationLabel ?? body.min_migration_label);
      const minMigrationLabel = rawMinMig || null;
      if (minMigrationLabel && !MIGRATION_LABEL_RE.test(minMigrationLabel)) {
        return sendError(
          res,
          400,
          'validation_failed',
          'minMigrationLabel must match ^V[0-9]+__[A-Za-z0-9_.-]+$',
        );
      }

      const ciRunId = trimString(body.ciRunId ?? body.ci_run_id) || null;
      const requestedBy = trimString(body.requestedBy ?? body.requested_by) || null;
      const reason = trimString(body.reason) || null;
      const idempotencyKey = readIdempotencyKey(req);

      const rawWavePolicy = body.wavePolicy ?? body.wave_policy;
      if (rawWavePolicy !== undefined && rawWavePolicy !== null && !isPlainObject(rawWavePolicy)) {
        return sendError(res, 400, 'validation_failed', 'wavePolicy must be a JSON object');
      }
      const wavePolicy = isPlainObject(rawWavePolicy) ? rawWavePolicy : {};

      const rawRollbackOf = trimString(body.rollbackOfReleaseId ?? body.rollback_of_release_id);
      let rollbackOfReleaseId: string | null = null;
      if (rawRollbackOf) {
        if (!isUuid(rawRollbackOf)) {
          return sendError(res, 400, 'validation_failed', 'rollbackOfReleaseId must be a valid UUID');
        }
        rollbackOfReleaseId = rawRollbackOf;
      }

      if (idempotencyKey) {
        const existing = await pool.query(
          'SELECT * FROM deploy.releases WHERE idempotency_key = $1 LIMIT 1',
          [idempotencyKey],
        );
        if (existing.rows.length > 0) {
          const row = existing.rows[0];
          if (row.desired_sha !== desiredSha || row.merged_sha !== mergedSha) {
            return sendError(
              res,
              409,
              'conflict',
              `Idempotency-Key '${idempotencyKey}' already used for a different SHA (${row.desired_sha})`,
            );
          }
          return res.status(200).json({ ...formatRelease(row), idempotentReplay: true });
        }
      }

      const inserted = await pool.query(
        `INSERT INTO deploy.releases (
           release_key, repository, branch, merged_sha, desired_sha,
           min_migration_label, ci_run_id, state, requested_by, reason,
           idempotency_key, rollback_of_release_id, wave_policy
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, 'draft', $8, $9, $10, $11, $12::jsonb)
         RETURNING *`,
        [
          releaseKey,
          repository,
          branch,
          mergedSha,
          desiredSha,
          minMigrationLabel,
          ciRunId,
          requestedBy,
          reason,
          idempotencyKey,
          rollbackOfReleaseId,
          JSON.stringify(wavePolicy),
        ],
      );

      return res.status(201).json({ ...formatRelease(inserted.rows[0]), idempotentReplay: false });
    } catch (err: any) {
      if (err?.code === '23505') {
        const key = readIdempotencyKey(req);
        if (key) {
          const existing = await pool.query(
            'SELECT * FROM deploy.releases WHERE idempotency_key = $1 LIMIT 1',
            [key],
          );
          if (existing.rows.length > 0) {
            return res.status(200).json({ ...formatRelease(existing.rows[0]), idempotentReplay: true });
          }
        }
        return sendError(res, 409, 'conflict', `Release already exists: ${err.detail ?? err.message}`);
      }
      if (err?.code === '23503') {
        return sendError(res, 400, 'validation_failed', `Invalid reference: ${err.detail ?? err.message}`);
      }
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── GET /api/fleet/releases/:id ─────────────────────────────────────────
  async function getRelease(req: Request, res: Response) {
    try {
      const id = trimString(req.params.id);
      if (!isUuid(id)) {
        return sendError(res, 400, 'validation_failed', 'Release id must be a valid UUID');
      }

      const [relRes, specRes, receiptRes] = await Promise.all([
        pool.query('SELECT * FROM deploy.releases WHERE release_id = $1', [id]),
        pool.query('SELECT * FROM deploy.service_specs WHERE enabled IS TRUE ORDER BY wave ASC, service_name ASC'),
        pool.query(
          `SELECT * FROM deploy.receipts
            WHERE release_id = $1
            ORDER BY recorded_at DESC, attempt DESC, receipt_id DESC`,
          [id],
        ),
      ]);

      if (relRes.rows.length === 0) {
        return sendError(res, 404, 'not_found', `Release '${id}' not found`);
      }

      const receipts = receiptRes.rows.map(formatReceipt);
      const hostMap = new Map<string, { host: string; passed: number; failed: number; latestOutcome: string; lastReceiptAt: string | null }>();
      for (const r of receipts) {
        const existing = hostMap.get(r.host) ?? {
          host: r.host,
          passed: 0,
          failed: 0,
          latestOutcome: r.outcome,
          lastReceiptAt: r.recordedAt,
        };
        if (r.outcome === 'pass' || r.outcome === 'skipped') existing.passed += 1;
        else if (FAILURE_OUTCOMES.has(r.outcome)) existing.failed += 1;
        hostMap.set(r.host, existing);
      }

      const hostOutcomes = Array.from(hostMap.values()).sort((a, b) => a.host.localeCompare(b.host));
      const healthyHosts = hostOutcomes.filter((h) => h.failed === 0 && h.passed > 0).length;
      const failedHosts = hostOutcomes.filter((h) => h.failed > 0).length;

      return res.json({
        ...formatRelease(relRes.rows[0]),
        running: {
          state:
            relRes.rows[0].state === 'halted'
              ? 'HALTED'
              : relRes.rows[0].state === 'failed'
                ? 'FAILED'
                : relRes.rows[0].state === 'succeeded'
                  ? 'RUNNING'
                  : hostOutcomes.length === 0
                    ? 'NOT_STARTED'
                    : failedHosts > 0
                      ? 'FAILED'
                      : 'PARTIAL',
          hosts: hostOutcomes.length,
          healthy: healthyHosts,
          failed: failedHosts,
        },
        waves: buildWavesFromSpecs(specRes.rows),
        hostOutcomes,
        receipts,
      });
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── POST /api/fleet/releases/:id/promote ────────────────────────────────
  async function promoteRelease(req: Request, res: Response) {
    try {
      const id = trimString(req.params.id);
      if (!isUuid(id)) {
        return sendError(res, 400, 'validation_failed', 'Release id must be a valid UUID');
      }

      const body = isPlainObject(req.body) ? req.body : {};
      const approvedBy = trimString(body.approvedBy ?? body.approved_by);
      if (!approvedBy) {
        return sendError(res, 400, 'validation_failed', 'approvedBy is required to promote a release');
      }

      const rawExpectedSha = trimString(
        body.expectedSourceSha ?? body.expected_source_sha ?? body.expectedSha ?? body.expected_sha,
      );
      let expectedSha: string | null = null;
      if (rawExpectedSha) {
        expectedSha = normalizeSha(rawExpectedSha);
        if (!expectedSha) {
          return sendError(res, 400, 'validation_failed', 'expectedSourceSha must be a 7-64 char hex SHA');
        }
      }

      const rawMinMig = trimString(body.minMigrationLabel ?? body.min_migration_label);
      const minMigrationLabel = rawMinMig || null;
      if (minMigrationLabel && !MIGRATION_LABEL_RE.test(minMigrationLabel)) {
        return sendError(
          res,
          400,
          'validation_failed',
          'minMigrationLabel must match ^V[0-9]+__[A-Za-z0-9_.-]+$',
        );
      }

      const ciRunId = trimString(body.ciRunId ?? body.ci_run_id) || null;
      const dryRun = Boolean(body.dryRun ?? body.dry_run);

      const outcome = await withTransaction(pool, async (client) => {
        const relRes = await client.query(
          'SELECT * FROM deploy.releases WHERE release_id = $1 FOR UPDATE',
          [id],
        );
        if (relRes.rows.length === 0) {
          return { status: 404, error: 'not_found' as ErrorCode, message: `Release '${id}' not found` };
        }
        const rel = relRes.rows[0];

        if (rel.state === 'halted') {
          return {
            status: 409,
            error: 'halted' as ErrorCode,
            message: `Release '${id}' is halted (${rel.halted_reason ?? 'no reason'}) and cannot be promoted`,
          };
        }

        if (TERMINAL_RELEASE_STATES.has(rel.state)) {
          return {
            status: 409,
            error: 'conflict' as ErrorCode,
            message: `Release '${id}' is in terminal state '${rel.state}' and cannot be promoted`,
          };
        }

        if (expectedSha && rel.desired_sha !== expectedSha) {
          return {
            status: 409,
            error: 'gate_failed' as ErrorCode,
            message: `expectedSourceSha '${expectedSha}' does not match release desired_sha '${rel.desired_sha}'`,
          };
        }

        // Idempotent replay if already approved or running
        if (rel.state === 'approved' || rel.state === 'running') {
          return {
            status: 200,
            body: { ...formatRelease(rel), idempotentReplay: true },
          };
        }

        // Wave-0 migration gate: verify min_migration_label is recorded in resolution.migration_ledger
        const effectiveMinMig = minMigrationLabel ?? rel.min_migration_label;
        if (effectiveMinMig) {
          const migRes = await client.query(
            `SELECT 1 FROM resolution.migration_ledger
              WHERE schema_name = 'sql' AND migration_label = $1
              LIMIT 1`,
            [effectiveMinMig],
          );
          if (migRes.rows.length === 0) {
            return {
              status: 409,
              error: 'gate_failed' as ErrorCode,
              message: `Wave-0 migration gate failed: '${effectiveMinMig}' is not recorded in resolution.migration_ledger`,
            };
          }
        }

        // Enforce single active release (mirrors uq_releases_single_active)
        const activeRes = await client.query(
          `SELECT release_id, release_key, state FROM deploy.releases
            WHERE state IN ('approved', 'running') AND release_id <> $1
            LIMIT 1`,
          [id],
        );
        if (activeRes.rows.length > 0) {
          const active = activeRes.rows[0];
          return {
            status: 409,
            error: 'conflict' as ErrorCode,
            message: `Another release '${active.release_key}' (${active.release_id}) is already '${active.state}'; halt or complete it before promoting`,
          };
        }

        if (dryRun) {
          return {
            status: 200,
            body: {
              dryRun: true,
              eligible: true,
              release: formatRelease(rel),
            },
          };
        }

        const updated = await client.query(
          `UPDATE deploy.releases
              SET state = 'approved',
                  approved_by = $2,
                  approved_at = now(),
                  min_migration_label = COALESCE($3, min_migration_label),
                  ci_run_id = COALESCE($4, ci_run_id),
                  updated_at = now()
            WHERE release_id = $1
            RETURNING *`,
          [id, approvedBy, minMigrationLabel, ciRunId],
        );

        return {
          status: 200,
          body: { ...formatRelease(updated.rows[0]), idempotentReplay: false },
        };
      });

      if ('error' in outcome && outcome.error) {
        return sendError(res, outcome.status, outcome.error, outcome.message);
      }
      return res.status(outcome.status).json(outcome.body);
    } catch (err: any) {
      if (err?.code === '23505') {
        return sendError(
          res,
          409,
          'conflict',
          'Another release is already active (approved or running)',
        );
      }
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── POST /api/fleet/releases/:id/halt ───────────────────────────────────
  async function haltRelease(req: Request, res: Response) {
    try {
      const id = trimString(req.params.id);
      if (!isUuid(id)) {
        return sendError(res, 400, 'validation_failed', 'Release id must be a valid UUID');
      }

      const body = isPlainObject(req.body) ? req.body : {};
      const reason = trimString(body.reason ?? body.haltedReason ?? body.halted_reason);
      if (!reason) {
        return sendError(res, 400, 'validation_failed', 'reason is required to halt a release');
      }

      const outcome = await withTransaction(pool, async (client) => {
        const relRes = await client.query(
          'SELECT * FROM deploy.releases WHERE release_id = $1 FOR UPDATE',
          [id],
        );
        if (relRes.rows.length === 0) {
          return { status: 404, error: 'not_found' as ErrorCode, message: `Release '${id}' not found` };
        }
        const rel = relRes.rows[0];

        if (rel.state === 'halted') {
          return {
            status: 200,
            body: { ...formatRelease(rel), idempotentReplay: true },
          };
        }

        if (TERMINAL_RELEASE_STATES.has(rel.state)) {
          return {
            status: 409,
            error: 'conflict' as ErrorCode,
            message: `Cannot halt release '${id}' in terminal state '${rel.state}'`,
          };
        }

        const updated = await client.query(
          `UPDATE deploy.releases
              SET state = 'halted',
                  halted_reason = $2,
                  updated_at = now()
            WHERE release_id = $1
            RETURNING *`,
          [id, reason],
        );
        return {
          status: 200,
          body: { ...formatRelease(updated.rows[0]), idempotentReplay: false },
        };
      });

      if ('error' in outcome && outcome.error) {
        return sendError(res, outcome.status, outcome.error, outcome.message);
      }
      return res.status(outcome.status).json(outcome.body);
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── POST /api/fleet/releases/:id/rollback ───────────────────────────────
  async function rollbackRelease(req: Request, res: Response) {
    try {
      const id = trimString(req.params.id);
      if (!isUuid(id)) {
        return sendError(res, 400, 'validation_failed', 'Release id must be a valid UUID');
      }

      const body = isPlainObject(req.body) ? req.body : {};
      const requestedBy = trimString(body.requestedBy ?? body.requested_by) || null;
      const approvedBy = trimString(body.approvedBy ?? body.approved_by) || null;
      const autoApprove = Boolean(body.autoApprove ?? body.auto_approve);
      if (autoApprove && !approvedBy) {
        return sendError(res, 400, 'validation_failed', 'approvedBy is required when autoApprove is true');
      }

      const rawTargetSha = trimString(body.targetSha ?? body.target_sha);
      let explicitTargetSha: string | null = null;
      if (rawTargetSha) {
        explicitTargetSha = normalizeSha(rawTargetSha);
        if (!explicitTargetSha) {
          return sendError(res, 400, 'validation_failed', 'targetSha must be a 7-64 char hex SHA');
        }
      }

      const rawTargetRelId = trimString(body.targetReleaseId ?? body.target_release_id);
      if (rawTargetRelId && !isUuid(rawTargetRelId)) {
        return sendError(res, 400, 'validation_failed', 'targetReleaseId must be a valid UUID');
      }

      const reason = trimString(body.reason) || `Rollback of release ${id}`;
      const idempotencyKey = readIdempotencyKey(req);

      const outcome = await withTransaction(pool, async (client) => {
        if (idempotencyKey) {
          const existing = await client.query(
            'SELECT * FROM deploy.releases WHERE idempotency_key = $1 LIMIT 1',
            [idempotencyKey],
          );
          if (existing.rows.length > 0) {
            const row = existing.rows[0];
            if (row.rollback_of_release_id !== id) {
              return {
                status: 409,
                error: 'conflict' as ErrorCode,
                message: `Idempotency-Key '${idempotencyKey}' already bound to another release`,
              };
            }
            return {
              status: 200,
              body: { ...formatRelease(row), idempotentReplay: true },
            };
          }
        }

        const srcRes = await client.query(
          'SELECT * FROM deploy.releases WHERE release_id = $1 FOR UPDATE',
          [id],
        );
        if (srcRes.rows.length === 0) {
          return { status: 404, error: 'not_found' as ErrorCode, message: `Release '${id}' not found` };
        }
        const src = srcRes.rows[0];

        let targetSha = explicitTargetSha;
        let targetMinMig: string | null = null;

        if (!targetSha && rawTargetRelId) {
          const tgtRes = await client.query(
            'SELECT desired_sha, min_migration_label FROM deploy.releases WHERE release_id = $1',
            [rawTargetRelId],
          );
          if (tgtRes.rows.length === 0) {
            return {
              status: 404,
              error: 'not_found' as ErrorCode,
              message: `Target release '${rawTargetRelId}' not found`,
            };
          }
          targetSha = tgtRes.rows[0].desired_sha;
          targetMinMig = tgtRes.rows[0].min_migration_label ?? null;
        }

        if (!targetSha) {
          const prevRes = await client.query(
            `SELECT desired_sha, min_migration_label FROM deploy.releases
              WHERE release_id <> $1 AND state = 'succeeded'
              ORDER BY created_at DESC, release_id DESC
              LIMIT 1`,
            [id],
          );
          if (prevRes.rows.length > 0) {
            targetSha = prevRes.rows[0].desired_sha;
            targetMinMig = prevRes.rows[0].min_migration_label ?? null;
          } else {
            const recRes = await client.query(
              `SELECT to_sha FROM deploy.receipts
                WHERE release_id <> $1 AND outcome = 'pass'
                ORDER BY COALESCE(verified_at, recorded_at) DESC, recorded_at DESC, receipt_id DESC
                LIMIT 1`,
              [id],
            );
            if (recRes.rows.length > 0) {
              targetSha = recRes.rows[0].to_sha;
            }
          }
        }

        if (!targetSha) {
          return {
            status: 409,
            error: 'gate_failed' as ErrorCode,
            message: 'No previous verified release or passing receipt found to roll back to',
          };
        }

        let haltedSource: any = null;
        if (src.state === 'approved' || src.state === 'running') {
          const halted = await client.query(
            `UPDATE deploy.releases
                SET state = 'halted',
                    halted_reason = $2,
                    updated_at = now()
              WHERE release_id = $1
              RETURNING *`,
            [id, reason],
          );
          haltedSource = formatRelease(halted.rows[0]);
        }

        if (autoApprove) {
          const otherActive = await client.query(
            `SELECT release_id, release_key, state FROM deploy.releases
              WHERE state IN ('approved', 'running') AND release_id <> $1
              LIMIT 1`,
            [id],
          );
          if (otherActive.rows.length > 0) {
            return {
              status: 409,
              error: 'conflict' as ErrorCode,
              message: `Another release '${otherActive.rows[0].release_key}' is currently active`,
            };
          }
        }

        const rollbackKey =
          trimString(body.releaseKey ?? body.release_key) ||
          `rollback-${src.release_key}-${targetSha.slice(0, 8)}-${Date.now()}`;

        const nextState: ReleaseState = autoApprove ? 'approved' : 'draft';
        const inserted = await client.query(
          `INSERT INTO deploy.releases (
             release_key, repository, branch, merged_sha, desired_sha,
             min_migration_label, state, requested_by, approved_by, approved_at,
             reason, idempotency_key, rollback_of_release_id, wave_policy
           )
           VALUES (
             $1, $2, $3, $4, $5,
             $6, $7, $8, $9, CASE WHEN $7 = 'approved' THEN now() ELSE NULL END,
             $10, $11, $12, $13::jsonb
           )
           RETURNING *`,
          [
            rollbackKey,
            src.repository,
            src.branch,
            targetSha,
            targetSha,
            targetMinMig,
            nextState,
            requestedBy ?? approvedBy,
            autoApprove ? approvedBy : null,
            reason,
            idempotencyKey,
            id,
            JSON.stringify(isPlainObject(src.wave_policy) ? src.wave_policy : {}),
          ],
        );

        return {
          status: 201,
          body: {
            ...formatRelease(inserted.rows[0]),
            idempotentReplay: false,
            haltedSourceRelease: haltedSource,
          },
        };
      });

      if ('error' in outcome && outcome.error) {
        return sendError(res, outcome.status, outcome.error, outcome.message);
      }
      return res.status(outcome.status).json(outcome.body);
    } catch (err: any) {
      if (err?.code === '23505') {
        return sendError(res, 409, 'conflict', `Rollback conflict: ${err.detail ?? err.message}`);
      }
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── GET /api/fleet/service-specs ────────────────────────────────────────
  async function listServiceSpecs(req: Request, res: Response) {
    try {
      const serviceFilter = trimString(req.query.service);
      const hostFilter = trimString(req.query.host ?? req.query.hostId);
      const waveFilter = parseIntParam(req.query.wave, -1, 0, 3);
      if (req.query.wave !== undefined && req.query.wave !== '' && waveFilter === null) {
        return sendError(res, 400, 'validation_failed', 'wave must be an integer between 0 and 3');
      }
      const enabledFilter = parseOptionalBoolean(req.query.enabled);
      if (enabledFilter === 'invalid') {
        return sendError(res, 400, 'validation_failed', 'enabled must be true or false');
      }

      const conditions: string[] = [];
      const params: unknown[] = [];

      if (serviceFilter) {
        params.push(serviceFilter);
        conditions.push(`ss.service_name = $${params.length}`);
      }
      if (waveFilter !== null && waveFilter >= 0) {
        params.push(waveFilter);
        conditions.push(`ss.wave = $${params.length}`);
      }
      if (enabledFilter !== null) {
        params.push(enabledFilter);
        conditions.push(`ss.enabled = $${params.length}`);
      }
      if (hostFilter) {
        params.push(hostFilter);
        conditions.push(`EXISTS (
          SELECT 1
            FROM terrain.service_endpoints ep
            JOIN terrain.servers ts
              ON ts.active_flag IS TRUE
             AND (ts.hostname = ep.host OR ts.ip_address = host(ep.ip) OR ts.ip_address = ep.ip::text)
           WHERE (ep.instance = ss.service_name OR (ss.unit_name IS NOT NULL AND ep.unit = ss.unit_name))
             AND (ts.hostname = $${params.length} OR ep.host = $${params.length})
        )`);
      }

      const where = conditions.length ? `WHERE ${conditions.join(' AND ')}` : '';
      const result = await pool.query(
        `SELECT ss.* FROM deploy.service_specs ss ${where}
          ORDER BY ss.wave ASC, ss.service_name ASC`,
        params,
      );

      const items = result.rows.map(formatServiceSpec);
      return res.json({ items, total: items.length });
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── GET /api/fleet/service-specs/:service ───────────────────────────────
  async function getServiceSpec(req: Request, res: Response) {
    try {
      const service = trimString(req.params.service);
      if (!service) {
        return sendError(res, 400, 'validation_failed', 'service path parameter is required');
      }
      const result = await pool.query(
        'SELECT * FROM deploy.service_specs WHERE service_name = $1',
        [service],
      );
      if (result.rows.length === 0) {
        return sendError(res, 404, 'not_found', `Service spec '${service}' not found`);
      }
      return res.json(formatServiceSpec(result.rows[0]));
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── PUT /api/fleet/service-specs/:service ───────────────────────────────
  async function putServiceSpec(req: Request, res: Response) {
    try {
      const service = trimString(req.params.service);
      if (!service) {
        return sendError(res, 400, 'validation_failed', 'service path parameter is required');
      }
      const body = isPlainObject(req.body) ? req.body : {};

      const wave = parseIntParam(body.wave, -1, 0, 3);
      if (wave === null || wave < 0) {
        return sendError(res, 400, 'validation_failed', 'wave is required and must be an integer between 0 and 3');
      }

      const enabledRaw = parseOptionalBoolean(body.enabled);
      if (enabledRaw === 'invalid') {
        return sendError(res, 400, 'validation_failed', 'enabled must be a boolean');
      }
      const enabled = enabledRaw ?? true;

      const buildCommand = trimString(body.buildCommand ?? body.build_command) || null;
      const unitName = trimString(body.unitName ?? body.unit_name ?? body.unit) || null;
      const healthUrl = trimString(body.healthUrl ?? body.health_url) || null;

      const rawDeps = body.dependencies ?? [];
      if (!Array.isArray(rawDeps) || rawDeps.some((d) => typeof d !== 'string' || !d.trim())) {
        return sendError(res, 400, 'validation_failed', 'dependencies must be an array of non-empty strings');
      }
      const dependencies = rawDeps.map((d) => d.trim());

      const restartPolicy = trimString(body.restartPolicy ?? body.restart_policy) || 'halt_on_failure';
      if (!RESTART_POLICY_SET.has(restartPolicy)) {
        return sendError(
          res,
          400,
          'validation_failed',
          `restartPolicy must be one of: ${RESTART_POLICIES.join(', ')}`,
        );
      }

      const healthTimeoutMs = parseIntParam(body.healthTimeoutMs ?? body.health_timeout_ms, 15000, 100, 600_000);
      if (healthTimeoutMs === null) {
        return sendError(res, 400, 'validation_failed', 'healthTimeoutMs must be an integer between 100 and 600000');
      }

      const healthRetries = parseIntParam(body.healthRetries ?? body.health_retries, 3, 1, 50);
      if (healthRetries === null) {
        return sendError(res, 400, 'validation_failed', 'healthRetries must be an integer between 1 and 50');
      }

      const rawContract = body.contractProbe ?? body.contract_probe;
      if (rawContract !== undefined && rawContract !== null && !isPlainObject(rawContract)) {
        return sendError(res, 400, 'validation_failed', 'contractProbe must be a JSON object');
      }
      const rawDrain = body.drainMetadata ?? body.drain_metadata;
      if (rawDrain !== undefined && rawDrain !== null && !isPlainObject(rawDrain)) {
        return sendError(res, 400, 'validation_failed', 'drainMetadata must be a JSON object');
      }
      const rawMeta = body.metadataJson ?? body.metadata_json;
      if (rawMeta !== undefined && rawMeta !== null && !isPlainObject(rawMeta)) {
        return sendError(res, 400, 'validation_failed', 'metadataJson must be a JSON object');
      }

      const result = await pool.query(
        `INSERT INTO deploy.service_specs (
           service_name, enabled, build_command, unit_name, wave,
           dependencies, restart_policy, health_url, health_timeout_ms,
           health_retries, contract_probe, drain_metadata, metadata_json,
           updated_at
         )
         VALUES (
           $1, $2, $3, $4, $5,
           $6::text[], $7, $8, $9,
           $10, $11::jsonb, $12::jsonb, $13::jsonb,
           now()
         )
         ON CONFLICT (service_name) DO UPDATE
           SET enabled = EXCLUDED.enabled,
               build_command = EXCLUDED.build_command,
               unit_name = EXCLUDED.unit_name,
               wave = EXCLUDED.wave,
               dependencies = EXCLUDED.dependencies,
               restart_policy = EXCLUDED.restart_policy,
               health_url = EXCLUDED.health_url,
               health_timeout_ms = EXCLUDED.health_timeout_ms,
               health_retries = EXCLUDED.health_retries,
               contract_probe = EXCLUDED.contract_probe,
               drain_metadata = EXCLUDED.drain_metadata,
               metadata_json = EXCLUDED.metadata_json,
               updated_at = now()
         RETURNING *`,
        [
          service,
          enabled,
          buildCommand,
          unitName,
          wave,
          dependencies,
          restartPolicy,
          healthUrl,
          healthTimeoutMs,
          healthRetries,
          JSON.stringify(isPlainObject(rawContract) ? rawContract : {}),
          JSON.stringify(isPlainObject(rawDrain) ? rawDrain : {}),
          JSON.stringify(isPlainObject(rawMeta) ? rawMeta : {}),
        ],
      );

      return res.status(200).json(formatServiceSpec(result.rows[0]));
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── PATCH /api/fleet/service-specs/:service ─────────────────────────────
  async function patchServiceSpec(req: Request, res: Response) {
    try {
      const service = trimString(req.params.service);
      if (!service) {
        return sendError(res, 400, 'validation_failed', 'service path parameter is required');
      }
      const body = isPlainObject(req.body) ? req.body : {};

      const bodyName = trimString(body.serviceName ?? body.service_name ?? body.service);
      if (bodyName && bodyName !== service) {
        return sendError(
          res,
          400,
          'validation_failed',
          'service_name is immutable and cannot be renamed via PATCH',
        );
      }

      const existingRes = await pool.query(
        'SELECT * FROM deploy.service_specs WHERE service_name = $1',
        [service],
      );
      if (existingRes.rows.length === 0) {
        return sendError(res, 404, 'not_found', `Service spec '${service}' not found`);
      }
      const cur = existingRes.rows[0];

      let enabled = Boolean(cur.enabled);
      if ('enabled' in body) {
        const parsed = parseOptionalBoolean(body.enabled);
        if (parsed === 'invalid' || parsed === null) {
          return sendError(res, 400, 'validation_failed', 'enabled must be a boolean');
        }
        enabled = parsed;
      }

      let wave = Number(cur.wave);
      if ('wave' in body) {
        const parsed = parseIntParam(body.wave, -1, 0, 3);
        if (parsed === null || parsed < 0) {
          return sendError(res, 400, 'validation_failed', 'wave must be an integer between 0 and 3');
        }
        wave = parsed;
      }

      let dependencies: string[] = Array.isArray(cur.dependencies) ? cur.dependencies : [];
      if ('dependencies' in body) {
        if (!Array.isArray(body.dependencies) || body.dependencies.some((d) => typeof d !== 'string' || !d.trim())) {
          return sendError(res, 400, 'validation_failed', 'dependencies must be an array of non-empty strings');
        }
        dependencies = body.dependencies.map((d) => d.trim());
      }

      let restartPolicy: string = cur.restart_policy;
      if ('restartPolicy' in body || 'restart_policy' in body) {
        const rp = trimString(body.restartPolicy ?? body.restart_policy);
        if (!RESTART_POLICY_SET.has(rp)) {
          return sendError(
            res,
            400,
            'validation_failed',
            `restartPolicy must be one of: ${RESTART_POLICIES.join(', ')}`,
          );
        }
        restartPolicy = rp;
      }

      let healthTimeoutMs = Number(cur.health_timeout_ms);
      if ('healthTimeoutMs' in body || 'health_timeout_ms' in body) {
        const parsed = parseIntParam(body.healthTimeoutMs ?? body.health_timeout_ms, -1, 100, 600_000);
        if (parsed === null || parsed < 100) {
          return sendError(res, 400, 'validation_failed', 'healthTimeoutMs must be an integer between 100 and 600000');
        }
        healthTimeoutMs = parsed;
      }

      let healthRetries = Number(cur.health_retries);
      if ('healthRetries' in body || 'health_retries' in body) {
        const parsed = parseIntParam(body.healthRetries ?? body.health_retries, -1, 1, 50);
        if (parsed === null || parsed < 1) {
          return sendError(res, 400, 'validation_failed', 'healthRetries must be an integer between 1 and 50');
        }
        healthRetries = parsed;
      }

      const buildCommand =
        'buildCommand' in body || 'build_command' in body
          ? trimString(body.buildCommand ?? body.build_command) || null
          : cur.build_command;

      const unitName =
        'unitName' in body || 'unit_name' in body || 'unit' in body
          ? trimString(body.unitName ?? body.unit_name ?? body.unit) || null
          : cur.unit_name;

      const healthUrl =
        'healthUrl' in body || 'health_url' in body
          ? trimString(body.healthUrl ?? body.health_url) || null
          : cur.health_url;

      let contractProbe = isPlainObject(cur.contract_probe) ? cur.contract_probe : {};
      if ('contractProbe' in body || 'contract_probe' in body) {
        const val = body.contractProbe ?? body.contract_probe;
        if (!isPlainObject(val)) {
          return sendError(res, 400, 'validation_failed', 'contractProbe must be a JSON object');
        }
        contractProbe = val;
      }

      let drainMetadata = isPlainObject(cur.drain_metadata) ? cur.drain_metadata : {};
      if ('drainMetadata' in body || 'drain_metadata' in body) {
        const val = body.drainMetadata ?? body.drain_metadata;
        if (!isPlainObject(val)) {
          return sendError(res, 400, 'validation_failed', 'drainMetadata must be a JSON object');
        }
        drainMetadata = val;
      }

      let metadataJson = isPlainObject(cur.metadata_json) ? cur.metadata_json : {};
      if ('metadataJson' in body || 'metadata_json' in body) {
        const val = body.metadataJson ?? body.metadata_json;
        if (!isPlainObject(val)) {
          return sendError(res, 400, 'validation_failed', 'metadataJson must be a JSON object');
        }
        metadataJson = val;
      }

      const updated = await pool.query(
        `UPDATE deploy.service_specs
            SET enabled = $2,
                build_command = $3,
                unit_name = $4,
                wave = $5,
                dependencies = $6::text[],
                restart_policy = $7,
                health_url = $8,
                health_timeout_ms = $9,
                health_retries = $10,
                contract_probe = $11::jsonb,
                drain_metadata = $12::jsonb,
                metadata_json = $13::jsonb,
                updated_at = now()
          WHERE service_name = $1
          RETURNING *`,
        [
          service,
          enabled,
          buildCommand,
          unitName,
          wave,
          dependencies,
          restartPolicy,
          healthUrl,
          healthTimeoutMs,
          healthRetries,
          JSON.stringify(contractProbe),
          JSON.stringify(drainMetadata),
          JSON.stringify(metadataJson),
        ],
      );

      return res.status(200).json(formatServiceSpec(updated.rows[0]));
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── POST /api/fleet/receipts ────────────────────────────────────────────
  async function createReceipt(req: Request, res: Response) {
    try {
      const body = isPlainObject(req.body) ? req.body : {};
      const releaseId = trimString(body.releaseId ?? body.release_id);
      if (!isUuid(releaseId)) {
        return sendError(res, 400, 'validation_failed', 'release_id must be a valid UUID');
      }
      const host = trimString(body.host ?? body.hostId ?? body.host_id);
      if (!host) {
        return sendError(res, 400, 'validation_failed', 'host is required');
      }
      const attempt = parseIntParam(body.attempt, 1, 1, 10_000);
      if (attempt === null) {
        return sendError(res, 400, 'validation_failed', 'attempt must be a positive integer');
      }

      const isBatch = Array.isArray(body.services);
      const batchExtra: Record<string, unknown> = {};
      if (body.runnerVersion ?? body.runner_version) {
        batchExtra.runnerVersion = body.runnerVersion ?? body.runner_version;
      }
      if (body.wave !== undefined && body.wave !== null) {
        batchExtra.wave = body.wave;
      }
      if (isPlainObject(body.drain)) {
        batchExtra.drain = body.drain;
      }
      if (body.error !== undefined && body.error !== null) {
        batchExtra.error = body.error;
      }
      const batchDrainedOk =
        isPlainObject(body.drain) && typeof body.drain.cleared === 'boolean'
          ? body.drain.cleared
          : null;

      const parsedItems: ParsedReceiptItem[] = [];
      if (isBatch) {
        const rawServices = body.services as unknown[];
        if (rawServices.length === 0) {
          return sendError(res, 400, 'validation_failed', 'services array must contain at least one item');
        }
        for (const entry of rawServices) {
          if (!isPlainObject(entry)) {
            return sendError(res, 400, 'validation_failed', 'each entry in services must be a JSON object');
          }
          const parsed = parseReceiptServiceItem(entry, {
            outcome: body.outcome,
            observedAt: body.observedAt ?? body.observed_at ?? body.verifiedAt ?? body.verified_at,
            drainedOk: batchDrainedOk,
            extraDetail: batchExtra,
          });
          if (!parsed.ok) {
            return sendError(res, 400, 'validation_failed', parsed.message);
          }
          parsedItems.push(parsed.value);
        }
      } else {
        const parsed = parseReceiptServiceItem(body, {
          observedAt: body.observedAt ?? body.observed_at,
          drainedOk: batchDrainedOk,
          extraDetail: batchExtra,
        });
        if (!parsed.ok) {
          return sendError(res, 400, 'validation_failed', parsed.message);
        }
        parsedItems.push(parsed.value);
      }

      const txResult = await withTransaction(pool, async (client) => {
        const relRes = await client.query(
          'SELECT release_id, state FROM deploy.releases WHERE release_id = $1 FOR UPDATE',
          [releaseId],
        );
        if (relRes.rows.length === 0) {
          return { status: 404, error: 'not_found' as ErrorCode, message: `Release '${releaseId}' not found` };
        }
        const rel = relRes.rows[0];

        const storedReceipts: any[] = [];
        let createdCount = 0;
        let replayedCount = 0;

        for (const item of parsedItems) {
          const ins = await client.query(
            `INSERT INTO deploy.receipts (
               release_id, host, service, attempt,
               from_sha, to_sha, build_ms,
               drained_ok, health_ok, probe_ok,
               outcome, verified_at, detail_json
             )
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb)
             ON CONFLICT (release_id, host, service, attempt) DO NOTHING
             RETURNING *`,
            [
              releaseId,
              host,
              item.service,
              attempt,
              item.fromSha,
              item.toSha,
              item.buildMs,
              item.drainedOk,
              item.healthOk,
              item.probeOk,
              item.outcome,
              item.verifiedAt,
              JSON.stringify(item.detailJson),
            ],
          );

          if (ins.rows.length > 0) {
            createdCount += 1;
            storedReceipts.push(formatReceipt(ins.rows[0]));
          } else {
            replayedCount += 1;
            const existing = await client.query(
              `SELECT * FROM deploy.receipts
                WHERE release_id = $1 AND host = $2 AND service = $3 AND attempt = $4`,
              [releaseId, host, item.service, attempt],
            );
            if (existing.rows.length > 0) {
              storedReceipts.push(formatReceipt(existing.rows[0]));
            }
          }
        }

        // First receipt against an approved release advances state -> running.
        if (createdCount > 0 && rel.state === 'approved') {
          await client.query(
            `UPDATE deploy.releases
                SET state = 'running', updated_at = now()
              WHERE release_id = $1 AND state = 'approved'`,
            [releaseId],
          );
        }

        const status = createdCount > 0 ? 201 : 200;
        if (!isBatch && storedReceipts.length === 1) {
          return {
            status,
            body: {
              ...storedReceipts[0],
              idempotentReplay: createdCount === 0,
              createdCount,
              replayedCount,
              receipts: storedReceipts,
            },
          };
        }

        return {
          status,
          body: {
            releaseId,
            host,
            attempt,
            idempotentReplay: createdCount === 0,
            createdCount,
            replayedCount,
            receipts: storedReceipts,
          },
        };
      });

      if ('error' in txResult && txResult.error) {
        return sendError(res, txResult.status, txResult.error, txResult.message);
      }
      return res.status(txResult.status).json(txResult.body);
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── GET /api/fleet/receipts & GET /api/fleet/hosts/:hostId/receipts ─────
  async function queryReceipts(
    req: Request,
    res: Response,
    forcedHost?: string,
  ) {
    try {
      const rawReleaseId = trimString(req.query.releaseId ?? req.query.release_id);
      if (rawReleaseId && !isUuid(rawReleaseId)) {
        return sendError(res, 400, 'validation_failed', 'releaseId must be a valid UUID');
      }
      const host = forcedHost ?? trimString(req.query.host ?? req.query.hostId ?? req.query.host_id);
      const service = trimString(req.query.service);

      const rawOutcome = trimString(req.query.outcome).toLowerCase();
      if (rawOutcome && !RECEIPT_OUTCOME_SET.has(rawOutcome)) {
        return sendError(
          res,
          400,
          'validation_failed',
          `Invalid outcome '${rawOutcome}'. Allowed: ${RECEIPT_OUTCOMES.join(', ')}`,
        );
      }

      const wave = parseIntParam(req.query.wave, -1, 0, 3);
      if (req.query.wave !== undefined && req.query.wave !== '' && wave === null) {
        return sendError(res, 400, 'validation_failed', 'wave must be an integer between 0 and 3');
      }

      const rawSince = trimString(req.query.since);
      const since = rawSince ? parseIso(rawSince) : null;
      if (rawSince && !since) {
        return sendError(res, 400, 'validation_failed', 'since must be a valid ISO timestamp');
      }

      const rawUntil = trimString(req.query.until);
      const until = rawUntil ? parseIso(rawUntil) : null;
      if (rawUntil && !until) {
        return sendError(res, 400, 'validation_failed', 'until must be a valid ISO timestamp');
      }

      const limit = parseIntParam(req.query.limit, 100, 1, 500);
      if (limit === null) {
        return sendError(res, 400, 'validation_failed', 'limit must be an integer between 1 and 500');
      }
      const offset = parseIntParam(req.query.offset, 0, 0, 1_000_000);
      if (offset === null) {
        return sendError(res, 400, 'validation_failed', 'offset must be a non-negative integer');
      }

      const conditions: string[] = [];
      const params: unknown[] = [];

      if (rawReleaseId) {
        params.push(rawReleaseId);
        conditions.push(`r.release_id = $${params.length}`);
      }
      if (host) {
        params.push(host);
        conditions.push(`r.host = $${params.length}`);
      }
      if (service) {
        params.push(service);
        conditions.push(`r.service = $${params.length}`);
      }
      if (rawOutcome) {
        params.push(rawOutcome);
        conditions.push(`r.outcome = $${params.length}`);
      }
      if (wave !== null && wave >= 0) {
        params.push(wave);
        conditions.push(`ss.wave = $${params.length}`);
      }
      if (since) {
        params.push(since);
        conditions.push(`r.recorded_at >= $${params.length}::timestamptz`);
      }
      if (until) {
        params.push(until);
        conditions.push(`r.recorded_at <= $${params.length}::timestamptz`);
      }

      const joinSpec =
        wave !== null && wave >= 0
          ? 'JOIN deploy.service_specs ss ON ss.service_name = r.service'
          : '';
      const where = conditions.length ? `WHERE ${conditions.join(' AND ')}` : '';
      const listParams = [...params, limit, offset];

      const [dataRes, countRes] = await Promise.all([
        pool.query(
          `SELECT r.* FROM deploy.receipts r ${joinSpec} ${where}
            ORDER BY r.recorded_at DESC, r.attempt DESC, r.receipt_id DESC
            LIMIT $${params.length + 1} OFFSET $${params.length + 2}`,
          listParams,
        ),
        pool.query(
          `SELECT COUNT(*)::int AS total FROM deploy.receipts r ${joinSpec} ${where}`,
          params,
        ),
      ]);

      const total = Number(countRes.rows[0]?.total ?? 0);
      const items = dataRes.rows.map(formatReceipt);
      const envelope: Record<string, unknown> = { items, total, limit, offset };
      if (forcedHost) envelope.host = forcedHost;
      return res.json(envelope);
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  async function listReceipts(req: Request, res: Response) {
    return queryReceipts(req, res);
  }

  async function listHostReceipts(req: Request, res: Response) {
    const hostId = trimString(req.params.hostId);
    if (!hostId) {
      return sendError(res, 400, 'validation_failed', 'hostId path parameter is required');
    }
    return queryReceipts(req, res, hostId);
  }

  // ── GET /api/fleet/release-status ───────────────────────────────────────
  async function getReleaseStatus(req: Request, res: Response) {
    try {
      const rawReleaseId = trimString(req.query.releaseId ?? req.query.release_id);
      const hostFilter = trimString(req.query.hostId ?? req.query.host);
      const includeReceipts = parseOptionalBoolean(req.query.includeReceipts) === true;
      const includeServiceSpecs = parseOptionalBoolean(req.query.includeServiceSpecs) === true;

      if (rawReleaseId && rawReleaseId !== 'current' && !isUuid(rawReleaseId)) {
        return sendError(res, 400, 'validation_failed', "releaseId must be a valid UUID or 'current'");
      }

      const relQuery =
        rawReleaseId && rawReleaseId !== 'current'
          ? pool.query('SELECT * FROM deploy.releases WHERE release_id = $1 LIMIT 1', [rawReleaseId])
          : pool.query(
              `SELECT * FROM deploy.releases
                ORDER BY CASE WHEN state IN ('approved', 'running') THEN 0 ELSE 1 END,
                         created_at DESC,
                         release_id DESC
                LIMIT 1`,
            );

      const [relRes, specsRes] = await Promise.all([
        relQuery,
        pool.query('SELECT * FROM deploy.service_specs WHERE enabled IS TRUE ORDER BY wave ASC, service_name ASC'),
      ]);

      if (rawReleaseId && rawReleaseId !== 'current' && relRes.rows.length === 0) {
        return sendError(res, 404, 'not_found', `Release '${rawReleaseId}' not found`);
      }

      const generatedAt = new Date().toISOString();
      const specs = specsRes.rows;

      if (relRes.rows.length === 0) {
        return res.json({
          generatedAt,
          stale: false,
          release: null,
          merged: { state: 'UNKNOWN', sha: null, ci: { state: 'UNKNOWN', runId: null } },
          approved: { state: 'PENDING', by: null, at: null },
          running: {
            state: 'NOT_STARTED',
            desiredHosts: 0,
            reportedHosts: 0,
            healthyHosts: 0,
            failedHosts: 0,
            lastReceiptAt: null,
          },
          waves: buildWavesFromSpecs(specs).map((w) => ({
            ...w,
            state: 'PENDING',
            hosts: [],
          })),
          halt: { active: false, reason: null, at: null },
          services: specs.map((s) => ({
            name: s.service_name,
            desiredSha: null,
            runningSha: null,
            health: 'UNKNOWN',
            status: 'unverified',
            wave: Number(s.wave),
            dependencies: Array.isArray(s.dependencies) ? s.dependencies : [],
          })),
          actions: {
            canCreate: true,
            canPromote: false,
            canHalt: false,
            canRollback: false,
            disabledReasons: ['No release exists yet'],
          },
          ...(includeServiceSpecs ? { serviceSpecs: specs.map(formatServiceSpec) } : {}),
          ...(includeReceipts ? { receipts: [] } : {}),
        });
      }

      const rel = relRes.rows[0];
      const formattedRel = formatRelease(rel);

      // Query deploy.v_fleet_release_status (filtered by host if requested)
      const statusParams: unknown[] = [];
      const statusWhere: string[] = [];
      if (hostFilter) {
        statusParams.push(hostFilter);
        statusWhere.push(`host = $${statusParams.length}`);
      }
      const statusRowsRes = await pool.query(
        `SELECT * FROM deploy.v_fleet_release_status ${statusWhere.length ? `WHERE ${statusWhere.join(' AND ')}` : ''}
          ORDER BY wave ASC, host ASC, service ASC`,
        statusParams,
      );

      // Also fetch receipts for this specific release so host/wave state reflects explicit releaseId queries
      const recParams: unknown[] = [rel.release_id];
      const recHostClause = hostFilter ? `AND host = $2` : '';
      if (hostFilter) recParams.push(hostFilter);
      const receiptsRes = await pool.query(
        `SELECT * FROM deploy.receipts
          WHERE release_id = $1 ${recHostClause}
          ORDER BY recorded_at DESC, attempt DESC, receipt_id DESC`,
        recParams,
      );

      const statusRows = statusRowsRes.rows.filter(
        (r) => !rawReleaseId || rawReleaseId === 'current' || r.release_id === rel.release_id,
      );
      const releaseReceipts = receiptsRes.rows;

      // Aggregate per-host metrics across discovered topology + reported receipts
      const hostSet = new Set<string>();
      const reportedHosts = new Set<string>();
      const failedHosts = new Set<string>();
      const healthyHosts = new Set<string>();
      let lastReceiptAt: string | null = null;

      for (const row of statusRows) {
        hostSet.add(String(row.host));
      }
      for (const r of releaseReceipts) {
        hostSet.add(String(r.host));
        reportedHosts.add(String(r.host));
        const ts = parseIso(r.recorded_at);
        if (ts && (!lastReceiptAt || ts > lastReceiptAt)) lastReceiptAt = ts;
      }

      for (const host of hostSet) {
        const hostStatusRows = statusRows.filter((r) => r.host === host);
        const hostRecs = releaseReceipts.filter((r) => r.host === host);
        const hasFailure = hostRecs.some((r) => FAILURE_OUTCOMES.has(String(r.outcome)));
        if (hasFailure) {
          failedHosts.add(host);
        } else if (hostStatusRows.length > 0 && hostStatusRows.every((r) => r.status === 'current')) {
          healthyHosts.add(host);
        } else if (hostStatusRows.length === 0 && hostRecs.length > 0 && hostRecs.every((r) => r.outcome === 'pass' || r.outcome === 'skipped')) {
          healthyHosts.add(host);
        }
      }

      let runningState: 'NOT_STARTED' | 'PARTIAL' | 'RUNNING' | 'HALTED' | 'FAILED';
      if (rel.state === 'halted') {
        runningState = 'HALTED';
      } else if (rel.state === 'failed' || failedHosts.size > 0) {
        runningState = 'FAILED';
      } else if (rel.state === 'succeeded') {
        runningState = 'RUNNING';
      } else if (reportedHosts.size === 0 && healthyHosts.size === 0) {
        runningState = 'NOT_STARTED';
      } else if (hostSet.size > 0 && healthyHosts.size === hostSet.size) {
        runningState = 'RUNNING';
      } else {
        runningState = 'PARTIAL';
      }

      // Build wave breakdown
      const waveNumbers = Array.from(
        new Set<number>([
          ...specs.map((s) => Number(s.wave)),
          ...statusRows.map((r) => Number(r.wave)),
        ]),
      ).sort((a, b) => a - b);

      const waves = waveNumbers.map((waveNum) => {
        const waveServices = specs
          .filter((s) => Number(s.wave) === waveNum)
          .map((s) => String(s.service_name));
        const waveRows = statusRows.filter((r) => Number(r.wave) === waveNum);
        const waveHosts = Array.from(new Set(waveRows.map((r) => String(r.host)))).sort();

        const hosts = waveHosts.map((h) => {
          const rowsForHost = waveRows.filter((r) => r.host === h);
          const recsForHost = releaseReceipts.filter(
            (r) => r.host === h && waveServices.includes(String(r.service)),
          );
          const failRec = recsForHost.find((r) => FAILURE_OUTCOMES.has(String(r.outcome)));
          const latestRec = recsForHost[0];
          const allCurrent = rowsForHost.length > 0 && rowsForHost.every((r) => r.status === 'current');
          return {
            hostId: h,
            state: failRec
              ? String(failRec.outcome).toUpperCase()
              : allCurrent
                ? 'CURRENT'
                : latestRec
                  ? String(latestRec.outcome).toUpperCase()
                  : 'PENDING',
            lastReceiptAt: latestRec ? parseIso(latestRec.recorded_at) : null,
            error: failRec ? String(failRec.outcome) : null,
          };
        });

        let waveState: 'PENDING' | 'ACTIVE' | 'COMPLETE' | 'BLOCKED' = 'PENDING';
        if (rel.state === 'halted' || hosts.some((h) => h.error !== null)) {
          waveState = 'BLOCKED';
        } else if (hosts.length > 0 && hosts.every((h) => h.state === 'CURRENT')) {
          waveState = 'COMPLETE';
        } else if (hosts.some((h) => h.lastReceiptAt !== null) || rel.state === 'running') {
          waveState = 'ACTIVE';
        }

        return {
          number: waveNum,
          purpose: waveNum === 0 ? 'migration' : waveNum === 1 ? 'apis' : waveNum === 2 ? 'uis' : 'workers',
          state: waveState,
          services: waveServices,
          hosts,
        };
      });

      // Build service summary rows
      const services = specs.map((s) => {
        const rows = statusRows.filter((r) => r.service === s.service_name);
        const latestRec = releaseReceipts.find((r) => r.service === s.service_name);
        const hasFail = releaseReceipts.some(
          (r) => r.service === s.service_name && FAILURE_OUTCOMES.has(String(r.outcome)),
        );
        const runningSha =
          rows.find((r) => r.running_sha)?.running_sha ??
          (latestRec?.outcome === 'pass' ? latestRec.to_sha : null);
        const statusVal =
          rows.length === 0
            ? 'unverified'
            : rows.every((r) => r.status === 'current')
              ? 'current'
              : rows.some((r) => r.status === 'drifted')
                ? 'drifted'
                : rows.some((r) => r.status === 'merged_not_approved')
                  ? 'merged_not_approved'
                  : 'unverified';
        const health = hasFail
          ? 'DOWN'
          : statusVal === 'current'
            ? 'HEALTHY'
            : statusVal === 'drifted'
              ? 'DEGRADED'
              : 'UNKNOWN';

        return {
          name: s.service_name,
          desiredSha: rel.desired_sha,
          runningSha,
          health,
          status: statusVal,
          wave: Number(s.wave),
          dependencies: Array.isArray(s.dependencies) ? s.dependencies : [],
          hosts: rows.map((r) => ({
            host: r.host,
            status: r.status,
            runningSha: r.running_sha ?? null,
            verifiedAt: parseIso(r.verified_at),
            latestOutcome: r.latest_outcome ?? null,
          })),
        };
      });

      const disabledReasons: string[] = [];
      const canPromote = rel.state === 'draft';
      if (!canPromote) disabledReasons.push(`Release is '${rel.state}', not 'draft'`);
      const canHalt = rel.state === 'draft' || rel.state === 'approved' || rel.state === 'running';
      const canRollback = rel.state !== 'draft';

      const response: Record<string, unknown> = {
        generatedAt,
        stale: false,
        release: {
          id: formattedRel.id,
          releaseKey: formattedRel.releaseKey,
          sourceSha: formattedRel.desiredSha,
          mergedSha: formattedRel.mergedSha,
          desiredSha: formattedRel.desiredSha,
          state: formattedRel.state,
          status: formattedRel.status,
          minMigrationLabel: formattedRel.minMigrationLabel,
        },
        merged: {
          state: rel.ci_run_id ? 'VERIFIED' : 'PENDING',
          sha: rel.merged_sha,
          ci: {
            state: rel.ci_run_id ? 'PASS' : 'UNKNOWN',
            runId: rel.ci_run_id ?? null,
          },
        },
        approved: formattedRel.approved,
        running: {
          state: runningState,
          desiredHosts: hostSet.size,
          reportedHosts: reportedHosts.size,
          healthyHosts: healthyHosts.size,
          failedHosts: failedHosts.size,
          lastReceiptAt,
        },
        waves,
        halt: formattedRel.halt,
        services,
        actions: {
          canCreate: true,
          canPromote,
          canHalt,
          canRollback,
          disabledReasons,
        },
      };

      if (includeServiceSpecs) {
        response.serviceSpecs = specs.map(formatServiceSpec);
      }
      if (includeReceipts) {
        response.receipts = releaseReceipts.map(formatReceipt);
      }

      return res.json(response);
    } catch (err: any) {
      return sendError(res, 500, 'internal_error', String(err?.message ?? err));
    }
  }

  // ── GET /api/fleet/drain-status ─────────────────────────────────────────
  // Read-only server-side drain predicate check so host reconcilers never
  // require direct PostgreSQL credentials. Fail-closed on any query failure.
  async function getDrainStatus(_req: Request, res: Response) {
    try {
      const [harnessRes, attemptsRes, leasesRes] = await Promise.all([
        pool.query(
          `SELECT COUNT(*)::int AS active_count
             FROM nebula.harness_jobs
            WHERE state NOT IN ('completed', 'failed', 'timed_out', 'cancelled')`,
        ),
        pool.query(
          `SELECT COUNT(*)::int AS active_count
             FROM execution.attempts
            WHERE status IN ('CREATED', 'RUNNING')`,
        ),
        pool.query(
          `SELECT
             COUNT(*) FILTER (WHERE status = 'ACTIVE' AND expires_at > now())::int AS active_count,
             COUNT(*) FILTER (WHERE status = 'ACTIVE' AND expires_at <= now())::int AS stale_count
           FROM execution.leases`,
        ),
      ]);

      const activeHarnessJobs = Number(harnessRes.rows[0]?.active_count ?? 0);
      const activeAttempts = Number(attemptsRes.rows[0]?.active_count ?? 0);
      const activeLeases = Number(leasesRes.rows[0]?.active_count ?? 0);
      const staleLeases = Number(leasesRes.rows[0]?.stale_count ?? 0);

      const blockers: string[] = [];
      if (activeHarnessJobs > 0) blockers.push(`${activeHarnessJobs} active harness job(s)`);
      if (activeAttempts > 0) blockers.push(`${activeAttempts} active execution attempt(s)`);
      if (activeLeases > 0) blockers.push(`${activeLeases} active execution lease(s)`);
      if (staleLeases > 0) blockers.push(`${staleLeases} stale un-reconciled execution lease(s)`);

      const totalBlockers = activeHarnessJobs + activeAttempts + activeLeases + staleLeases;
      const safeToDrain = totalBlockers === 0;

      return res.json({
        checkedAt: new Date().toISOString(),
        safeToDrain,
        activeHarnessJobs,
        activeAttempts,
        activeLeases,
        staleLeases,
        totalBlockers,
        blockers,
        sources: {
          harnessJobs: 'nebula.harness_jobs',
          executionAttempts: 'execution.attempts',
          executionLeases: 'execution.leases',
        },
      });
    } catch (err: any) {
      return sendError(
        res,
        503,
        'service_unavailable',
        `Drain status check failed (fail-closed): ${err?.message ?? err}`,
        { safeToDrain: false },
      );
    }
  }

  return {
    listReleases,
    createRelease,
    getRelease,
    promoteRelease,
    haltRelease,
    rollbackRelease,
    listServiceSpecs,
    getServiceSpec,
    putServiceSpec,
    patchServiceSpec,
    createReceipt,
    listReceipts,
    listHostReceipts,
    getReleaseStatus,
    getDrainStatus,
  };
}
