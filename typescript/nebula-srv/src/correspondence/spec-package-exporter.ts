/**
 * Deterministic As-Of Offline Specification Package Exporter (Plan #8261701, NC-06 Phase 1).
 *
 * Exports byte-identical signed `.nexus-pkg.json` bundles from a pluggable `SpecExportSource`
 * (PostgreSQL adapter querying `nebula.architect_specs_history` + `peb.decisions` at half-open
 * UTC `asOfCutoff`, or hermetic in-memory adapter for offline testing).
 *
 * Fails closed with `403 EXPORT_POLICY_DENIED` (zero bytes written) if the peer is missing,
 * revoked, expired, or does not have `exportPolicy === 'allow_offline_package'`.
 */

import * as fs from 'fs';
import * as path from 'path';
import { canonicalJson, sha256Hex } from './correspondence-service';
import {
  computeSpecPackageDigest,
  type ClassificationLevel,
  type PackageManifestItem,
  type PeerBinding,
  type PeerDiscoveryRegistry,
  type SpecExchangePackage,
} from './protocol-service';
import {
  signPackageBundle,
  type SignedPackageBundle,
  type SigningCredentials,
} from './peer-auth';

const CLASSIFICATION_RANK: Record<ClassificationLevel, number> = {
  public: 0,
  internal: 1,
  restricted: 2,
  confidential: 3,
};

export interface SpecExportRecord {
  stableId: string;
  title: string;
  revision: number;
  classification: ClassificationLevel;
  artifactNamespace: string;
  content: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  governingDecisionIds?: string[];
  validFrom: string;
  validUntil: string;
  recordedOnDt: string;
  recordedUntilDt: string;
}

export interface DecisionExportRecord {
  stableId: string;
  adrNumber?: string;
  title: string;
  status: string;
  classification?: ClassificationLevel;
  artifactNamespace?: string;
  summary: Record<string, unknown>;
  affectedKeys?: string[];
  authorId: string;
  createdAt: string;
}

export interface SpecExportSource {
  fetchSpecsAsOf(specIds: string[], asOfCutoff: string): Promise<SpecExportRecord[]>;
  fetchDecisionsAsOf(decisionIds: string[], asOfCutoff: string): Promise<DecisionExportRecord[]>;
}

/**
 * Minimal pg.Pool / pg.Client query interface so PostgresSpecExportSource works without
 * coupling to a live database in unit tests.
 */
export interface PgQueryable {
  query<T extends Record<string, unknown> = Record<string, unknown>>(
    sql: string,
    params?: unknown[],
  ): Promise<{ rows: T[] }>;
}

/**
 * Hermetic in-memory SpecExportSource with exact half-open UTC [from, until) as-of filtering.
 */
export class InMemorySpecExportSource implements SpecExportSource {
  private readonly specs: SpecExportRecord[];
  private readonly decisions: DecisionExportRecord[];

  constructor(specs: SpecExportRecord[] = [], decisions: DecisionExportRecord[] = []) {
    this.specs = specs.map((s) => ({ ...s }));
    this.decisions = decisions.map((d) => ({ ...d }));
  }

  async fetchSpecsAsOf(specIds: string[], asOfCutoff: string): Promise<SpecExportRecord[]> {
    const cutoffMs = Date.parse(asOfCutoff);
    if (Number.isNaN(cutoffMs)) {
      throw new Error(`Invalid asOfCutoff timestamp: ${asOfCutoff}`);
    }
    const wanted = new Set(specIds);
    return this.specs
      .filter((s) => {
        if (!wanted.has(s.stableId)) return false;
        const vf = Date.parse(s.validFrom);
        const vu = Date.parse(s.validUntil);
        const rf = Date.parse(s.recordedOnDt);
        const ru = Date.parse(s.recordedUntilDt);
        return cutoffMs >= vf && cutoffMs < vu && cutoffMs >= rf && cutoffMs < ru;
      })
      .sort((a, b) => a.stableId.localeCompare(b.stableId) || a.revision - b.revision);
  }

  async fetchDecisionsAsOf(decisionIds: string[], asOfCutoff: string): Promise<DecisionExportRecord[]> {
    const cutoffMs = Date.parse(asOfCutoff);
    if (Number.isNaN(cutoffMs)) {
      throw new Error(`Invalid asOfCutoff timestamp: ${asOfCutoff}`);
    }
    const wanted = new Set(decisionIds);
    return this.decisions
      .filter((d) => wanted.has(d.stableId) && Date.parse(d.createdAt) <= cutoffMs)
      .sort((a, b) => a.stableId.localeCompare(b.stableId));
  }
}

interface ArchitectSpecHistoryRow extends Record<string, unknown> {
  id: string;
  title: string;
  content: Record<string, unknown> | null;
  metadata: Record<string, unknown> | null;
  valid_from: string | Date;
  valid_until: string | Date;
  recorded_on_dt: string | Date;
  recorded_until_dt: string | Date;
}

interface PebDecisionRow extends Record<string, unknown> {
  id: string;
  adr_number: string | null;
  title: string;
  status: string;
  summary: Record<string, unknown> | null;
  affected_keys: string[] | null;
  author_id: string;
  created_at: string | Date;
}

function toIso(v: string | Date): string {
  return v instanceof Date ? v.toISOString() : new Date(v).toISOString();
}

/**
 * PostgreSQL SpecExportSource querying `nebula.architect_specs_history` at half-open UTC
 * `asOfCutoff` plus linked `peb.decisions`.
 */
export class PostgresSpecExportSource implements SpecExportSource {
  constructor(private readonly db: PgQueryable) {}

  async fetchSpecsAsOf(specIds: string[], asOfCutoff: string): Promise<SpecExportRecord[]> {
    if (specIds.length === 0) return [];
    const sql = `
      SELECT id::text, title, content, metadata, valid_from, valid_until, recorded_on_dt, recorded_until_dt
      FROM nebula.architect_specs_history
      WHERE ($1::timestamptz >= recorded_on_dt AND $1::timestamptz < recorded_until_dt)
        AND ($1::timestamptz >= valid_from AND $1::timestamptz < valid_until)
        AND (id::text = ANY($2::text[]) OR metadata->>'stableId' = ANY($2::text[]) OR metadata->>'key' = ANY($2::text[]))
      ORDER BY COALESCE(metadata->>'stableId', metadata->>'key', id::text) ASC, id ASC
    `;
    const res = await this.db.query<ArchitectSpecHistoryRow>(sql, [asOfCutoff, specIds]);
    return res.rows.map((row) => {
      const meta = row.metadata ?? {};
      const stableId =
        typeof meta.stableId === 'string'
          ? meta.stableId
          : typeof meta.key === 'string'
            ? meta.key
            : row.id;
      const revision = typeof meta.revision === 'number' ? meta.revision : 1;
      const classification = (
        typeof meta.classification === 'string' && meta.classification in CLASSIFICATION_RANK
          ? meta.classification
          : 'internal'
      ) as ClassificationLevel;
      const artifactNamespace =
        typeof meta.artifactNamespace === 'string' ? meta.artifactNamespace : 'specifications';
      const governingDecisionIds = Array.isArray(meta.governingDecisionIds)
        ? meta.governingDecisionIds.map(String)
        : [];

      return {
        stableId,
        title: row.title,
        revision,
        classification,
        artifactNamespace,
        content: row.content ?? {},
        metadata: meta,
        governingDecisionIds,
        validFrom: toIso(row.valid_from),
        validUntil: toIso(row.valid_until),
        recordedOnDt: toIso(row.recorded_on_dt),
        recordedUntilDt: toIso(row.recorded_until_dt),
      };
    });
  }

  async fetchDecisionsAsOf(decisionIds: string[], asOfCutoff: string): Promise<DecisionExportRecord[]> {
    if (decisionIds.length === 0) return [];
    const sql = `
      SELECT id::text, adr_number, title, status, summary, affected_keys, author_id, created_at
      FROM peb.decisions
      WHERE created_at <= $1::timestamptz
        AND id::text = ANY($2::text[])
      ORDER BY id::text ASC
    `;
    const res = await this.db.query<PebDecisionRow>(sql, [asOfCutoff, decisionIds]);
    return res.rows.map((row) => ({
      stableId: row.id,
      adrNumber: row.adr_number ?? undefined,
      title: row.title,
      status: row.status,
      classification: 'internal',
      artifactNamespace: 'decisions',
      summary: row.summary ?? {},
      affectedKeys: row.affected_keys ?? [],
      authorId: row.author_id,
      createdAt: toIso(row.created_at),
    }));
  }
}

export interface ExportPackageOutcome {
  ok: boolean;
  status: number;
  code?: string;
  error?: string;
  package?: SpecExchangePackage;
}

export interface ExportSignedBundleOutcome {
  ok: boolean;
  status: number;
  code?: string;
  error?: string;
  bundle?: SignedPackageBundle;
  serialized?: string;
  bytesWritten: number;
}

function projectFields(
  record: Record<string, unknown>,
  approvedFields: string[] | undefined,
): Record<string, unknown> {
  if (!approvedFields || approvedFields.length === 0) {
    return {};
  }
  const out: Record<string, unknown> = {};
  for (const field of [...new Set(approvedFields)].sort()) {
    if (field in record && record[field] !== undefined) {
      out[field] = record[field];
    }
  }
  return out;
}

function authorizeOfflineExport(
  binding: PeerBinding | undefined,
  nowIso: string,
): { ok: true; binding: PeerBinding } | { ok: false; status: number; code: string; error: string } {
  const nowMs = Date.parse(nowIso);
  if (
    !binding ||
    binding.revoked ||
    Number.isNaN(nowMs) ||
    nowMs < Date.parse(binding.validFrom) ||
    nowMs >= Date.parse(binding.validUntil) ||
    binding.exportPolicy !== 'allow_offline_package'
  ) {
    return {
      ok: false,
      status: 403,
      code: 'EXPORT_POLICY_DENIED',
      error: 'Offline specification package export denied by peer policy',
    };
  }
  return { ok: true, binding };
}

export class SpecPackageExporter {
  private readonly sourceInstance: string;
  private readonly source: SpecExportSource;
  private readonly peerRegistry: PeerDiscoveryRegistry;

  constructor(opts: {
    sourceInstance: string;
    source: SpecExportSource;
    peerRegistry: PeerDiscoveryRegistry;
  }) {
    this.sourceInstance = opts.sourceInstance;
    this.source = opts.source;
    this.peerRegistry = opts.peerRegistry;
  }

  /**
   * Export a deterministic, policy-filtered SpecExchangePackage as of `asOfCutoff`.
   */
  async exportPackage(params: {
    specIds: string[];
    asOfCutoff: string;
    peerId: string;
    packageId?: string;
    nowIso?: string;
  }): Promise<ExportPackageOutcome> {
    const nowIso = params.nowIso ?? params.asOfCutoff;
    const auth = authorizeOfflineExport(this.peerRegistry.getBinding(params.peerId), nowIso);
    if (!auth.ok) {
      return auth;
    }
    const binding = auth.binding;

    const sortedSpecIds = [...new Set(params.specIds)].sort();
    const specs = await this.source.fetchSpecsAsOf(sortedSpecIds, params.asOfCutoff);

    const specApprovedFields = binding.approvedFields['specification.read'];
    const decisionApprovedFields =
      binding.approvedFields['decision.read'] ?? ['stableId', 'adrNumber', 'title', 'status', 'summary', 'authorId', 'createdAt'];

    const items: PackageManifestItem[] = [];
    const referencedDecisionIds = new Set<string>();

    for (const spec of specs) {
      if (CLASSIFICATION_RANK[spec.classification] > CLASSIFICATION_RANK[binding.classificationCeiling]) {
        continue;
      }
      if (!binding.artifactNamespaces.includes(spec.artifactNamespace)) {
        continue;
      }

      const fullSpecPayload: Record<string, unknown> = {
        key: spec.stableId,
        stableId: spec.stableId,
        title: spec.title,
        revision: spec.revision,
        classification: spec.classification,
        artifactNamespace: spec.artifactNamespace,
        content: spec.content,
        governingDecisionIds: [...new Set(spec.governingDecisionIds ?? [])].sort(),
        validFrom: spec.validFrom,
        validUntil: spec.validUntil,
      };
      const projectedPayload = projectFields(fullSpecPayload, specApprovedFields);
      if (Object.keys(projectedPayload).length === 0) {
        continue;
      }

      const deps = [...new Set(spec.governingDecisionIds ?? [])].sort();
      for (const depId of deps) {
        referencedDecisionIds.add(depId);
      }

      const itemSha = sha256Hex(canonicalJson(projectedPayload));
      items.push({
        sourceInstance: this.sourceInstance,
        stableId: spec.stableId,
        kind: 'specification',
        revision: spec.revision,
        canonicalizationVersion: 'c14n-v1',
        sha256: itemSha,
        required: true,
        ...(deps.length > 0 ? { dependsOn: deps } : {}),
        payload: projectedPayload,
      });
    }

    if (referencedDecisionIds.size > 0) {
      const decisions = await this.source.fetchDecisionsAsOf(
        [...referencedDecisionIds].sort(),
        params.asOfCutoff,
      );
      for (const dec of decisions) {
        const decClass = dec.classification ?? 'internal';
        if (CLASSIFICATION_RANK[decClass] > CLASSIFICATION_RANK[binding.classificationCeiling]) {
          continue;
        }
        const decNamespace = dec.artifactNamespace ?? 'decisions';
        if (
          binding.artifactNamespaces.length > 0 &&
          !binding.artifactNamespaces.includes(decNamespace) &&
          !binding.artifactNamespaces.includes('specifications')
        ) {
          continue;
        }
        const fullDecPayload: Record<string, unknown> = {
          stableId: dec.stableId,
          ...(dec.adrNumber ? { adrNumber: dec.adrNumber } : {}),
          title: dec.title,
          status: dec.status,
          summary: dec.summary,
          ...(dec.affectedKeys ? { affectedKeys: [...dec.affectedKeys].sort() } : {}),
          authorId: dec.authorId,
          createdAt: dec.createdAt,
        };
        const projectedDec = projectFields(fullDecPayload, decisionApprovedFields);
        if (Object.keys(projectedDec).length === 0) {
          continue;
        }
        const decSha = sha256Hex(canonicalJson(projectedDec));
        items.push({
          sourceInstance: this.sourceInstance,
          stableId: dec.stableId,
          kind: 'governing_decision',
          revision: 1,
          canonicalizationVersion: 'c14n-v1',
          sha256: decSha,
          required: true,
          payload: projectedDec,
        });
      }
    }

    items.sort((a, b) => a.stableId.localeCompare(b.stableId));
    const sourceDigest = computeSpecPackageDigest(items, params.asOfCutoff);
    const packageId =
      params.packageId ??
      `pkg-${sha256Hex(
        canonicalJson({
          sourceInstance: this.sourceInstance,
          peerId: params.peerId,
          asOfCutoff: params.asOfCutoff,
          sourceDigest,
        }),
      ).slice(0, 16)}`;

    return {
      ok: true,
      status: 200,
      package: {
        packageId,
        sourceInstance: this.sourceInstance,
        asOfCutoff: params.asOfCutoff,
        canonicalizationVersion: 'c14n-v1',
        sourceDigest,
        items,
      },
    };
  }

  /**
   * Export and sign a byte-identical `.nexus-pkg.json` bundle.
   * Writes zero bytes if the peer fails the export policy gate.
   */
  async exportSignedBundle(params: {
    specIds: string[];
    asOfCutoff: string;
    peerId: string;
    packageId?: string;
    nowIso?: string;
    signedAt: string;
    credentials: SigningCredentials;
    outputPath?: string;
  }): Promise<ExportSignedBundleOutcome> {
    const exported = await this.exportPackage({
      specIds: params.specIds,
      asOfCutoff: params.asOfCutoff,
      peerId: params.peerId,
      packageId: params.packageId,
      nowIso: params.nowIso ?? params.signedAt,
    });
    if (!exported.ok || !exported.package) {
      return {
        ok: false,
        status: exported.status,
        code: exported.code,
        error: exported.error,
        bytesWritten: 0,
      };
    }

    const bundle = signPackageBundle(exported.package, params.credentials, params.signedAt);
    const serialized = `${canonicalJson(bundle)}\n`;

    let bytesWritten = 0;
    if (params.outputPath) {
      fs.mkdirSync(path.dirname(params.outputPath), { recursive: true });
      const tmp = `${params.outputPath}.tmp`;
      const buf = Buffer.from(serialized, 'utf8');
      fs.writeFileSync(tmp, buf, { mode: 0o600 });
      fs.renameSync(tmp, params.outputPath);
      bytesWritten = buf.byteLength;
    }

    return {
      ok: true,
      status: 200,
      bundle,
      serialized,
      bytesWritten,
    };
  }
}
