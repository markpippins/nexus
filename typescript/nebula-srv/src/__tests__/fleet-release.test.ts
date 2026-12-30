/**
 * fleet-release.test.ts — Hermetic HTTP contract & state-machine tests for
 * Plan #8261681 Slice 1 (`/api/fleet/*` on nebula-srv).
 *
 * Uses an in-memory FakeFleetDb that models the V246 PostgreSQL constraints:
 *   - deploy.releases (idempotency_key unique, release_key unique, single active release)
 *   - deploy.service_specs (PK service_name, wave 0..3, no host column)
 *   - deploy.receipts (append-only, UNIQUE (release_id, host, service, attempt) ON CONFLICT DO NOTHING)
 *   - deploy.v_fleet_release_status (current | unverified | merged_not_approved | drifted)
 *   - resolution.migration_ledger (Wave-0 migration gate)
 *   - nebula.harness_jobs, execution.attempts, execution.leases (drain-status)
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import express from 'express';
import type { Server } from 'http';
import { randomUUID } from 'crypto';
import { createRoutes } from '../routes';

interface ReleaseRow {
  release_id: string;
  release_key: string;
  repository: string;
  branch: string;
  merged_sha: string;
  desired_sha: string;
  min_migration_label: string | null;
  ci_run_id: string | null;
  state: string;
  requested_by: string | null;
  approved_by: string | null;
  approved_at: Date | null;
  reason: string | null;
  idempotency_key: string | null;
  rollback_of_release_id: string | null;
  wave_policy: Record<string, unknown>;
  halted_reason: string | null;
  created_at: Date;
  updated_at: Date;
}

interface SpecRow {
  service_name: string;
  enabled: boolean;
  build_command: string | null;
  unit_name: string | null;
  wave: number;
  dependencies: string[];
  restart_policy: string;
  health_url: string | null;
  health_timeout_ms: number;
  health_retries: number;
  contract_probe: Record<string, unknown>;
  drain_metadata: Record<string, unknown>;
  metadata_json: Record<string, unknown>;
  created_at: Date;
  updated_at: Date;
}

interface ReceiptRow {
  receipt_id: string;
  release_id: string;
  host: string;
  service: string;
  attempt: number;
  from_sha: string | null;
  to_sha: string;
  build_ms: number | null;
  drained_ok: boolean | null;
  health_ok: boolean | null;
  probe_ok: boolean | null;
  outcome: string;
  verified_at: Date | null;
  detail_json: Record<string, unknown>;
  recorded_at: Date;
}

class FakeFleetDb {
  releases: ReleaseRow[] = [];
  specs: SpecRow[] = [];
  receipts: ReceiptRow[] = [];
  migrations = new Set<string>(['V246__deploy_release_control_plane']);
  topology: Array<{ host: string; service: string; wave: number; unit_name: string | null }> = [];
  serviceEndpoints: Array<{ host: string; instance: string; unit: string; status: string }> = [];
  lastServiceSpecsSql: string = '';
  drain = { harness: 0, attempts: 0, activeLeases: 0, staleLeases: 0, failError: null as string | null };
  nextError: any = null;
  private tick = 0;

  private nextDate(): Date {
    this.tick += 1000;
    return new Date(1798500000000 + this.tick);
  }

  async connect() {
    return {
      query: (sql: string, values?: any[]) => this.query(sql, values),
      release: () => {},
    };
  }

  async query(sql: string, values: any[] = []): Promise<{ rows: any[]; rowCount?: number }> {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s === 'BEGIN' || s === 'COMMIT' || s === 'ROLLBACK') {
      return { rows: [], rowCount: 0 };
    }
    if (this.nextError) {
      const err = this.nextError;
      this.nextError = null;
      throw err;
    }

    // ── resolution.migration_ledger ──
    if (s.includes('FROM resolution.migration_ledger')) {
      const label = String(values[0]);
      return { rows: this.migrations.has(label) ? [{ '?column?': 1 }] : [] };
    }

    // ── drain-status tables ──
    if (s.includes('FROM nebula.harness_jobs')) {
      if (this.drain.failError) throw new Error(this.drain.failError);
      return { rows: [{ active_count: this.drain.harness }] };
    }
    if (s.includes('FROM execution.attempts')) {
      if (this.drain.failError) throw new Error(this.drain.failError);
      return { rows: [{ active_count: this.drain.attempts }] };
    }
    if (s.includes('FROM execution.leases')) {
      if (this.drain.failError) throw new Error(this.drain.failError);
      return {
        rows: [{ active_count: this.drain.activeLeases, stale_count: this.drain.staleLeases }],
      };
    }

    // ── deploy.v_fleet_release_status ──
    if (s.includes('FROM deploy.v_fleet_release_status')) {
      const active = [...this.releases].sort((a, b) => {
        const aRank = a.state === 'approved' || a.state === 'running' ? 0 : 1;
        const bRank = b.state === 'approved' || b.state === 'running' ? 0 : 1;
        if (aRank !== bRank) return aRank - bRank;
        return b.created_at.getTime() - a.created_at.getTime();
      })[0];
      if (!active) return { rows: [] };

      const hostFilter = values[0] ? String(values[0]) : null;
      const rows = this.topology
        .filter((t) => !hostFilter || t.host === hostFilter)
        .map((t) => {
          const passes = this.receipts
            .filter((r) => r.host === t.host && r.service === t.service && r.outcome === 'pass')
            .sort((a, b) => b.recorded_at.getTime() - a.recorded_at.getTime());
          const lp = passes[0];
          const relRecs = this.receipts
            .filter((r) => r.release_id === active.release_id && r.host === t.host && r.service === t.service)
            .sort((a, b) => b.attempt - a.attempt || b.recorded_at.getTime() - a.recorded_at.getTime());
          const lr = relRecs[0];
          const runningSha = lp?.to_sha ?? null;
          let status = 'drifted';
          if (runningSha === null) status = 'unverified';
          else if (active.state === 'draft' && runningSha !== active.merged_sha) status = 'merged_not_approved';
          else if (runningSha === active.desired_sha) status = 'current';
          else if (runningSha === active.merged_sha && active.merged_sha !== active.desired_sha) {
            status = 'merged_not_approved';
          }
          return {
            release_id: active.release_id,
            release_key: active.release_key,
            host: t.host,
            service: t.service,
            wave: t.wave,
            unit_name: t.unit_name,
            merged_sha: active.merged_sha,
            approved_desired_sha: active.desired_sha,
            running_sha: runningSha,
            release_state: active.state,
            verified_at: lp?.verified_at ?? null,
            status,
            latest_outcome: lr?.outcome ?? null,
          };
        });
      return { rows };
    }

    // ── deploy.releases ──
    if (s.startsWith('INSERT INTO deploy.releases')) {
      const hasExplicitState = s.includes("CASE WHEN $7 = 'approved'");
      const releaseKey = values[0];
      const idempKey = hasExplicitState ? values[10] : values[9];

      if (this.releases.some((r) => r.release_key === releaseKey)) {
        const err: any = new Error('duplicate release_key');
        err.code = '23505';
        err.detail = `Key (release_key)=(${releaseKey}) already exists.`;
        throw err;
      }
      if (idempKey && this.releases.some((r) => r.idempotency_key === idempKey)) {
        const err: any = new Error('duplicate idempotency_key');
        err.code = '23505';
        err.detail = `Key (idempotency_key)=(${idempKey}) already exists.`;
        throw err;
      }

      const now = this.nextDate();
      const row: ReleaseRow = hasExplicitState
        ? {
            release_id: randomUUID(),
            release_key: values[0],
            repository: values[1],
            branch: values[2],
            merged_sha: values[3],
            desired_sha: values[4],
            min_migration_label: values[5],
            ci_run_id: null,
            state: values[6],
            requested_by: values[7],
            approved_by: values[8],
            approved_at: values[6] === 'approved' ? now : null,
            reason: values[9],
            idempotency_key: values[10],
            rollback_of_release_id: values[11],
            wave_policy: JSON.parse(values[12]),
            halted_reason: null,
            created_at: now,
            updated_at: now,
          }
        : {
            release_id: randomUUID(),
            release_key: values[0],
            repository: values[1],
            branch: values[2],
            merged_sha: values[3],
            desired_sha: values[4],
            min_migration_label: values[5],
            ci_run_id: values[6],
            state: 'draft',
            requested_by: values[7],
            approved_by: null,
            approved_at: null,
            reason: values[8],
            idempotency_key: values[9],
            rollback_of_release_id: values[10],
            wave_policy: JSON.parse(values[11]),
            halted_reason: null,
            created_at: now,
            updated_at: now,
          };

      if (row.state === 'approved' || row.state === 'running') {
        if (this.releases.some((r) => r.state === 'approved' || r.state === 'running')) {
          const err: any = new Error('uq_releases_single_active violated');
          err.code = '23505';
          throw err;
        }
      }
      this.releases.push(row);
      return { rows: [row] };
    }

    if (s.includes('FROM deploy.releases WHERE idempotency_key = $1')) {
      const found = this.releases.find((r) => r.idempotency_key === values[0]);
      return { rows: found ? [found] : [] };
    }
    if (s.includes('FROM deploy.releases WHERE release_id = $1')) {
      const found = this.releases.find((r) => r.release_id === values[0]);
      return { rows: found ? [found] : [] };
    }
    if (s.includes("FROM deploy.releases WHERE state IN ('approved', 'running') AND release_id <> $1")) {
      const found = this.releases.find(
        (r) => (r.state === 'approved' || r.state === 'running') && r.release_id !== values[0],
      );
      return { rows: found ? [found] : [] };
    }
    if (s.includes("FROM deploy.releases WHERE release_id <> $1 AND state = 'succeeded'")) {
      const found = this.releases
        .filter((r) => r.release_id !== values[0] && r.state === 'succeeded')
        .sort((a, b) => b.created_at.getTime() - a.created_at.getTime())[0];
      return { rows: found ? [found] : [] };
    }
    if (s.includes("ORDER BY CASE WHEN state IN ('approved', 'running') THEN 0 ELSE 1 END")) {
      const sorted = [...this.releases].sort((a, b) => {
        const aRank = a.state === 'approved' || a.state === 'running' ? 0 : 1;
        const bRank = b.state === 'approved' || b.state === 'running' ? 0 : 1;
        if (aRank !== bRank) return aRank - bRank;
        return b.created_at.getTime() - a.created_at.getTime();
      });
      return { rows: sorted.slice(0, 1) };
    }
    if (s.startsWith('SELECT COUNT(*)::int AS total FROM deploy.releases')) {
      return { rows: [{ total: this.filterReleases(values[0], values[1]).length }] };
    }
    if (s.startsWith('SELECT * FROM deploy.releases')) {
      const filtered = this.filterReleases(values[0], values[1]).sort(
        (a, b) => b.created_at.getTime() - a.created_at.getTime(),
      );
      const limit = Number(values[2]);
      const offset = Number(values[3]);
      return { rows: filtered.slice(offset, offset + limit) };
    }
    if (s.startsWith("UPDATE deploy.releases SET state = 'approved'")) {
      const rel = this.releases.find((r) => r.release_id === values[0]);
      if (!rel) return { rows: [] };
      if (this.releases.some((r) => r.release_id !== rel.release_id && (r.state === 'approved' || r.state === 'running'))) {
        const err: any = new Error('uq_releases_single_active violated');
        err.code = '23505';
        throw err;
      }
      rel.state = 'approved';
      rel.approved_by = values[1];
      rel.approved_at = this.nextDate();
      if (values[2]) rel.min_migration_label = values[2];
      if (values[3]) rel.ci_run_id = values[3];
      rel.updated_at = this.nextDate();
      return { rows: [rel] };
    }
    if (s.startsWith("UPDATE deploy.releases SET state = 'halted'")) {
      const rel = this.releases.find((r) => r.release_id === values[0]);
      if (!rel) return { rows: [] };
      rel.state = 'halted';
      rel.halted_reason = values[1];
      rel.updated_at = this.nextDate();
      return { rows: [rel] };
    }
    if (s.startsWith("UPDATE deploy.releases SET state = 'running'")) {
      const rel = this.releases.find((r) => r.release_id === values[0] && r.state === 'approved');
      if (rel) {
        rel.state = 'running';
        rel.updated_at = this.nextDate();
      }
      return { rows: rel ? [rel] : [] };
    }

    // ── deploy.service_specs ──
    if (s.startsWith('INSERT INTO deploy.service_specs')) {
      const now = this.nextDate();
      const idx = this.specs.findIndex((sp) => sp.service_name === values[0]);
      const row: SpecRow = {
        service_name: values[0],
        enabled: values[1],
        build_command: values[2],
        unit_name: values[3],
        wave: values[4],
        dependencies: values[5],
        restart_policy: values[6],
        health_url: values[7],
        health_timeout_ms: values[8],
        health_retries: values[9],
        contract_probe: JSON.parse(values[10]),
        drain_metadata: JSON.parse(values[11]),
        metadata_json: JSON.parse(values[12]),
        created_at: idx >= 0 ? this.specs[idx].created_at : now,
        updated_at: now,
      };
      if (idx >= 0) this.specs[idx] = row;
      else this.specs.push(row);
      return { rows: [row] };
    }
    if (s.startsWith('UPDATE deploy.service_specs')) {
      const sp = this.specs.find((x) => x.service_name === values[0]);
      if (!sp) return { rows: [] };
      sp.enabled = values[1];
      sp.build_command = values[2];
      sp.unit_name = values[3];
      sp.wave = values[4];
      sp.dependencies = values[5];
      sp.restart_policy = values[6];
      sp.health_url = values[7];
      sp.health_timeout_ms = values[8];
      sp.health_retries = values[9];
      sp.contract_probe = JSON.parse(values[10]);
      sp.drain_metadata = JSON.parse(values[11]);
      sp.metadata_json = JSON.parse(values[12]);
      sp.updated_at = this.nextDate();
      return { rows: [sp] };
    }
    if (s.includes('FROM deploy.service_specs WHERE service_name = $1')) {
      const sp = this.specs.find((x) => x.service_name === values[0]);
      return { rows: sp ? [sp] : [] };
    }
    if (s.includes('FROM deploy.service_specs WHERE enabled IS TRUE')) {
      return {
        rows: this.specs
          .filter((x) => x.enabled)
          .sort((a, b) => a.wave - b.wave || a.service_name.localeCompare(b.service_name)),
      };
    }
    if (s.includes('FROM deploy.service_specs ss')) {
      this.lastServiceSpecsSql = s;
      const [serviceParam, waveParam, enabledParam, hostParam] = values;
      let rows = [...this.specs];
      if (serviceParam !== null) rows = rows.filter((x) => x.service_name === serviceParam);
      if (waveParam !== null) rows = rows.filter((x) => x.wave === Number(waveParam));
      if (enabledParam !== null) rows = rows.filter((x) => x.enabled === Boolean(enabledParam));
      if (hostParam !== null) {
        if (this.serviceEndpoints.length > 0) {
          rows = rows.filter((sp) =>
            this.serviceEndpoints.some(
              (ep) =>
                ep.host === hostParam &&
                ep.status !== 'RETIRED' &&
                (ep.instance === sp.service_name ||
                  ep.unit === sp.service_name ||
                  (sp.unit_name !== null &&
                    (ep.unit === sp.unit_name || ep.unit === sp.unit_name.replace(/\.service$/, '')))),
            ),
          );
        } else {
          const hostSvcs = new Set(this.topology.filter((t) => t.host === hostParam).map((t) => t.service));
          rows = rows.filter((x) => hostSvcs.has(x.service_name));
        }
      }
      rows.sort((a, b) => a.wave - b.wave || a.service_name.localeCompare(b.service_name));
      return { rows };
    }

    // ── deploy.receipts ──
    if (s.startsWith('INSERT INTO deploy.receipts')) {
      const exists = this.receipts.find(
        (r) =>
          r.release_id === values[0] &&
          r.host === values[1] &&
          r.service === values[2] &&
          r.attempt === values[3],
      );
      if (exists) return { rows: [] };
      const now = this.nextDate();
      const row: ReceiptRow = {
        receipt_id: randomUUID(),
        release_id: values[0],
        host: values[1],
        service: values[2],
        attempt: values[3],
        from_sha: values[4],
        to_sha: values[5],
        build_ms: values[6],
        drained_ok: values[7],
        health_ok: values[8],
        probe_ok: values[9],
        outcome: values[10],
        verified_at: values[11] ? new Date(values[11]) : null,
        detail_json: JSON.parse(values[12]),
        recorded_at: now,
      };
      this.receipts.push(row);
      return { rows: [row] };
    }
    if (s.includes('FROM deploy.receipts WHERE release_id = $1 AND host = $2 AND service = $3 AND attempt = $4')) {
      const found = this.receipts.find(
        (r) =>
          r.release_id === values[0] &&
          r.host === values[1] &&
          r.service === values[2] &&
          r.attempt === values[3],
      );
      return { rows: found ? [found] : [] };
    }
    if (s.includes("FROM deploy.receipts WHERE release_id <> $1 AND outcome = 'pass'")) {
      const found = this.receipts
        .filter((r) => r.release_id !== values[0] && r.outcome === 'pass')
        .sort((a, b) => b.recorded_at.getTime() - a.recorded_at.getTime())[0];
      return { rows: found ? [{ to_sha: found.to_sha }] : [] };
    }
    if (s.includes('FROM deploy.receipts WHERE release_id = $1')) {
      const hostFilter = values[1] ? String(values[1]) : null;
      const rows = this.receipts
        .filter((r) => r.release_id === values[0] && (!hostFilter || r.host === hostFilter))
        .sort((a, b) => b.recorded_at.getTime() - a.recorded_at.getTime());
      return { rows };
    }
    if (s.startsWith('SELECT COUNT(*)::int AS total FROM deploy.receipts r')) {
      return { rows: [{ total: this.filterReceipts(values).length }] };
    }
    if (s.startsWith('SELECT r.* FROM deploy.receipts r')) {
      const filtered = this.filterReceipts(values.slice(0, 7)).sort(
        (a, b) => b.recorded_at.getTime() - a.recorded_at.getTime(),
      );
      const limit = Number(values[7]);
      const offset = Number(values[8]);
      return { rows: filtered.slice(offset, offset + limit) };
    }

    throw new Error(`Unexpected SQL in FakeFleetDb: ${s}`);
  }

  private filterReleases(stateParam: unknown, shaParam: unknown): ReleaseRow[] {
    let rows = [...this.releases];
    if (stateParam) rows = rows.filter((r) => r.state === stateParam);
    if (shaParam) rows = rows.filter((r) => r.desired_sha === shaParam || r.merged_sha === shaParam);
    return rows;
  }

  private filterReceipts(params: any[]): ReceiptRow[] {
    const [releaseId, host, service, outcome, wave, since, until] = params;
    let rows = [...this.receipts];
    if (releaseId) rows = rows.filter((r) => r.release_id === releaseId);
    if (host) rows = rows.filter((r) => r.host === host);
    if (service) rows = rows.filter((r) => r.service === service);
    if (outcome) rows = rows.filter((r) => r.outcome === outcome);
    if (wave !== null && wave !== undefined) {
      const svcs = new Set(this.specs.filter((sp) => sp.wave === Number(wave)).map((sp) => sp.service_name));
      rows = rows.filter((r) => svcs.has(r.service));
    }
    if (since) rows = rows.filter((r) => r.recorded_at.toISOString() >= String(since));
    if (until) rows = rows.filter((r) => r.recorded_at.toISOString() <= String(until));
    return rows;
  }
}

let db: FakeFleetDb;
let server: Server;
let base: string;

beforeEach(async () => {
  db = new FakeFleetDb();
  const app = express();
  app.disable('x-powered-by');
  app.use(express.json());
  app.use('/api', createRoutes(db as never));
  server = await new Promise<Server>((resolve) => {
    const listening = app.listen(0, '127.0.0.1', () => resolve(listening));
  });
  const addr = server.address();
  if (!addr || typeof addr === 'string') throw new Error('Server failed to bind');
  base = `http://127.0.0.1:${addr.port}/api`;
});

afterEach(async () => {
  if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
});

async function reqJson(
  method: string,
  path: string,
  body?: unknown,
  headers: Record<string, string> = {},
) {
  const res = await fetch(`${base}${path}`, {
    method,
    headers: {
      ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      ...headers,
    },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
  return { status: res.status, headers: res.headers, body: (await res.json()) as any };
}

const SHA_A = 'aaaaaaa111111111111111111111111111111111';
const SHA_B = 'bbbbbbb222222222222222222222222222222222';
const SHA_C = 'ccccccc333333333333333333333333333333333';
const MISSING_UUID = '99999999-9999-4999-8999-999999999999';

describe('Fleet Release Control Plane (/api/fleet/*)', () => {
  it('creates releases with Idempotency-Key replay, validates inputs, and lists/filters releases', async () => {
    // Validation negatives
    expect((await reqJson('POST', '/fleet/releases', { source: { sha: 'not-hex!' } })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/releases', { mergedSha: SHA_A, minMigrationLabel: 'bad' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/releases', { mergedSha: SHA_A, wavePolicy: [] })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/releases', { mergedSha: SHA_A, rollbackOfReleaseId: 'not-uuid' })).status).toBe(400);

    const create1 = await reqJson(
      'POST',
      '/fleet/releases',
      {
        source: { repository: 'markpippins/nexus', branch: 'main', sha: SHA_A },
        releaseKey: 'main@aaaaaaa',
        minMigrationLabel: 'V246__deploy_release_control_plane',
        ciRunId: 'gh-run-100',
        requestedBy: 'devops',
      },
      { 'Idempotency-Key': 'idem-rel-1' },
    );
    expect(create1.status).toBe(201);
    expect(create1.body.state).toBe('draft');
    expect(create1.body.idempotentReplay).toBe(false);
    expect(create1.headers.get('ratelimit')).toMatch(/limit=\d+/);

    // Same Idempotency-Key + same SHA => idempotent 200 replay
    const replay = await reqJson(
      'POST',
      '/fleet/releases',
      { source: { repository: 'markpippins/nexus', branch: 'main', sha: SHA_A }, releaseKey: 'main@aaaaaaa' },
      { 'Idempotency-Key': 'idem-rel-1' },
    );
    expect(replay.status).toBe(200);
    expect(replay.body.id).toBe(create1.body.id);
    expect(replay.body.idempotentReplay).toBe(true);

    // Same Idempotency-Key + different SHA => 409 conflict
    const mismatch = await reqJson(
      'POST',
      '/fleet/releases',
      { source: { sha: SHA_B }, releaseKey: 'main@bbbbbbb' },
      { 'Idempotency-Key': 'idem-rel-1' },
    );
    expect(mismatch.status).toBe(409);
    expect(mismatch.body.error).toBe('conflict');

    // Duplicate release_key without idempotency key => 409 conflict
    const dupKey = await reqJson('POST', '/fleet/releases', { source: { sha: SHA_A }, releaseKey: 'main@aaaaaaa' });
    expect(dupKey.status).toBe(409);

    // Create second release + test GET /fleet/releases filters & pagination & validation
    await reqJson('POST', '/fleet/releases', { source: { sha: SHA_B } });
    expect((await reqJson('GET', '/fleet/releases?status=invalid')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/releases?sourceSha=xyz!')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/releases?limit=999')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/releases?offset=-1')).status).toBe(400);

    const listPage = await reqJson('GET', `/fleet/releases?state=draft&limit=1&offset=0`);
    expect(listPage.status).toBe(200);
    expect(listPage.body.total).toBe(2);
    expect(listPage.body.items).toHaveLength(1);
    expect(listPage.body.nextCursor).toBe('1');

    const bySha = await reqJson('GET', `/fleet/releases?sourceSha=${SHA_A}`);
    expect(bySha.status).toBe(200);
    expect(bySha.body.total).toBe(1);
    expect(bySha.body.items[0].id).toBe(create1.body.id);

    // GET /fleet/releases/:id detail, 400, 404
    expect((await reqJson('GET', '/fleet/releases/not-a-uuid')).status).toBe(400);
    expect((await reqJson('GET', `/fleet/releases/${MISSING_UUID}`)).status).toBe(404);
    const detail = await reqJson('GET', `/fleet/releases/${create1.body.id}`);
    expect(detail.status).toBe(200);
    expect(detail.body.id).toBe(create1.body.id);
    expect(detail.body.running.state).toBe('NOT_STARTED');
  });

  it('enforces promote Wave-0 migration gate, single active release, idempotency, and halt circuit breaker', async () => {
    // Input validation + 404
    expect((await reqJson('POST', '/fleet/releases/bad-id/promote', { approvedBy: 'devops' })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/promote`, {})).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/promote`, { approvedBy: 'devops', expectedSourceSha: 'bad!' })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/promote`, { approvedBy: 'devops', minMigrationLabel: 'bad' })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/promote`, { approvedBy: 'devops' })).status).toBe(404);

    // 1. Release requiring missing migration fails Wave-0 gate
    const relBadMig = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_A,
      desiredSha: SHA_A,
      releaseKey: 'main@bad-mig',
      minMigrationLabel: 'V999__not_applied_yet',
    });
    const gateFail = await reqJson('POST', `/fleet/releases/${relBadMig.body.id}/promote`, { approvedBy: 'devops' });
    expect(gateFail.status).toBe(409);
    expect(gateFail.body.error).toBe('gate_failed');

    // 2. Valid release: expectedSourceSha mismatch -> 409 gate_failed, dryRun -> 200, promote -> approved
    const rel1 = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_A,
      desiredSha: SHA_A,
      releaseKey: 'main@good-1',
      minMigrationLabel: 'V246__deploy_release_control_plane',
    });
    expect(
      (await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, { approvedBy: 'devops', expectedSourceSha: SHA_B })).status,
    ).toBe(409);

    const dry = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, {
      approvedBy: 'devops',
      expectedSourceSha: SHA_A,
      dryRun: true,
    });
    expect(dry.status).toBe(200);
    expect(dry.body.dryRun).toBe(true);
    expect(dry.body.eligible).toBe(true);

    const promoted = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, {
      approvedBy: 'devops',
      expectedSourceSha: SHA_A,
    });
    expect(promoted.status).toBe(200);
    expect(promoted.body.state).toBe('approved');

    // Idempotent promote on already-approved release
    const promotedAgain = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, { approvedBy: 'devops' });
    expect(promotedAgain.status).toBe(200);
    expect(promotedAgain.body.idempotentReplay).toBe(true);

    // 3. Second release cannot promote while first is active
    const rel2 = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_B,
      desiredSha: SHA_B,
      releaseKey: 'main@good-2',
    });
    const conflict = await reqJson('POST', `/fleet/releases/${rel2.body.id}/promote`, { approvedBy: 'devops' });
    expect(conflict.status).toBe(409);
    expect(conflict.body.error).toBe('conflict');

    // 4. Halt validation, 404, trip, idempotent halt replay, terminal rejection
    expect((await reqJson('POST', '/fleet/releases/bad-id/halt', { reason: 'x' })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${rel1.body.id}/halt`, {})).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/halt`, { reason: 'x' })).status).toBe(404);

    const halted = await reqJson('POST', `/fleet/releases/${rel1.body.id}/halt`, {
      reason: 'Wave 1 health probe regressed',
    });
    expect(halted.status).toBe(200);
    expect(halted.body.state).toBe('halted');

    const haltedAgain = await reqJson('POST', `/fleet/releases/${rel1.body.id}/halt`, { reason: 'again' });
    expect(haltedAgain.status).toBe(200);
    expect(haltedAgain.body.idempotentReplay).toBe(true);

    expect((await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, { approvedBy: 'devops' })).status).toBe(409);

    // Terminal release cannot be promoted or halted
    db.releases[0].state = 'succeeded';
    expect((await reqJson('POST', `/fleet/releases/${db.releases[0].release_id}/promote`, { approvedBy: 'devops' })).status).toBe(409);
    expect((await reqJson('POST', `/fleet/releases/${db.releases[0].release_id}/halt`, { reason: 'late' })).status).toBe(409);

    // rel2 can now promote
    expect((await reqJson('POST', `/fleet/releases/${rel2.body.id}/promote`, { approvedBy: 'devops' })).status).toBe(200);
  });

  it('manages service-specs via PUT, GET, PATCH (including all filters and validation branches)', async () => {
    // PUT validation negatives
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 9 })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, enabled: 'maybe' })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, dependencies: [123] })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, restartPolicy: 'explode' })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, healthTimeoutMs: 5 })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, healthRetries: 0 })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, contractProbe: [] })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, drainMetadata: [] })).status).toBe(400);
    expect((await reqJson('PUT', '/fleet/service-specs/s', { wave: 1, metadataJson: [] })).status).toBe(400);

    const putRes = await reqJson('PUT', '/fleet/service-specs/nebula-srv', {
      wave: 1,
      unitName: 'nebula-srv.service',
      buildCommand: 'npm ci && npm run build',
      dependencies: ['postgres'],
      restartPolicy: 'retry_once',
      healthUrl: 'http://127.0.0.1:3101/health',
      healthTimeoutMs: 10000,
      healthRetries: 3,
      contractProbe: { path: '/api/health', expectStatus: 200 },
    });
    expect(putRes.status).toBe(200);
    expect(putRes.body.serviceName).toBe('nebula-srv');

    // GET single + 404
    expect((await reqJson('GET', '/fleet/service-specs/nebula-srv')).status).toBe(200);
    expect((await reqJson('GET', '/fleet/service-specs/missing-srv')).status).toBe(404);

    // PATCH validation + 404 + full partial updates
    expect((await reqJson('PATCH', '/fleet/service-specs/missing-srv', { wave: 2 })).status).toBe(404);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { serviceName: 'other' })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { enabled: 'nope' })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { wave: 5 })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { dependencies: [''] })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { restartPolicy: 'bad' })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { healthTimeoutMs: 10 })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { healthRetries: 0 })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { contractProbe: 'bad' })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { drainMetadata: 'bad' })).status).toBe(400);
    expect((await reqJson('PATCH', '/fleet/service-specs/nebula-srv', { metadataJson: 'bad' })).status).toBe(400);

    const patched = await reqJson('PATCH', '/fleet/service-specs/nebula-srv', {
      wave: 2,
      enabled: true,
      buildCommand: 'npm run build',
      unitName: 'nebula-srv.service',
      healthUrl: 'http://127.0.0.1:3101/api/health',
      dependencies: ['postgres', 'redis'],
      restartPolicy: 'manual',
      healthTimeoutMs: 12000,
      healthRetries: 5,
      contractProbe: { path: '/health' },
      drainMetadata: { timeoutSeconds: 60 },
      metadataJson: { tier: 'core' },
    });
    expect(patched.status).toBe(200);
    expect(patched.body.wave).toBe(2);
    expect(patched.body.restartPolicy).toBe('manual');

    // GET list filters + validation
    db.topology = [{ host: 'titanium', service: 'nebula-srv', wave: 2, unit_name: 'nebula-srv.service' }];
    expect((await reqJson('GET', '/fleet/service-specs?wave=9')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/service-specs?enabled=nah')).status).toBe(400);
    const list = await reqJson('GET', '/fleet/service-specs?service=nebula-srv&wave=2&enabled=true&host=titanium');
    expect(list.status).toBe(200);
    expect(list.body.total).toBe(1);

    // V248 endpoint join: matches bare unit names (without .service) and excludes RETIRED rows
    expect(db.lastServiceSpecsSql).toContain("ep.status <> 'RETIRED'");
    expect(db.lastServiceSpecsSql).toContain('ep.unit = ss.service_name');
    expect(db.lastServiceSpecsSql).toContain("regexp_replace(ss.unit_name, '\\.service$', '')");

    await reqJson('PUT', '/fleet/service-specs/assembly-srv', { wave: 1, unitName: 'assembly-srv.service' });
    await reqJson('PUT', '/fleet/service-specs/retired-srv', { wave: 1, unitName: 'retired-srv.service' });
    db.serviceEndpoints = [
      { host: 'cesium', instance: 'primary', unit: 'assembly-srv', status: 'ACTIVE' },
      { host: 'cesium', instance: 'primary', unit: 'retired-srv', status: 'RETIRED' },
    ];
    const bareMatch = await reqJson('GET', '/fleet/service-specs?host=cesium');
    expect(bareMatch.status).toBe(200);
    expect(bareMatch.body.items.map((x: any) => x.serviceName)).toEqual(['assembly-srv']);
    db.serviceEndpoints = [];
  });

  it('appends single and batch receipts idempotently, filters receipts, and computes composite release-status', async () => {
    // Empty release-status when no releases exist
    const emptyStatus = await reqJson('GET', '/fleet/release-status?includeReceipts=true&includeServiceSpecs=true');
    expect(emptyStatus.status).toBe(200);
    expect(emptyStatus.body.release).toBeNull();
    expect(emptyStatus.body.merged.state).toBe('UNKNOWN');

    await reqJson('PUT', '/fleet/service-specs/nebula-srv', { wave: 1, unitName: 'nebula-srv.service' });
    await reqJson('PUT', '/fleet/service-specs/tackle-srv', { wave: 1, unitName: 'tackle-srv.service', dependencies: ['nebula-srv'] });
    db.topology = [
      { host: 'titanium', service: 'nebula-srv', wave: 1, unit_name: 'nebula-srv.service' },
      { host: 'titanium', service: 'tackle-srv', wave: 1, unit_name: 'tackle-srv.service' },
    ];

    const rel = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_A,
      desiredSha: SHA_A,
      releaseKey: 'main@wave1',
      ciRunId: 'ci-555',
    });

    // Receipt validation negatives + missing release
    expect((await reqJson('POST', '/fleet/receipts', { release_id: 'bad' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', attempt: 0 })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', services: [] })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', services: ['bad'] })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: 'bad' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, from_sha: 'bad', outcome: 'pass' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass', build_ms: -5 })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass', health_ok: 'weird' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass', probe_ok: 'weird' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass', drained_ok: 'weird' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass', verified_at: 'not-a-date' })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: rel.body.id, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass', detail_json: [] })).status).toBe(400);
    expect((await reqJson('POST', '/fleet/receipts', { release_id: MISSING_UUID, host: 'titanium', service: 'x', to_sha: SHA_A, outcome: 'pass' })).status).toBe(404);

    // Promote -> approved, then ingest batch receipts
    await reqJson('POST', `/fleet/releases/${rel.body.id}/promote`, { approvedBy: 'devops' });

    const batch = await reqJson('POST', '/fleet/receipts', {
      release_id: rel.body.id,
      host: 'titanium',
      attempt: 1,
      outcome: 'PASS',
      runnerVersion: 'sha256:abc',
      wave: 1,
      drain: { leases: 0, inferenceJobs: 0, cleared: true },
      services: [
        { service: 'nebula-srv', from_sha: SHA_B, to_sha: SHA_A, build_ms: 1200, build: 'PASS', restart: 'PASS', health: 'PASS', contract: 'PASS' },
        { service: 'tackle-srv', from_sha: SHA_B, to_sha: SHA_A, build_ms: 800, health_ok: true, probe_ok: true },
      ],
    });
    expect(batch.status).toBe(201);
    expect(batch.body.createdCount).toBe(2);

    // Replay same batch -> idempotent 200
    const batchReplay = await reqJson('POST', '/fleet/receipts', {
      release_id: rel.body.id,
      host: 'titanium',
      attempt: 1,
      outcome: 'pass',
      services: [
        { service: 'nebula-srv', to_sha: SHA_A },
        { service: 'tackle-srv', to_sha: SHA_A },
      ],
    });
    expect(batchReplay.status).toBe(200);
    expect(batchReplay.body.idempotentReplay).toBe(true);

    // GET /fleet/receipts filters & validation
    expect((await reqJson('GET', '/fleet/receipts?releaseId=bad')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/receipts?outcome=bad')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/receipts?wave=9')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/receipts?since=not-iso')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/receipts?until=not-iso')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/receipts?limit=9999')).status).toBe(400);
    expect((await reqJson('GET', '/fleet/receipts?offset=-1')).status).toBe(400);

    const filteredRecs = await reqJson(
      'GET',
      `/fleet/receipts?releaseId=${rel.body.id}&host=titanium&service=nebula-srv&outcome=pass&wave=1&since=2020-01-01T00:00:00Z&until=2099-01-01T00:00:00Z`,
    );
    expect(filteredRecs.status).toBe(200);
    expect(filteredRecs.body.total).toBe(1);

    // Composite release-status validation, 404, host filter, explicit releaseId
    expect((await reqJson('GET', '/fleet/release-status?releaseId=bad')).status).toBe(400);
    expect((await reqJson('GET', `/fleet/release-status?releaseId=${MISSING_UUID}`)).status).toBe(404);
    const statusOk = await reqJson('GET', `/fleet/release-status?releaseId=${rel.body.id}&hostId=titanium&includeReceipts=true&includeServiceSpecs=true`);
    expect(statusOk.status).toBe(200);
    expect(statusOk.body.release.state).toBe('running');
    expect(statusOk.body.running.state).toBe('RUNNING');
    expect(statusOk.body.waves[0].state).toBe('COMPLETE');

    // Failure receipt marks host failed and release-status FAILED
    const failRec = await reqJson('POST', '/fleet/receipts', {
      release_id: rel.body.id,
      host: 'iridium',
      service: 'nebula-srv',
      to_sha: SHA_A,
      outcome: 'health_failed',
      error: '503 on /health',
    });
    expect(failRec.status).toBe(201);
    const detailAfterFail = await reqJson('GET', `/fleet/releases/${rel.body.id}`);
    expect(detailAfterFail.body.running.failed).toBe(1);
    const statusAfterFail = await reqJson('GET', '/fleet/release-status');
    expect(statusAfterFail.body.running.state).toBe('FAILED');

    // Host receipts endpoint
    const hostRecs = await reqJson('GET', '/fleet/hosts/titanium/receipts');
    expect(hostRecs.status).toBe(200);
    expect(hostRecs.body.total).toBe(2);
  });

  it('handles rollback target resolution, auto-halt, idempotency, and error branches', async () => {
    expect((await reqJson('POST', '/fleet/releases/bad/rollback', {})).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/rollback`, { autoApprove: true })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/rollback`, { targetSha: 'bad' })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/rollback`, { targetReleaseId: 'bad' })).status).toBe(400);
    expect((await reqJson('POST', `/fleet/releases/${MISSING_UUID}/rollback`, {})).status).toBe(404);

    // No previous verified release or receipt -> 409 gate_failed
    const relOnly = await reqJson('POST', '/fleet/releases', { mergedSha: SHA_C, desiredSha: SHA_C, releaseKey: 'main@only' });
    const noTarget = await reqJson('POST', `/fleet/releases/${relOnly.body.id}/rollback`, {});
    expect(noTarget.status).toBe(409);
    expect(noTarget.body.error).toBe('gate_failed');

    // Missing explicit targetReleaseId -> 404
    expect((await reqJson('POST', `/fleet/releases/${relOnly.body.id}/rollback`, { targetReleaseId: MISSING_UUID })).status).toBe(404);

    // Prior passing receipt fallback (without a 'succeeded' release row)
    const relPrev = await reqJson('POST', '/fleet/releases', { mergedSha: SHA_A, desiredSha: SHA_A, releaseKey: 'main@prev' });
    await reqJson('POST', '/fleet/receipts', { release_id: relPrev.body.id, host: 'titanium', service: 'nebula-srv', to_sha: SHA_A, outcome: 'pass' });

    await reqJson('POST', `/fleet/releases/${relOnly.body.id}/promote`, { approvedBy: 'devops' });

    const rb = await reqJson(
      'POST',
      `/fleet/releases/${relOnly.body.id}/rollback`,
      { approvedBy: 'devops', autoApprove: true, reason: 'Regression' },
      { 'Idempotency-Key': 'idem-rb-1' },
    );
    expect(rb.status).toBe(201);
    expect(rb.body.desiredSha).toBe(SHA_A);
    expect(rb.body.state).toBe('approved');
    expect(rb.body.haltedSourceRelease.state).toBe('halted');

    // Idempotent replay + conflicting rollback target on same key
    const rbReplay = await reqJson(
      'POST',
      `/fleet/releases/${relOnly.body.id}/rollback`,
      { approvedBy: 'devops', autoApprove: true },
      { 'Idempotency-Key': 'idem-rb-1' },
    );
    expect(rbReplay.status).toBe(200);
    expect(rbReplay.body.idempotentReplay).toBe(true);

    const rbKeyConflict = await reqJson(
      'POST',
      `/fleet/releases/${relPrev.body.id}/rollback`,
      {},
      { 'Idempotency-Key': 'idem-rb-1' },
    );
    expect(rbKeyConflict.status).toBe(409);

    // Explicit targetSha rollback (draft)
    const rbExplicit = await reqJson('POST', `/fleet/releases/${rb.body.id}/rollback`, { targetSha: SHA_B });
    expect(rbExplicit.status).toBe(201);
    expect(rbExplicit.body.desiredSha).toBe(SHA_B);
    expect(rbExplicit.body.state).toBe('draft');
  });

  it('reports drain-status accurately and handles internal DB errors gracefully', async () => {
    const clean = await reqJson('GET', '/fleet/drain-status');
    expect(clean.status).toBe(200);
    expect(clean.body.safeToDrain).toBe(true);

    db.drain = { harness: 2, attempts: 1, activeLeases: 1, staleLeases: 1, failError: null };
    const blocked = await reqJson('GET', '/fleet/drain-status');
    expect(blocked.status).toBe(200);
    expect(blocked.body.safeToDrain).toBe(false);
    expect(blocked.body.totalBlockers).toBe(5);
    expect(blocked.body.blockers).toHaveLength(4);

    db.drain.failError = 'connection refused';
    const errRes = await reqJson('GET', '/fleet/drain-status');
    expect(errRes.status).toBe(503);
    expect(errRes.body.safeToDrain).toBe(false);

    // Verify 500 error handling on DB failure
    db.nextError = new Error('transient pg failure');
    expect((await reqJson('GET', '/fleet/releases')).status).toBe(500);
    db.nextError = new Error('transient pg failure');
    expect((await reqJson('GET', '/fleet/service-specs')).status).toBe(500);
    db.nextError = new Error('transient pg failure');
    expect((await reqJson('GET', '/fleet/receipts')).status).toBe(500);
    db.nextError = new Error('transient pg failure');
    expect((await reqJson('GET', '/fleet/release-status')).status).toBe(500);
  });
});
