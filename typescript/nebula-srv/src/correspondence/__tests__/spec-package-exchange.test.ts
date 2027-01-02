import * as crypto from 'crypto';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  PeerDiscoveryRegistry,
  SpecPackageExchange,
  type PeerBinding,
} from '../protocol-service';
import {
  signHttpRequest,
  signPackageBundle,
  verifyHttpPeerRequest,
  verifySignedPackageBundle,
  type SigningCredentials,
} from '../peer-auth';
import {
  InMemorySpecExportSource,
  PostgresSpecExportSource,
  SpecPackageExporter,
  type DecisionExportRecord,
  type PgQueryable,
  type SpecExportRecord,
} from '../spec-package-exporter';
import { runOfflinePackageCli } from '../offline-package-cli';

const GS05_DECISION_ID = '62478d1e-2d49-4a70-98d1-88409d477216';
const AS_OF_CUTOFF = '2026-12-31T12:00:00.000Z';
const SIGNED_AT = '2026-12-31T12:05:00.000Z';

function buildGs05Fixture(): { specs: SpecExportRecord[]; decisions: DecisionExportRecord[] } {
  const specs: SpecExportRecord[] = [
    {
      stableId: 'GS-05',
      title: 'Gestalt Execution-Gate Prerequisite Semantics',
      revision: 1,
      classification: 'internal',
      artifactNamespace: 'specifications',
      content: {
        ruleId: 'GS-05',
        blockedByDirection: 'dependent_parent_to_prerequisite_child',
        temporalConvention: 'half_open_utc',
        summary: 'Parent task is vetoed until prerequisite child reaches terminal satisfied state.',
      },
      governingDecisionIds: [GS05_DECISION_ID],
      validFrom: '2026-12-01T00:00:00.000Z',
      validUntil: '9999-12-31T00:00:00.000Z',
      recordedOnDt: '2026-12-01T00:00:00.000Z',
      recordedUntilDt: '9999-12-31T00:00:00.000Z',
    },
    {
      stableId: 'GS-05',
      title: 'Gestalt Execution-Gate Prerequisite Semantics (Future Rev 2)',
      revision: 2,
      classification: 'internal',
      artifactNamespace: 'specifications',
      content: { ruleId: 'GS-05', futureRevision: true },
      governingDecisionIds: [GS05_DECISION_ID],
      validFrom: '2027-01-15T00:00:00.000Z',
      validUntil: '9999-12-31T00:00:00.000Z',
      recordedOnDt: '2027-01-15T00:00:00.000Z',
      recordedUntilDt: '9999-12-31T00:00:00.000Z',
    },
    {
      stableId: 'SEC-99',
      title: 'Confidential Internal Spec',
      revision: 1,
      classification: 'confidential',
      artifactNamespace: 'specifications',
      content: { sensitive: true },
      validFrom: '2026-12-01T00:00:00.000Z',
      validUntil: '9999-12-31T00:00:00.000Z',
      recordedOnDt: '2026-12-01T00:00:00.000Z',
      recordedUntilDt: '9999-12-31T00:00:00.000Z',
    },
  ];

  const decisions: DecisionExportRecord[] = [
    {
      stableId: GS05_DECISION_ID,
      adrNumber: 'ADR-062',
      title: 'GS-05 blocked_by edge orientation and half-open UTC cutoffs',
      status: 'ACCEPTED',
      classification: 'internal',
      artifactNamespace: 'decisions',
      summary: {
        ruling: 'dependent_parent_to_prerequisite_child',
        temporalConvention: 'half_open_utc',
      },
      affectedKeys: ['GS-05'],
      authorId: 'architect',
      createdAt: '2026-12-10T00:00:00.000Z',
    },
  ];

  return { specs, decisions };
}

function makeBinding(overrides: Partial<PeerBinding> = {}): PeerBinding {
  return {
    peerInstanceId: 'titanium',
    audience: 'https://peer.example.test/correspondence',
    allowedOperations: ['specification.read', 'decision.read'],
    artifactNamespaces: ['specifications', 'decisions'],
    approvedFields: {
      'specification.read': ['key', 'title', 'revision', 'content', 'governingDecisionIds'],
      'decision.read': ['stableId', 'adrNumber', 'title', 'status', 'summary', 'authorId', 'createdAt'],
    },
    classificationCeiling: 'internal',
    supportedRevisions: ['1.0'],
    validFrom: '2026-01-01T00:00:00.000Z',
    validUntil: '2028-01-01T00:00:00.000Z',
    quotaPerHour: 100,
    revoked: false,
    policyVersion: 'pol-nc06-v1',
    evidenceFreshnessMaxAgeMs: 86_400_000,
    exportPolicy: 'allow_offline_package',
    ...overrides,
  };
}

const tempDirs: string[] = [];
function mkTempDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'nexus-nc06-test-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir && fs.existsSync(dir)) {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
});

describe('NC-06 Phase 1: Signed Offline Specification Package Exchange & Peer Authentication', () => {
  it('exports byte-identical Ed25519 signed GS-05 rev 1 + decision 62478d1e bundles and filters classification', async () => {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519', {
      publicKeyEncoding: { type: 'spki', format: 'pem' },
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
    });

    const fixture = buildGs05Fixture();
    const source = new InMemorySpecExportSource(fixture.specs, fixture.decisions);
    const exporterRegistry = new PeerDiscoveryRegistry();
    exporterRegistry.enrollPeer(makeBinding({ peerInstanceId: 'titanium' }));

    const exporter = new SpecPackageExporter({
      sourceInstance: 'iridium',
      source,
      peerRegistry: exporterRegistry,
    });

    const credentials: SigningCredentials = {
      algorithm: 'ed25519',
      keyId: 'iridium-ed25519-k1',
      originId: 'iridium',
      privateKeyPem: privateKey,
    };

    const dir = mkTempDir();
    const out1 = path.join(dir, 'gs05-run1.nexus-pkg.json');
    const out2 = path.join(dir, 'gs05-run2.nexus-pkg.json');

    const r1 = await exporter.exportSignedBundle({
      specIds: ['GS-05', 'SEC-99'],
      asOfCutoff: AS_OF_CUTOFF,
      peerId: 'titanium',
      signedAt: SIGNED_AT,
      credentials,
      outputPath: out1,
    });
    const r2 = await exporter.exportSignedBundle({
      specIds: ['SEC-99', 'GS-05'],
      asOfCutoff: AS_OF_CUTOFF,
      peerId: 'titanium',
      signedAt: SIGNED_AT,
      credentials,
      outputPath: out2,
    });

    expect(r1.ok).toBe(true);
    expect(r2.ok).toBe(true);
    expect(r1.bytesWritten).toBeGreaterThan(0);

    // Byte-for-byte deterministic output regardless of input specIds ordering
    const bytes1 = fs.readFileSync(out1);
    const bytes2 = fs.readFileSync(out2);
    expect(bytes1.equals(bytes2)).toBe(true);

    // Confidential SEC-99 filtered out; future GS-05 rev 2 excluded by half-open UTC cutoff
    const bundle = r1.bundle!;
    expect(bundle.bundleVersion).toBe('1.0');
    expect(bundle.package.items.map((i) => i.stableId)).toEqual([GS05_DECISION_ID, 'GS-05']);
    const gs05Item = bundle.package.items.find((i) => i.stableId === 'GS-05')!;
    expect(gs05Item.revision).toBe(1);
    expect(gs05Item.sha256).toMatch(/^[0-9a-f]{64}$/);
    expect(bundle.bundleSha256).toMatch(/^[0-9a-f]{64}$/);

    // Verify on receiving peer (Titanium) with enrolled Iridium Ed25519 public key
    const receiverRegistry = new PeerDiscoveryRegistry();
    receiverRegistry.enrollPeer(
      makeBinding({
        peerInstanceId: 'iridium',
        authScheme: 'ed25519',
        keyId: 'iridium-ed25519-k1',
        publicKeyPem: publicKey,
      }),
    );

    const verified = verifySignedPackageBundle({
      bundle,
      peerRegistry: receiverRegistry,
      nowIso: SIGNED_AT,
    });
    expect(verified.ok).toBe(true);

    // Tampered payload rejected with BUNDLE_SHA256_MISMATCH
    const tampered = JSON.parse(JSON.stringify(bundle));
    tampered.package.items[0].revision = 99;
    const tamperedRes = verifySignedPackageBundle({
      bundle: tampered,
      peerRegistry: receiverRegistry,
      nowIso: SIGNED_AT,
    });
    expect(tamperedRes.ok).toBe(false);
    expect(tamperedRes.code).toBe('BUNDLE_SHA256_MISMATCH');
  });

  it('fails closed with 403 EXPORT_POLICY_DENIED and writes zero bytes when peer is missing, revoked, expired, or online_only', async () => {
    const { privateKey } = crypto.generateKeyPairSync('ed25519', {
      publicKeyEncoding: { type: 'spki', format: 'pem' },
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
    });
    const fixture = buildGs05Fixture();
    const source = new InMemorySpecExportSource(fixture.specs, fixture.decisions);
    const registry = new PeerDiscoveryRegistry();
    registry.enrollPeer(makeBinding({ peerInstanceId: 'online-peer', exportPolicy: 'online_only' }));
    registry.enrollPeer(makeBinding({ peerInstanceId: 'revoked-peer', revoked: true }));
    registry.enrollPeer(
      makeBinding({
        peerInstanceId: 'expired-peer',
        validFrom: '2025-01-01T00:00:00.000Z',
        validUntil: '2025-12-31T00:00:00.000Z',
      }),
    );

    const exporter = new SpecPackageExporter({ sourceInstance: 'iridium', source, peerRegistry: registry });
    const credentials: SigningCredentials = {
      algorithm: 'ed25519',
      keyId: 'k1',
      originId: 'iridium',
      privateKeyPem: privateKey,
    };

    const dir = mkTempDir();
    for (const peerId of ['unknown-peer', 'online-peer', 'revoked-peer', 'expired-peer']) {
      const outPath = path.join(dir, `${peerId}.nexus-pkg.json`);
      const res = await exporter.exportSignedBundle({
        specIds: ['GS-05'],
        asOfCutoff: AS_OF_CUTOFF,
        peerId,
        signedAt: SIGNED_AT,
        credentials,
        outputPath: outPath,
      });
      expect(res.ok).toBe(false);
      expect(res.status).toBe(403);
      expect(res.code).toBe('EXPORT_POLICY_DENIED');
      expect(res.bytesWritten).toBe(0);
      expect(fs.existsSync(outPath)).toBe(false);
    }
  });

  it('supports HMAC-SHA256 fallback signing & verification with env-referenced key material', async () => {
    const ephemeralKey = crypto.randomBytes(32).toString('hex');
    const envMap = new Map<string, string>([['NEXUS_TEST_PEER_HMAC_KEY', ephemeralKey]]);
    const resolveEnv = (ref: string) => envMap.get(ref);

    const fixture = buildGs05Fixture();
    const source = new InMemorySpecExportSource(fixture.specs, fixture.decisions);
    const exporterRegistry = new PeerDiscoveryRegistry();
    exporterRegistry.enrollPeer(makeBinding({ peerInstanceId: 'titanium' }));

    const exporter = new SpecPackageExporter({
      sourceInstance: 'iridium',
      source,
      peerRegistry: exporterRegistry,
    });

    const exported = await exporter.exportSignedBundle({
      specIds: ['GS-05'],
      asOfCutoff: AS_OF_CUTOFF,
      peerId: 'titanium',
      signedAt: SIGNED_AT,
      credentials: {
        algorithm: 'hmac-sha256',
        keyId: 'iridium-hmac-k1',
        originId: 'iridium',
        hmacKey: ephemeralKey,
      },
    });
    expect(exported.ok).toBe(true);

    const receiverRegistry = new PeerDiscoveryRegistry();
    receiverRegistry.enrollPeer(
      makeBinding({
        peerInstanceId: 'iridium',
        authScheme: 'hmac-sha256',
        keyId: 'iridium-hmac-k1',
        secretEnvRef: 'NEXUS_TEST_PEER_HMAC_KEY',
      }),
    );

    const okRes = verifySignedPackageBundle({
      bundle: exported.bundle!,
      peerRegistry: receiverRegistry,
      nowIso: SIGNED_AT,
      resolveEnv,
    });
    expect(okRes.ok).toBe(true);

    // Wrong key fails with 403 INVALID_SIGNATURE
    const badRes = verifySignedPackageBundle({
      bundle: exported.bundle!,
      peerRegistry: receiverRegistry,
      nowIso: SIGNED_AT,
      resolveEnv: () => crypto.randomBytes(32).toString('hex'),
    });
    expect(badRes.ok).toBe(false);
    expect(badRes.status).toBe(403);
    expect(badRes.code).toBe('INVALID_SIGNATURE');
  });

  it('enforces HTTP peer signature when authScheme is configured and preserves backwards compatibility when unset', () => {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519', {
      publicKeyEncoding: { type: 'spki', format: 'pem' },
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
    });

    const registry = new PeerDiscoveryRegistry();
    registry.enrollPeer(
      makeBinding({
        peerInstanceId: 'iridium-signed',
        authScheme: 'ed25519',
        keyId: 'k-http-1',
        publicKeyPem: publicKey,
      }),
    );
    registry.enrollPeer(
      makeBinding({
        peerInstanceId: 'iridium-legacy',
        // authScheme intentionally omitted
      }),
    );

    // 1. Bare unsigned header rejected with 401 SIGNATURE_REQUIRED when authScheme is configured
    const bareRejected = verifyHttpPeerRequest({
      headers: { originId: 'iridium-signed' },
      method: 'POST',
      path: '/api/correspondence/packages',
      body: { packageId: 'pkg-1' },
      peerRegistry: registry,
      nowIso: SIGNED_AT,
    });
    expect(bareRejected.ok).toBe(false);
    expect(bareRejected.status).toBe(401);
    expect(bareRejected.code).toBe('SIGNATURE_REQUIRED');

    // 2. Valid signed request succeeds
    const signedHeaders = signHttpRequest({
      method: 'POST',
      path: '/api/correspondence/packages',
      body: { packageId: 'pkg-1' },
      timestamp: SIGNED_AT,
      credentials: {
        algorithm: 'ed25519',
        keyId: 'k-http-1',
        originId: 'iridium-signed',
        privateKeyPem: privateKey,
      },
    });
    const validRes = verifyHttpPeerRequest({
      headers: {
        originId: signedHeaders['x-correspondence-origin'],
        keyId: signedHeaders['x-correspondence-key-id'],
        timestamp: signedHeaders['x-correspondence-timestamp'],
        signature: signedHeaders['x-correspondence-signature'],
      },
      method: 'POST',
      path: '/api/correspondence/packages',
      body: { packageId: 'pkg-1' },
      peerRegistry: registry,
      nowIso: SIGNED_AT,
    });
    expect(validRes.ok).toBe(true);
    expect(validRes.verified).toBe(true);

    // 3. Replay outside skew window rejected with 403 INVALID_SIGNATURE
    const expiredRes = verifyHttpPeerRequest({
      headers: {
        originId: signedHeaders['x-correspondence-origin'],
        keyId: signedHeaders['x-correspondence-key-id'],
        timestamp: signedHeaders['x-correspondence-timestamp'],
        signature: signedHeaders['x-correspondence-signature'],
      },
      method: 'POST',
      path: '/api/correspondence/packages',
      body: { packageId: 'pkg-1' },
      peerRegistry: registry,
      nowIso: '2026-12-31T13:00:00.000Z',
    });
    expect(expiredRes.ok).toBe(false);
    expect(expiredRes.status).toBe(403);
    expect(expiredRes.code).toBe('INVALID_SIGNATURE');

    // 4. Legacy peer without authScheme passes through cleanly
    const legacyRes = verifyHttpPeerRequest({
      headers: { originId: 'iridium-legacy' },
      method: 'GET',
      path: '/api/correspondence/discovery',
      peerRegistry: registry,
      nowIso: SIGNED_AT,
    });
    expect(legacyRes.ok).toBe(true);
    expect(legacyRes.verified).toBe(false);
  });

  it('proves new-installation vs seeded-replay independence, wrong-provenance & conflict rejection, and separated receipt/adoption', async () => {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519', {
      publicKeyEncoding: { type: 'spki', format: 'pem' },
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
    });
    const fixture = buildGs05Fixture();
    const source = new InMemorySpecExportSource(fixture.specs, fixture.decisions);
    const exporterRegistry = new PeerDiscoveryRegistry();
    exporterRegistry.enrollPeer(makeBinding({ peerInstanceId: 'titanium' }));

    const exporter = new SpecPackageExporter({ sourceInstance: 'iridium', source, peerRegistry: exporterRegistry });
    const exported = await exporter.exportSignedBundle({
      specIds: ['GS-05'],
      asOfCutoff: AS_OF_CUTOFF,
      peerId: 'titanium',
      signedAt: SIGNED_AT,
      credentials: {
        algorithm: 'ed25519',
        keyId: 'k1',
        originId: 'iridium',
        privateKeyPem: privateKey,
      },
    });
    expect(exported.ok).toBe(true);
    const pkg = exported.bundle!.package;

    // Fresh installation vs pre-seeded installation produce identical receipt digests and pending adoption
    const freshExchange = new SpecPackageExchange(['iridium']);
    const seededExchange = new SpecPackageExchange(['iridium']);
    const otherExported = await exporter.exportPackage({
      specIds: ['GS-05'],
      asOfCutoff: AS_OF_CUTOFF,
      peerId: 'titanium',
      packageId: 'pkg-prior-seed',
    });
    seededExchange.ingest(otherExported.package!, 'iridium');

    const freshReceipt = freshExchange.ingest(pkg, 'iridium');
    const seededReceipt = seededExchange.ingest(pkg, 'iridium');

    expect(freshReceipt.status).toBe(201);
    expect(seededReceipt.status).toBe(201);
    expect(freshReceipt.receipt!.packageDigest).toBe(seededReceipt.receipt!.packageDigest);
    expect(freshReceipt.receipt!.state).toBe('understood');
    expect(freshReceipt.receipt!.rulingAccounted).toBe(true);
    expect(freshReceipt.receipt!.localAdoptionStatus).toBe('pending');
    expect(freshReceipt.receipt!.automaticAdoptions).toBe(0);
    expect(freshReceipt.receipt!.executionEffects).toBe(0);

    // Explicit local adoption is a separate local step and preserves original bytes digest
    const adopted = freshExchange.recordLocalDecision(pkg.packageId, 'accepted', 'local-dec-001');
    expect(adopted.localAdoptionStatus).toBe('accepted');
    expect(adopted.adoptionDecisionId).toBe('local-dec-001');
    expect(adopted.originalBytesSha256).toBe(freshReceipt.receipt!.originalBytesSha256);

    // Wrong provenance rejected (both at bundle verification and exchange intake)
    const wrongOriginBundle = signPackageBundle(
      pkg,
      { algorithm: 'ed25519', keyId: 'k1', originId: 'rogue-peer', privateKeyPem: privateKey },
      SIGNED_AT,
    );
    const receiverRegistry = new PeerDiscoveryRegistry();
    receiverRegistry.enrollPeer(
      makeBinding({ peerInstanceId: 'rogue-peer', authScheme: 'ed25519', keyId: 'k1', publicKeyPem: publicKey }),
    );
    const wrongProv = verifySignedPackageBundle({
      bundle: wrongOriginBundle,
      peerRegistry: receiverRegistry,
      nowIso: SIGNED_AT,
    });
    expect(wrongProv.ok).toBe(false);
    expect(wrongProv.code).toBe('UNTRUSTED_PROVENANCE');

    // Conflicting version re-delivery for same packageId quarantined with 409
    const conflictingPkg = {
      ...pkg,
      asOfCutoff: '2026-12-31T13:00:00.000Z',
    };
    const conflictRes = freshExchange.ingest(conflictingPkg, 'iridium');
    expect(conflictRes.ok).toBe(false);
    expect(conflictRes.status).toBe(409);
    expect(conflictRes.code).toBe('PACKAGE_CONFLICT_QUARANTINED');
  });

  it('runs offline-package-cli export -> verify -> import end-to-end with zero network calls', async () => {
    const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519', {
      publicKeyEncoding: { type: 'spki', format: 'pem' },
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
    });
    const dir = mkTempDir();
    const keyPath = path.join(dir, 'iridium.priv.pem');
    const sourcePath = path.join(dir, 'source.json');
    const peersPath = path.join(dir, 'peers.json');
    const bundlePath = path.join(dir, 'gs05.nexus-pkg.json');
    const storePath = path.join(dir, 'imported-store.json');

    fs.writeFileSync(keyPath, privateKey, { mode: 0o600 });
    fs.writeFileSync(sourcePath, JSON.stringify(buildGs05Fixture()));
    fs.writeFileSync(
      peersPath,
      JSON.stringify({
        peers: [
          makeBinding({ peerInstanceId: 'titanium' }),
          makeBinding({
            peerInstanceId: 'iridium',
            authScheme: 'ed25519',
            keyId: 'iridium-cli-k1',
            publicKeyPem: publicKey,
          }),
        ],
      }),
    );

    const exp = await runOfflinePackageCli([
      'export',
      '--peers-config', peersPath,
      '--peer', 'titanium',
      '--source-instance', 'iridium',
      '--spec-ids', 'GS-05',
      '--as-of', AS_OF_CUTOFF,
      '--signed-at', SIGNED_AT,
      '--source-file', sourcePath,
      '--algorithm', 'ed25519',
      '--key-id', 'iridium-cli-k1',
      '--private-key-file', keyPath,
      '--out', bundlePath,
    ]);
    expect(exp.exitCode).toBe(0);
    expect(fs.existsSync(bundlePath)).toBe(true);

    const ver = await runOfflinePackageCli([
      'verify',
      '--peers-config', peersPath,
      '--bundle', bundlePath,
      '--now', SIGNED_AT,
    ]);
    expect(ver.exitCode).toBe(0);
    expect(ver.output.ok).toBe(true);

    const imp = await runOfflinePackageCli([
      'import',
      '--peers-config', peersPath,
      '--bundle', bundlePath,
      '--store-path', storePath,
      '--now', SIGNED_AT,
    ]);
    expect(imp.exitCode).toBe(0);
    expect(imp.output.ok).toBe(true);
    const receipt = imp.output.receipt as Record<string, unknown>;
    expect(receipt.state).toBe('understood');
    expect(receipt.localAdoptionStatus).toBe('pending');
    expect(receipt.automaticAdoptions).toBe(0);
    expect(receipt.executionEffects).toBe(0);
  });

  it('queries nebula.architect_specs_history, nebula.agent_records, and peb.decisions via PostgresSpecExportSource with half-open UTC bounds', async () => {
    const calls: Array<{ sql: string; params: unknown[] | undefined }> = [];
    const mockDb: PgQueryable = {
      async query<T extends Record<string, unknown>>(sql: string, params?: unknown[]): Promise<{ rows: T[] }> {
        calls.push({ sql, params });
        if (sql.includes('architect_specs_history')) {
          return {
            rows: [
              {
                id: '00000000-0000-0000-0000-000000000005',
                title: 'GS-05 Spec',
                content: { ruleId: 'GS-05' },
                metadata: {
                  stableId: 'GS-05',
                  revision: 1,
                  classification: 'internal',
                  artifactNamespace: 'specifications',
                  governingDecisionIds: [GS05_DECISION_ID],
                },
                valid_from: '2026-12-01T00:00:00.000Z',
                valid_until: '9999-12-31T00:00:00.000Z',
                recorded_on_dt: '2026-12-01T00:00:00.000Z',
                recorded_until_dt: '9999-12-31T00:00:00.000Z',
              } as unknown as T,
            ],
          };
        }
        if (sql.includes('agent_records')) {
          return { rows: [] };
        }
        return {
          rows: [
            {
              id: GS05_DECISION_ID,
              adr_number: 'ADR-062',
              title: 'GS-05 Ruling',
              status: 'ACCEPTED',
              summary: { ruling: 'dependent_parent_to_prerequisite_child' },
              affected_keys: ['GS-05'],
              author_id: 'architect',
              created_at: '2026-12-10T00:00:00.000Z',
            } as unknown as T,
          ],
        };
      },
    };

    const pgSource = new PostgresSpecExportSource(mockDb);
    const specs = await pgSource.fetchSpecsAsOf(['GS-05'], AS_OF_CUTOFF);
    const decisions = await pgSource.fetchDecisionsAsOf([GS05_DECISION_ID], AS_OF_CUTOFF, ['GS-05']);

    expect(specs).toHaveLength(1);
    expect(specs[0].stableId).toBe('GS-05');
    expect(specs[0].governingDecisionIds).toEqual([GS05_DECISION_ID]);
    expect(decisions).toHaveLength(1);
    expect(decisions[0].stableId).toBe(GS05_DECISION_ID);
    expect(calls[0].sql).toContain('nebula.architect_specs_history');
    expect(calls[0].sql).toContain("COALESCE(content->>'key', metadata->>'key', metadata->>'stableId', id::text)");
    expect(calls[0].sql).toContain('$1::timestamptz >= recorded_on_dt AND $1::timestamptz < recorded_until_dt');
    expect(calls[1].sql).toContain('nebula.agent_records');
    expect(calls[2].sql).toContain('peb.decisions');
  });

  it('maps live iridium architect_specs_history content.key + nebula.agent_records decisions and enforces temporal cutoff', async () => {
    const calls: Array<{ sql: string; params: unknown[] | undefined }> = [];
    const FUTURE_DECISION_ID = '99999999-2d49-4a70-98d1-88409d477216';

    const mockDb: PgQueryable = {
      async query<T extends Record<string, unknown>>(sql: string, params?: unknown[]): Promise<{ rows: T[] }> {
        calls.push({ sql, params });
        if (sql.includes('architect_specs_history')) {
          return {
            rows: [
              {
                id: '6319dc16-86fc-4beb-a08a-cbe1d2c0b8a6',
                title: 'Gestalt Execution-Gate Prerequisite Semantics',
                content: {
                  key: 'GS-05',
                  revision: '1',
                  ruleId: 'GS-05',
                  blockedByDirection: 'dependent_parent_to_prerequisite_child',
                  temporalConvention: 'half_open_utc',
                },
                metadata: { branch: 'gestalt' },
                valid_from: '2026-12-01T00:00:00.000Z',
                valid_until: '9999-12-31T00:00:00.000Z',
                recorded_on_dt: '2026-12-01T00:00:00.000Z',
                recorded_until_dt: '9999-12-31T00:00:00.000Z',
              } as unknown as T,
            ],
          };
        }
        if (sql.includes('agent_records')) {
          // Include both an in-window ruling and a post-cutoff ruling to prove temporal cutoff exclusion
          return {
            rows: [
              {
                id: GS05_DECISION_ID,
                role: 'architect',
                title: 'GS-05 binding ruling: blocked_by edge orientation',
                content: { ruling: 'dependent_parent_to_prerequisite_child' },
                tags: ['GS-05', 'type:decision'],
                metadata: { adrNumber: 'ADR-062', status: 'ACCEPTED' },
                created_at: '2026-12-10T00:00:00.000Z',
              } as unknown as T,
              {
                id: FUTURE_DECISION_ID,
                role: 'architect',
                title: 'GS-05 post-cutoff amendment',
                content: { ruling: 'future_amendment' },
                tags: ['GS-05', 'type:decision'],
                metadata: { status: 'ACCEPTED' },
                created_at: '2027-01-05T00:00:00.000Z',
              } as unknown as T,
            ],
          };
        }
        // Simulate missing/empty peb.decisions gracefully
        throw new Error('relation "peb.decisions" does not exist');
      },
    };

    const pgSource = new PostgresSpecExportSource(mockDb);
    const registry = new PeerDiscoveryRegistry();
    registry.enrollPeer(
      makeBinding({
        peerInstanceId: 'titanium',
        artifactNamespaces: ['gestalt', 'specifications', 'decisions'],
      }),
    );

    const exporter = new SpecPackageExporter({
      sourceInstance: 'iridium',
      source: pgSource,
      peerRegistry: registry,
    });

    const outcome = await exporter.exportPackage({
      specIds: ['GS-05'],
      decisionIds: [GS05_DECISION_ID, FUTURE_DECISION_ID],
      asOfCutoff: AS_OF_CUTOFF,
      peerId: 'titanium',
    });

    expect(outcome.ok).toBe(true);
    const pkg = outcome.package!;
    expect(pkg.items.map((i) => i.stableId)).toEqual([GS05_DECISION_ID, 'GS-05']);
    expect(pkg.items.some((i) => i.stableId === FUTURE_DECISION_ID)).toBe(false);

    const gs05 = pkg.items.find((i) => i.stableId === 'GS-05')!;
    expect(gs05.revision).toBe(1);
    expect(gs05.dependsOn).toEqual([GS05_DECISION_ID]);

    const dec = pkg.items.find((i) => i.stableId === GS05_DECISION_ID)!;
    expect(dec.kind).toBe('governing_decision');
    expect(calls[0].sql).toContain("COALESCE(metadata->>'artifactNamespace', metadata->>'branch', metadata->>'series', 'gestalt')");
    expect(calls[1].sql).toContain("record_type = 'decision'");
    expect(calls[1].sql).toContain('created_at <= $1::timestamptz');
  });

  it('verifies the committed cross-runtime TS-exported golden GS-05 .nexus-pkg.json bundle', () => {
    const resDir = path.resolve(
      __dirname,
      '../../../../../jvm/spring/nexus-core/nexus-core-correspondence/src/test/resources/correspondence',
    );
    const bundlePath = path.join(resDir, 'ts-exported-gs05-bundle.nexus-pkg.json');
    const pubKeyPath = path.join(resDir, 'ts-exported-gs05-pubkey.pem');

    expect(fs.existsSync(bundlePath)).toBe(true);
    expect(fs.existsSync(pubKeyPath)).toBe(true);

    const rawBundle = JSON.parse(fs.readFileSync(bundlePath, 'utf8'));
    const pubKeyPem = fs.readFileSync(pubKeyPath, 'utf8');

    const receiverRegistry = new PeerDiscoveryRegistry();
    receiverRegistry.enrollPeer(
      makeBinding({
        peerInstanceId: 'iridium',
        artifactNamespaces: ['gestalt', 'specifications', 'decisions'],
        authScheme: 'ed25519',
        keyId: 'iridium-ed25519-k1',
        publicKeyPem: pubKeyPem,
      }),
    );

    const verdict = verifySignedPackageBundle({
      bundle: rawBundle,
      peerRegistry: receiverRegistry,
      nowIso: SIGNED_AT,
    });
    expect(verdict.ok).toBe(true);
    expect(verdict.bundle!.package.packageId).toBe('pkg-ts-exported-gs05-rev1');
    expect(verdict.bundle!.package.items.map((i) => i.stableId)).toEqual([GS05_DECISION_ID, 'GS-05']);

    const exchange = new SpecPackageExchange(['iridium']);
    const ingested = exchange.ingest(verdict.bundle!.package, 'iridium');
    expect(ingested.ok).toBe(true);
    expect(ingested.receipt!.state).toBe('understood');
    expect(ingested.receipt!.packageDigest).toBe(verdict.bundle!.package.sourceDigest);
    expect(ingested.receipt!.rulingAccounted).toBe(true);
    expect(ingested.receipt!.localAdoptionStatus).toBe('pending');
    expect(ingested.receipt!.automaticAdoptions).toBe(0);
    expect(ingested.receipt!.executionEffects).toBe(0);
  });
});
