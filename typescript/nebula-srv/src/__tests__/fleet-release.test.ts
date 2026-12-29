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
  drain = { harness: 0, attempts: 0, activeLeases: 0, staleLeases: 0, failError: null as string | null };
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

      const hostFilter = s.includes('WHERE host = $1') ? String(values[0]) : null;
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
      const filtered = this.filterReleases(s, values);
      return { rows: [{ total: filtered.length }] };
    }
    if (s.startsWith('SELECT * FROM deploy.releases')) {
      const limit = Number(values[values.length - 2]);
      const offset = Number(values[values.length - 1]);
      const filtered = this.filterReleases(s, values.slice(0, -2)).sort(
        (a, b) => b.created_at.getTime() - a.created_at.getTime(),
      );
      return { rows: filtered.slice(offset, offset + limit) };
    }
    if (s.startsWith('UPDATE deploy.releases SET state = \'approved\'')) {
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
    if (s.startsWith('UPDATE deploy.releases SET state = \'halted\'')) {
      const rel = this.releases.find((r) => r.release_id === values[0]);
      if (!rel) return { rows: [] };
      rel.state = 'halted';
      rel.halted_reason = values[1];
      rel.updated_at = this.nextDate();
      return { rows: [rel] };
    }
    if (s.startsWith('UPDATE deploy.releases SET state = \'running\'')) {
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
      let rows = [...this.specs];
      let idx = 0;
      if (s.includes('ss.service_name = $')) {
        const v = values[idx++];
        rows = rows.filter((x) => x.service_name === v);
      }
      if (s.includes('ss.wave = $')) {
        const v = Number(values[idx++]);
        rows = rows.filter((x) => x.wave === v);
      }
      if (s.includes('ss.enabled = $')) {
        const v = Boolean(values[idx++]);
        rows = rows.filter((x) => x.enabled === v);
      }
      if (s.includes('FROM terrain.service_endpoints')) {
        const host = String(values[idx++]);
        const hostSvcs = new Set(this.topology.filter((t) => t.host === host).map((t) => t.service));
        rows = rows.filter((x) => hostSvcs.has(x.service_name));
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
      const hostFilter = s.includes('AND host = $2') ? String(values[1]) : null;
      const rows = this.receipts
        .filter((r) => r.release_id === values[0] && (!hostFilter || r.host === hostFilter))
        .sort((a, b) => b.recorded_at.getTime() - a.recorded_at.getTime());
      return { rows };
    }
    if (s.startsWith('SELECT COUNT(*)::int AS total FROM deploy.receipts r')) {
      return { rows: [{ total: this.filterReceipts(s, values).length }] };
    }
    if (s.startsWith('SELECT r.* FROM deploy.receipts r')) {
      const limit = Number(values[values.length - 2]);
      const offset = Number(values[values.length - 1]);
      const filtered = this.filterReceipts(s, values.slice(0, -2)).sort(
        (a, b) => b.recorded_at.getTime() - a.recorded_at.getTime(),
      );
      return { rows: filtered.slice(offset, offset + limit) };
    }

    throw new Error(`Unexpected SQL in FakeFleetDb: ${s}`);
  }

  private filterReleases(s: string, params: any[]): ReleaseRow[] {
    let rows = [...this.releases];
    let idx = 0;
    if (s.includes('state = $')) {
      const st = params[idx++];
      rows = rows.filter((r) => r.state === st);
    }
    if (s.includes('desired_sha = $')) {
      const sha = params[idx++];
      rows = rows.filter((r) => r.desired_sha === sha || r.merged_sha === sha);
    }
    return rows;
  }

  private filterReceipts(s: string, params: any[]): ReceiptRow[] {
    let rows = [...this.receipts];
    let idx = 0;
    if (s.includes('r.release_id = $')) {
      const v = params[idx++];
      rows = rows.filter((r) => r.release_id === v);
    }
    if (s.includes('r.host = $')) {
      const v = params[idx++];
      rows = rows.filter((r) => r.host === v);
    }
    if (s.includes('r.service = $')) {
      const v = params[idx++];
      rows = rows.filter((r) => r.service === v);
    }
    if (s.includes('r.outcome = $')) {
      const v = params[idx++];
      rows = rows.filter((r) => r.outcome === v);
    }
    if (s.includes('ss.wave = $')) {
      const w = Number(params[idx++]);
      const svcs = new Set(this.specs.filter((sp) => sp.wave === w).map((sp) => sp.service_name));
      rows = rows.filter((r) => svcs.has(r.service));
    }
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

describe('Fleet Release Control Plane (/api/fleet/*)', () => {
  it('creates releases with Idempotency-Key replay and rejects SHA mismatch on same key', async () => {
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
      {
        source: { repository: 'markpippins/nexus', branch: 'main', sha: SHA_A },
        releaseKey: 'main@aaaaaaa',
      },
      { 'Idempotency-Key': 'idem-rel-1' },
    );
    expect(replay.status).toBe(200);
    expect(replay.body.id).toBe(create1.body.id);
    expect(replay.body.idempotentReplay).toBe(true);

    // Same Idempotency-Key + different SHA => 409 conflict
    const mismatch = await reqJson(
      'POST',
      '/fleet/releases',
      {
        source: { sha: SHA_B },
        releaseKey: 'main@bbbbbbb',
      },
      { 'Idempotency-Key': 'idem-rel-1' },
    );
    expect(mismatch.status).toBe(409);
    expect(mismatch.body.error).toBe('conflict');
  });

  it('enforces promote Wave-0 migration gate, single active release, idempotency, and halt circuit breaker', async () => {
    // 1. Release requiring missing migration fails Wave-0 gate
    const relBadMig = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_A,
      desiredSha: SHA_A,
      releaseKey: 'main@bad-mig',
      minMigrationLabel: 'V999__not_applied_yet',
    });
    expect(relBadMig.status).toBe(201);

    const gateFail = await reqJson('POST', `/fleet/releases/${relBadMig.body.id}/promote`, {
      approvedBy: 'devops',
    });
    expect(gateFail.status).toBe(409);
    expect(gateFail.body.error).toBe('gate_failed');
    expect(gateFail.body.message).toContain('V999__not_applied_yet');

    // 2. Valid release passes dryRun and promotes draft -> approved
    const rel1 = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_A,
      desiredSha: SHA_A,
      releaseKey: 'main@good-1',
      minMigrationLabel: 'V246__deploy_release_control_plane',
    });
    const dry = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, {
      approvedBy: 'devops',
      expectedSourceSha: SHA_A,
      dryRun: true,
    });
    expect(dry.status).toBe(200);
    expect(dry.body.dryRun).toBe(true);
    expect(dry.body.eligible).toBe(true);
    expect(dry.body.release.state).toBe('draft');

    const promoted = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, {
      approvedBy: 'devops',
      expectedSourceSha: SHA_A,
    });
    expect(promoted.status).toBe(200);
    expect(promoted.body.state).toBe('approved');
    expect(promoted.body.approvedBy).toBe('devops');

    // Idempotent promote on already-approved release
    const promotedAgain = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, {
      approvedBy: 'devops',
    });
    expect(promotedAgain.status).toBe(200);
    expect(promotedAgain.body.idempotentReplay).toBe(true);

    // 3. Second release cannot promote while first is active (single active invariant)
    const rel2 = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_B,
      desiredSha: SHA_B,
      releaseKey: 'main@good-2',
    });
    const conflict = await reqJson('POST', `/fleet/releases/${rel2.body.id}/promote`, {
      approvedBy: 'devops',
    });
    expect(conflict.status).toBe(409);
    expect(conflict.body.error).toBe('conflict');

    // 4. Halt requires non-empty reason, trips breaker, prevents re-promote
    const badHalt = await reqJson('POST', `/fleet/releases/${rel1.body.id}/halt`, {});
    expect(badHalt.status).toBe(400);

    const halted = await reqJson('POST', `/fleet/releases/${rel1.body.id}/halt`, {
      reason: 'Wave 1 health probe regressed',
    });
    expect(halted.status).toBe(200);
    expect(halted.body.state).toBe('halted');
    expect(halted.body.halt.active).toBe(true);

    const promoteHalted = await reqJson('POST', `/fleet/releases/${rel1.body.id}/promote`, {
      approvedBy: 'devops',
    });
    expect(promoteHalted.status).toBe(409);
    expect(promoteHalted.body.error).toBe('halted');

    // Now rel2 CAN promote because rel1 is halted
    const promoted2 = await reqJson('POST', `/fleet/releases/${rel2.body.id}/promote`, {
      approvedBy: 'devops',
    });
    expect(promoted2.status).toBe(200);
    expect(promoted2.body.state).toBe('approved');
  });

  it('manages service-specs via PUT, GET, PATCH (preserving immutable name) without host column', async () => {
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
    expect(putRes.body.wave).toBe(1);
    expect(putRes.body.restartPolicy).toBe('retry_once');

    // Invalid wave rejected
    const badWave = await reqJson('PUT', '/fleet/service-specs/bad-svc', { wave: 9 });
    expect(badWave.status).toBe(400);

    // PATCH rejects renaming service_name
    const badRename = await reqJson('PATCH', '/fleet/service-specs/nebula-srv', {
      serviceName: 'other-srv',
    });
    expect(badRename.status).toBe(400);

    // Valid partial PATCH preserves untouched fields
    const patched = await reqJson('PATCH', '/fleet/service-specs/nebula-srv', {
      healthRetries: 5,
      enabled: true,
    });
    expect(patched.status).toBe(200);
    expect(patched.body.healthRetries).toBe(5);
    expect(patched.body.unitName).toBe('nebula-srv.service');

    const list = await reqJson('GET', '/fleet/service-specs?wave=1&enabled=true');
    expect(list.status).toBe(200);
    expect(list.body.total).toBe(1);
    expect(list.body.items[0].serviceName).toBe('nebula-srv');
  });

  it('appends single and batch receipts idempotently, advances approved->running, and builds composite release-status', async () => {
    await reqJson('PUT', '/fleet/service-specs/nebula-srv', {
      wave: 1,
      unitName: 'nebula-srv.service',
      dependencies: [],
    });
    await reqJson('PUT', '/fleet/service-specs/tackle-srv', {
      wave: 1,
      unitName: 'tackle-srv.service',
      dependencies: ['nebula-srv'],
    });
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

    // Before approval: release-status separates merged vs approved vs running
    const beforeApprove = await reqJson('GET', '/fleet/release-status');
    expect(beforeApprove.status).toBe(200);
    expect(beforeApprove.body.merged.state).toBe('VERIFIED');
    expect(beforeApprove.body.approved.state).toBe('PENDING');
    expect(beforeApprove.body.running.state).toBe('NOT_STARTED');
    expect(beforeApprove.body.actions.canPromote).toBe(true);

    // Promote -> approved (still NOT_STARTED until receipts arrive)
    await reqJson('POST', `/fleet/releases/${rel.body.id}/promote`, { approvedBy: 'devops' });
    const afterApprove = await reqJson('GET', '/fleet/release-status');
    expect(afterApprove.body.approved.state).toBe('APPROVED');
    expect(afterApprove.body.running.state).toBe('NOT_STARTED');

    // Batch receipt fan-out atomically into per-(release_id, host, service, attempt) rows
    const batch = await reqJson('POST', '/fleet/receipts', {
      release_id: rel.body.id,
      host: 'titanium',
      attempt: 1,
      outcome: 'PASS',
      drain: { leases: 0, inferenceJobs: 0, cleared: true },
      services: [
        { service: 'nebula-srv', from_sha: SHA_B, to_sha: SHA_A, build_ms: 1200, health_ok: true, probe_ok: true },
        { service: 'tackle-srv', from_sha: SHA_B, to_sha: SHA_A, build_ms: 800, health_ok: true, probe_ok: true },
      ],
    });
    expect(batch.status).toBe(201);
    expect(batch.body.createdCount).toBe(2);
    expect(batch.body.replayedCount).toBe(0);
    expect(batch.body.receipts).toHaveLength(2);

    // Replay same batch -> idempotent 200, 0 created, 2 replayed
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
    expect(batchReplay.body.createdCount).toBe(0);
    expect(batchReplay.body.replayedCount).toBe(2);

    // Release transitioned approved -> running and composite status is RUNNING
    const afterReceipts = await reqJson('GET', '/fleet/release-status?includeReceipts=true&includeServiceSpecs=true');
    expect(afterReceipts.status).toBe(200);
    expect(afterReceipts.body.release.state).toBe('running');
    expect(afterReceipts.body.running.state).toBe('RUNNING');
    expect(afterReceipts.body.running.healthyHosts).toBe(1);
    expect(afterReceipts.body.waves[0].state).toBe('COMPLETE');
    expect(afterReceipts.body.receipts).toHaveLength(2);
    expect(afterReceipts.body.serviceSpecs).toHaveLength(2);

    // Host receipts endpoint
    const hostRecs = await reqJson('GET', '/fleet/hosts/titanium/receipts');
    expect(hostRecs.status).toBe(200);
    expect(hostRecs.body.host).toBe('titanium');
    expect(hostRecs.body.total).toBe(2);
  });

  it('creates an inverse rollback release targeting the previous verified SHA and halts the bad active release', async () => {
    // Seed a prior passing receipt for SHA_A
    const relOld = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_A,
      desiredSha: SHA_A,
      releaseKey: 'main@old-good',
    });
    await reqJson('POST', `/fleet/releases/${relOld.body.id}/promote`, { approvedBy: 'devops' });
    await reqJson('POST', '/fleet/receipts', {
      release_id: relOld.body.id,
      host: 'titanium',
      service: 'nebula-srv',
      to_sha: SHA_A,
      outcome: 'pass',
    });
    // Mark relOld succeeded directly in fake DB to simulate completed release
    db.releases[0].state = 'succeeded';

    // New bad release promoted
    const relBad = await reqJson('POST', '/fleet/releases', {
      mergedSha: SHA_C,
      desiredSha: SHA_C,
      releaseKey: 'main@bad-new',
    });
    await reqJson('POST', `/fleet/releases/${relBad.body.id}/promote`, { approvedBy: 'devops' });

    // Rollback auto-halts relBad and creates inverse release pointing to SHA_A
    const rb = await reqJson(
      'POST',
      `/fleet/releases/${relBad.body.id}/rollback`,
      { approvedBy: 'devops', autoApprove: true, reason: 'Regression on wave 1' },
      { 'Idempotency-Key': 'idem-rb-1' },
    );
    expect(rb.status).toBe(201);
    expect(rb.body.desiredSha).toBe(SHA_A);
    expect(rb.body.rollbackOfReleaseId).toBe(relBad.body.id);
    expect(rb.body.state).toBe('approved');
    expect(rb.body.haltedSourceRelease.state).toBe('halted');

    // Idempotent replay on rollback
    const rbReplay = await reqJson(
      'POST',
      `/fleet/releases/${relBad.body.id}/rollback`,
      { approvedBy: 'devops', autoApprove: true },
      { 'Idempotency-Key': 'idem-rb-1' },
    );
    expect(rbReplay.status).toBe(200);
    expect(rbReplay.body.id).toBe(rb.body.id);
    expect(rbReplay.body.idempotentReplay).toBe(true);
  });

  it('reports drain-status accurately for safe, blocked, stale-lease, and fail-closed DB error states', async () => {
    // 1. All clear
    const clean = await reqJson('GET', '/fleet/drain-status');
    expect(clean.status).toBe(200);
    expect(clean.body.safeToDrain).toBe(true);
    expect(clean.body.totalBlockers).toBe(0);
    expect(clean.body.sources).toEqual({
      harnessJobs: 'nebula.harness_jobs',
      executionAttempts: 'execution.attempts',
      executionLeases: 'execution.leases',
    });

    // 2. Active harness job + stale lease blocks drain
    db.drain = { harness: 2, attempts: 1, activeLeases: 1, staleLeases: 1, failError: null };
    const blocked = await reqJson('GET', '/fleet/drain-status');
    expect(blocked.status).toBe(200);
    expect(blocked.body.safeToDrain).toBe(false);
    expect(blocked.body.activeHarnessJobs).toBe(2);
    expect(blocked.body.activeAttempts).toBe(1);
    expect(blocked.body.activeLeases).toBe(1);
    expect(blocked.body.staleLeases).toBe(1);
    expect(blocked.body.totalBlockers).toBe(5);
    expect(blocked.body.blockers).toHaveLength(4);

    // 3. DB failure fails closed (503, safeToDrain: false)
    db.drain.failError = 'connection refused';
    const errRes = await reqJson('GET', '/fleet/drain-status');
    expect(errRes.status).toBe(503);
    expect(errRes.body.error).toBe('service_unavailable');
    expect(errRes.body.safeToDrain).toBe(false);
  });
});
