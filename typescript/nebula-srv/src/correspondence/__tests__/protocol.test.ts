import { describe, it, expect } from 'vitest';
import * as fs from 'fs';
import * as http from 'http';
import * as os from 'os';
import * as path from 'path';
import express from 'express';
import { createRoutes } from '../../routes';
import { canonicalJson as canonicalizeJson, sha256Hex } from '../correspondence-service';
import {
  PeerDiscoveryRegistry,
  loadCorrespondencePeersConfig,
  SlashInquiryCompiler,
  SpecPackageExchange,
  FileSpecPackageStore,
  computeSpecPackageDigest,
  CompatibilityAssessor,
  GestaltReferralProjector,
  type SpecExchangePackage,
  type PeerConformanceInput,
} from '../protocol-service';

describe('NC-04: Peer discovery within local disclosure policy', () => {
  it('enforces distinct peer scopes, pre-discovery & release-time auth, stale claims, version mismatch, and zero leaks', () => {
    const reg = new PeerDiscoveryRegistry();
    reg.registerCapability({
      contractName: 'specification.read',
      version: '1.0',
      operation: 'read_spec',
      artifactNamespace: 'gestalt',
      classification: 'internal',
      availableFields: ['key', 'title', 'revision', 'sha256', 'internalNotes'],
      maxPageSize: 25,
      locallyVerified: true,
      verifiedAt: '2026-12-31T17:50:00Z',
      disclosable: true,
      internalEndpoint: 'https://internal.example.invalid/internal',
      internalRoleAssignments: ['architect@codex'],
      privateMemberCount: 12,
    });
    reg.registerCapability({
      contractName: 'decision.read',
      version: '1.0',
      operation: 'read_decision',
      artifactNamespace: 'gestalt',
      classification: 'restricted',
      availableFields: ['id', 'title', 'ruling'],
      maxPageSize: 10,
      locallyVerified: true,
      verifiedAt: '2026-12-31T10:00:00Z', // stale (> 1h old)
      disclosable: true,
    });
    reg.registerCapability({
      contractName: 'internal.admin',
      version: '1.0',
      operation: 'read_spec',
      artifactNamespace: 'gestalt',
      classification: 'internal',
      availableFields: ['secret'],
      maxPageSize: 5,
      locallyVerified: true,
      verifiedAt: '2026-12-31T17:55:00Z',
      disclosable: false, // verified provider, still undisclosable!
    });

    reg.enrollPeer({
      peerInstanceId: 'peer:titanium',
      audience: 'nexus-iridium',
      allowedOperations: ['read_spec', 'read_decision'],
      artifactNamespaces: ['gestalt'],
      approvedFields: {
        'specification.read': ['key', 'title', 'revision', 'sha256'],
        'decision.read': ['id', 'title'],
      },
      classificationCeiling: 'restricted',
      supportedRevisions: ['1.0'],
      validFrom: '2026-12-01T00:00:00Z',
      validUntil: '2027-02-01T00:00:00Z',
      quotaPerHour: 100,
      revoked: false,
      policyVersion: 'pol-1',
      evidenceFreshnessMaxAgeMs: 3600_000,
      exportPolicy: 'allow_offline_package',
    });

    reg.enrollPeer({
      peerInstanceId: 'peer:observer-lite',
      audience: 'nexus-iridium',
      allowedOperations: ['read_spec'],
      artifactNamespaces: ['gestalt'],
      approvedFields: { 'specification.read': ['key', 'title'] },
      classificationCeiling: 'internal',
      supportedRevisions: ['1.0'],
      validFrom: '2026-12-01T00:00:00Z',
      validUntil: '2027-02-01T00:00:00Z',
      quotaPerHour: 100,
      revoked: false,
      policyVersion: 'pol-1',
      evidenceFreshnessMaxAgeMs: 3600_000,
      exportPolicy: 'online_only',
    });

    const now = '2026-12-31T18:00:00Z';
    const d1 = reg.discover({ authenticatedPeerId: 'peer:titanium', audience: 'nexus-iridium', requestedRevisions: ['1.0'], nowIso: now });
    expect(d1.ok).toBe(true);
    expect(d1.response!.contracts.map((c) => c.contractName)).toEqual(['decision.read', 'specification.read']);
    const specView = d1.response!.contracts.find((c) => c.contractName === 'specification.read')!;
    const decView = d1.response!.contracts.find((c) => c.contractName === 'decision.read')!;
    expect(specView.approvedFields).toEqual(['key', 'title', 'revision', 'sha256']);
    expect(specView.verificationState).toBe('locally_verified');
    expect(decView.verificationState).toBe('unverified_claim'); // stale self-declaration remains unverified
    // Zero internal endpoint / credentials / member count / role assignment leakage
    const serialized = JSON.stringify(d1.response);
    expect(serialized).not.toContain('internalEndpoint');
    expect(serialized).not.toContain('internalRoleAssignments');
    expect(serialized).not.toContain('privateMemberCount');
    expect(serialized).not.toContain('internal.admin');
    expect(d1.response!.claimsAutoTrusted).toBe(false);
    expect(d1.response!.ambientAccessGranted).toBe(false);

    // Second peer has narrower scope
    const d2 = reg.discover({ authenticatedPeerId: 'peer:observer-lite', audience: 'nexus-iridium', requestedRevisions: ['1.0'], nowIso: now });
    expect(d2.ok).toBe(true);
    expect(d2.response!.contracts.map((c) => c.contractName)).toEqual(['specification.read']);
    expect(d2.response!.contracts[0].approvedFields).toEqual(['key', 'title']);

    // Unknown identity, wrong audience, expired binding, incompatible version
    const unknown = reg.discover({ authenticatedPeerId: 'peer:unknown', audience: 'nexus-iridium', requestedRevisions: ['1.0'], nowIso: now });
    expect(unknown.status).toBe(403);
    const wrongAud = reg.discover({ authenticatedPeerId: 'peer:titanium', audience: 'wrong-aud', requestedRevisions: ['1.0'], nowIso: now });
    expect(wrongAud.status).toBe(403);
    expect(unknown.error).toBe(wrongAud.error); // Opaque refusal does not confirm resource existence

    const expired = reg.discover({ authenticatedPeerId: 'peer:titanium', audience: 'nexus-iridium', requestedRevisions: ['1.0'], nowIso: '2027-03-01T00:00:00Z' });
    expect(expired.status).toBe(403);

    const badVer = reg.discover({ authenticatedPeerId: 'peer:titanium', audience: 'nexus-iridium', requestedRevisions: ['9.9'], nowIso: now });
    expect(badVer.status).toBe(409);
    expect(badVer.code).toBe('INCOMPATIBLE_VERSION');

    // Policy changed mid-flight before release -> withheld!
    const changed = reg.discover({
      authenticatedPeerId: 'peer:titanium',
      audience: 'nexus-iridium',
      requestedRevisions: ['1.0'],
      nowIso: now,
      beforeReleaseHook: () => reg.updatePeerPolicy('peer:titanium', { policyVersion: 'pol-2' }),
    });
    expect(changed.status).toBe(403);
    expect(changed.code).toBe('POLICY_CHANGED_AT_RELEASE');

    // Revoked grant -> withheld!
    reg.revokePeer('peer:observer-lite');
    const revoked = reg.discover({ authenticatedPeerId: 'peer:observer-lite', audience: 'nexus-iridium', requestedRevisions: ['1.0'], nowIso: now });
    expect(revoked.status).toBe(403);

    // Remote declaration recorded strictly as unverified attributed claim
    const claim = reg.recordRemoteDeclaration('peer:titanium', 'specification.read', '1.0', now);
    expect(claim.locallyVerified).toBe(false);
    expect(claim.trustedAsAuthority).toBe(false);
  });
});

describe('NC-05: Local slash command compiler & bounded peer inquiry', () => {
  it('compiles equivalent syntax to same typed inquiry, rejects mutations/embedded commands, enforces budgets & correlation', () => {
    const compiler = new SlashInquiryCompiler();
    const now = '2026-12-31T18:00:00Z';

    const c1 = compiler.compile({ input: '/nexus specification --peer titanium --key GS-05', nowIso: now });
    const c2 = compiler.compile({ input: '/nexus spec -k GS-05 -p titanium', nowIso: now });
    expect(c1.ok && c2.ok).toBe(true);
    if (!c1.ok || !c2.ok) return;
    expect(c1.inquiry.requestDigest).toBe(c2.inquiry.requestDigest);
    expect(c1.inquiry.inquiryId).toBe(c2.inquiry.inquiryId);
    expect(c1.inquiry.rawDispatches).toBe(0);
    expect(c1.inquiry.mutations).toBe(0);

    // Reject undeclared, mutating, embedded commands, untyped args, budget/hop limits
    expect(compiler.compile({ input: '/nexus command_execute --peer titanium --cmd rm' }).ok).toBe(false);
    expect(compiler.compile({ input: '/nexus delete --peer titanium --key GS-05' }).ok).toBe(false);
    expect(compiler.compile({ input: '/nexus specification --peer titanium --key GS-05; reboot' }).ok).toBe(false);
    expect(compiler.compile({ input: '/nexus specification titanium GS-05' }).ok).toBe(false);
    expect(compiler.compile({ input: '/nexus specification --peer titanium --key GS-05 --max-pages 99' }).ok).toBe(false);
    expect(compiler.compile({ input: '/nexus specification --peer titanium --key GS-05 --max-hops 5' }).ok).toBe(false);

    // Receiver read-only execution: allowed fields only, verified_empty vs withheld, timeout & hop limits
    const execOk = compiler.executeReadOnly({
      inquiry: c1.inquiry,
      localInstanceId: 'titanium',
      allowedFields: ['key', 'title', 'sha256'],
      records: [{ key: 'GS-05', title: 'Dispatch Eligibility', sha256: 'abc', secretField: 'hidden' }],
      cutoff: now,
    });
    expect(execOk.ok).toBe(true);
    if (!execOk.ok) return;
    expect(execOk.reply.disposition).toBe('data');
    expect(execOk.reply.items[0]).toEqual({ key: 'GS-05', title: 'Dispatch Eligibility', sha256: 'abc' });

    const execEmpty = compiler.executeReadOnly({
      inquiry: c1.inquiry,
      localInstanceId: 'titanium',
      allowedFields: ['key', 'title'],
      records: [],
      cutoff: now,
    });
    expect(execEmpty.ok && execEmpty.reply.disposition === 'verified_empty').toBe(true);

    const execWithheld = compiler.executeReadOnly({
      inquiry: c1.inquiry,
      localInstanceId: 'titanium',
      allowedFields: ['key', 'title'],
      records: [],
      withheld: true,
      cutoff: now,
    });
    expect(execWithheld.ok && execWithheld.reply.disposition === 'withheld').toBe(true);

    expect(compiler.executeReadOnly({ inquiry: c1.inquiry, localInstanceId: 'titanium', allowedFields: ['key'], records: [], elapsedMs: 9999, timeoutMs: 1000 }).ok).toBe(false);
    expect(compiler.executeReadOnly({ inquiry: c1.inquiry, localInstanceId: 'titanium', allowedFields: ['key'], records: [], hopsUsed: 3 }).ok).toBe(false);

    // Correlation: accept valid reply, idempotent duplicate, reject wrong respondent/inquiry/expired/schema
    const corr = compiler.correlateReply({ inquiry: c1.inquiry, reply: execOk.reply, nowIso: now });
    expect(corr.ok && !corr.replayed).toBe(true);
    const replay = compiler.correlateReply({ inquiry: c1.inquiry, reply: execOk.reply, nowIso: now });
    expect(replay.ok && replay.replayed).toBe(true);

    expect(compiler.correlateReply({ inquiry: c1.inquiry, reply: { ...execOk.reply, respondent: 'evil-peer' }, nowIso: now }).ok).toBe(false);
    expect(compiler.correlateReply({ inquiry: c1.inquiry, reply: { ...execOk.reply, inquiryId: 'inq-other' }, nowIso: now }).ok).toBe(false);
    expect(compiler.correlateReply({ inquiry: c1.inquiry, reply: { ...execOk.reply, schemaVersion: '2.0' }, nowIso: now }).ok).toBe(false);
    expect(compiler.correlateReply({ inquiry: c1.inquiry, reply: execOk.reply, nowIso: '2026-12-31T19:00:00Z' }).ok).toBe(false);

    // Incomplete pages preserved
    const partial = compiler.executeReadOnly({
      inquiry: c1.inquiry,
      localInstanceId: 'titanium',
      allowedFields: ['key'],
      records: [{ key: 'GS-05' }],
      page: 1,
      simulatedTotalPages: 3,
      cutoff: now,
    });
    expect(partial.ok && partial.reply.incomplete && partial.reply.unaccountedPages === 2).toBe(true);
  });

  it('matches shared 1.0 fixture defaults/digests and rejects duplicate flags', () => {
    const compiler = new SlashInquiryCompiler();
    const now = '2027-01-01T18:00:00Z';

    const spec = compiler.compile({ input: '/nexus specification --peer titanium --key GS-05', nowIso: now });
    expect(spec.ok).toBe(true);
    if (!spec.ok) return;
    expect(spec.inquiry.inquiryId).toBe('inq-0975efa4a6446230');
    expect(spec.inquiry.requestDigest).toBe('0975efa4a64462305af8c0b8590793035cbe21250d25d2df815d60333bcb7b7e');
    expect(spec.inquiry.projection).toEqual(['key', 'revision', 'sha256', 'title']);
    expect(spec.inquiry.schemaVersion).toBe('1.0');
    expect(spec.inquiry.policyVersion).toBe('policy-v1');
    expect(spec.inquiry.expiresAt).toBe('2027-01-01T18:05:00.000Z');
    expect(spec.inquiry.maxBytes).toBe(65536);
    expect(spec.inquiry.maxPages).toBe(5);
    expect(spec.inquiry.maxHops).toBe(1);

    const decision = compiler.compile({ input: '/nexus decision --peer titanium --key GS-05', nowIso: now });
    expect(decision.ok).toBe(true);
    if (!decision.ok) return;
    expect(decision.inquiry.contract).toBe('decision.read');
    expect(decision.inquiry.projection).toEqual(['id', 'title']);
    expect(decision.inquiry.inquiryId).toBe('inq-d98d05081bfed8df');
    expect(decision.inquiry.requestDigest).toBe('d98d05081bfed8df31ca01062ab0b2032902b18b0ae0297453e258905811fd81');

    const asof = compiler.compile({
      input: '/nexus spec -k GS-05 -p titanium --revision 1.0 --as-of 2026-12-31T00:00:00Z --max-pages 7 --max-hops 2',
      audience: 'audit',
      policyVersion: 'policy-v2',
      nowIso: now,
    });
    expect(asof.ok).toBe(true);
    if (!asof.ok) return;
    expect(asof.inquiry.inquiryId).toBe('inq-1ca5b8604eb6e764');
    expect(asof.inquiry.requestDigest).toBe('1ca5b8604eb6e764963dce53eb069356ee2a02e5fe3d7a665882e3b5c38bce01');
    expect(asof.inquiry.intendedAudience).toBe('audit');
    expect(asof.inquiry.timeFrame).toEqual({ asOf: '2026-12-31T00:00:00Z' });
    expect(asof.inquiry.projection).toEqual(['key', 'revision', 'sha256', 'title']);

    const capability = compiler.compile({ input: '/nexus capability --peer titanium --namespace gestalt', nowIso: now });
    expect(capability.ok).toBe(true);
    if (capability.ok) {
      expect(capability.inquiry.projection).toEqual(['namespace']);
    }

    const duplicates = [
      '/nexus specification --peer titanium -p titanium --key GS-05',
      '/nexus specification --peer titanium --key GS-05 -k GS-06',
      '/nexus specification --peer titanium --key GS-05 --key GS-06',
      '/nexus specification --peer titanium --key GS-05 --as-of 2026-12-31T00:00:00Z --as-of 2027-01-01T00:00:00Z',
      '/nexus specification --peer titanium --key GS-05 --max-pages 5 --max-pages 6',
      '/nexus specification --peer titanium --key GS-05 --max-hops 1 --max-hops 2',
    ];
    for (const input of duplicates) {
      const result = compiler.compile({ input, nowIso: now });
      expect(result.ok).toBe(false);
      if (!result.ok) {
        expect(result.status).toBe(400);
        expect(result.code).toBe('DUPLICATE_ARGUMENT');
      }
    }
  });
});

describe('NC-06: Specification + as-of governing decisions package exchange', () => {
  it('keeps null required payload unresolved, normalizes prefixed item hashes, and survives restart', () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'nc06-store-')), 'packages.json');
    const payload = { id: '62478d1e-2d49-4a70-98d1-88409d477216' };
    const items: SpecExchangePackage['items'] = [
      { sourceInstance: 'iridium', stableId: 'decision:gs05', kind: 'governing_decision', revision: 1, canonicalizationVersion: 'c14n-v1', sha256: `sha256:${sha256Hex(canonicalizeJson(payload))}`, required: true, payload },
      { sourceInstance: 'iridium', stableId: 'spec:null', kind: 'specification', revision: 1, canonicalizationVersion: 'c14n-v1', sha256: sha256Hex('{}'), required: true, payload: null as any },
    ];
    const digest = computeSpecPackageDigest(items, '2026-12-31T18:00:00Z');
    const pkg = { packageId: 'restart-package', sourceInstance: 'iridium', asOfCutoff: '2026-12-31T18:00:00Z', canonicalizationVersion: 'c14n-v1', sourceDigest: digest, items };
    const first = new SpecPackageExchange(['iridium'], { store: new FileSpecPackageStore(file) });
    const receipt = first.ingest(pkg, 'iridium').receipt!;
    expect(receipt.state).toBe('incomplete');
    expect(receipt.verifiedItems).toBe(1);
    expect(() => first.recordLocalDecision(pkg.packageId, 'accepted', 'decision-1')).toThrow();
    const second = new SpecPackageExchange(['iridium'], { storePath: file });
    expect(second.getPackage(pkg.packageId)?.originalBytesSha256).toBe(receipt.originalBytesSha256);
  });

  it('verifies digests, handles repeat/quarantine/withheld/untrusted, and requires explicit local adoption', () => {
    const ex = new SpecPackageExchange(['iridium']);
    const specPayload = { key: 'GS-05', title: 'Dispatch eligibility' };
    const rulingPayload = { id: '62478d1e-2d49-4a70-98d1-88409d477216', direction: 'dependent_parent_to_prerequisite_child' };
    const items: SpecExchangePackage['items'] = [
      {
        sourceInstance: 'iridium',
        stableId: 'spec:GS-05',
        kind: 'specification',
        revision: 1,
        canonicalizationVersion: 'c14n-v1',
        sha256: sha256Hex(canonicalizeJson(specPayload)),
        required: true,
        dependsOn: ['decision:62478d1e'],
        payload: specPayload,
      },
      {
        sourceInstance: 'iridium',
        stableId: 'decision:62478d1e',
        kind: 'governing_decision',
        revision: 1,
        canonicalizationVersion: 'c14n-v1',
        sha256: sha256Hex(canonicalizeJson(rulingPayload)),
        required: true,
        payload: rulingPayload,
      },
    ];
    const cutoff = '2026-12-31T18:00:00Z';
    const digest = computeSpecPackageDigest(items, cutoff);
    const pkg: SpecExchangePackage = {
      packageId: 'pkg-gs05-r1',
      sourceInstance: 'iridium',
      asOfCutoff: cutoff,
      canonicalizationVersion: 'c14n-v1',
      sourceDigest: digest,
      items,
    };

    // Untrusted origin rejected
    expect(ex.ingest(pkg, 'untrusted-peer').status).toBe(403);

    // Valid ingest -> understood, localAdoptionStatus stays pending (zero auto-adoption)
    const r1 = ex.ingest(pkg, 'iridium');
    expect(r1.status).toBe(201);
    expect(r1.receipt!.packageDigest).toBe(digest);
    expect(r1.receipt!.verifiedItems).toBe(2);
    expect(r1.receipt!.rulingAccounted).toBe(true);
    expect(r1.receipt!.unresolvedRequired).toBe(0);
    expect(r1.receipt!.localAdoptionStatus).toBe('pending');
    expect(r1.receipt!.automaticAdoptions).toBe(0);
    expect(r1.receipt!.executionEffects).toBe(0);

    // Repeat delivery idempotent
    const r2 = ex.ingest(pkg, 'iridium');
    expect(r2.status).toBe(200);
    expect(r2.receipt!.repeatDuplicates).toBe(0);

    // Digest mismatch quarantined
    const badPkg = { ...pkg, packageId: 'pkg-bad', sourceDigest: '0'.repeat(64) };
    const rBad = ex.ingest(badPkg, 'iridium');
    expect(rBad.status).toBe(409);
    expect(rBad.receipt!.state).toBe('quarantined');

    // Withheld required item prevents premature completion
    const withheldItems = [items[0], { ...items[1], withheld: true }];
    const withheldPkg: SpecExchangePackage = {
      packageId: 'pkg-withheld',
      sourceInstance: 'iridium',
      asOfCutoff: cutoff,
      canonicalizationVersion: 'c14n-v1',
      sourceDigest: computeSpecPackageDigest(withheldItems, cutoff),
      items: withheldItems,
    };
    const rWithheld = ex.ingest(withheldPkg, 'iridium');
    expect(rWithheld.status).toBe(202);
    expect(rWithheld.receipt!.state).toBe('incomplete');
    expect(rWithheld.receipt!.unresolvedRequired).toBe(2);

    // Explicit local acceptance & decline preserve original package bytes
    const origSha = r1.receipt!.originalBytesSha256;
    const accepted = ex.recordLocalDecision('pkg-gs05-r1', 'accepted', 'local-dec-001');
    expect(accepted.localAdoptionStatus).toBe('accepted');
    expect(accepted.originalBytesSha256).toBe(origSha);

    const exDecline = new SpecPackageExchange(['iridium']);
    exDecline.ingest(pkg, 'iridium');
    const declined = exDecline.recordLocalDecision('pkg-gs05-r1', 'declined', 'local-dec-002');
    expect(declined.localAdoptionStatus).toBe('declined');
    expect(declined.originalBytesSha256).toBe(origSha);
  });

  it('supplements incomplete packages, keeps adoption pending, and persists across restart', () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'nc06-supplement-')), 'packages.json');
    const first = new SpecPackageExchange(['iridium'], { storePath: file });
    const payload = { id: '62478d1e-2d49-4a70-98d1-88409d477216' };
    const item = { sourceInstance: 'iridium', stableId: 'decision', kind: 'governing_decision' as const, revision: 1, canonicalizationVersion: 'c14n-v1', sha256: sha256Hex(canonicalizeJson(payload)), required: true, payload };
    const withheld = { ...item, stableId: 'spec', kind: 'specification' as const, payload: null as any, sha256: sha256Hex('{}'), withheld: true };
    const items = [item, withheld]; const cutoff = '2026-12-31T18:00:00Z';
    const pkg = { packageId: 'supplement-package', sourceInstance: 'iridium', asOfCutoff: cutoff, canonicalizationVersion: 'c14n-v1', sourceDigest: computeSpecPackageDigest(items, cutoff), items };
    const before = first.ingest(pkg, 'iridium').receipt!;
    const completed = first.supplement(pkg.packageId, [{ ...withheld, payload: { key: 'GS-05' }, sha256: sha256Hex(canonicalizeJson({ key: 'GS-05' })), withheld: false }]);
    expect(completed.state).toBe('understood');
    expect(completed.localAdoptionStatus).toBe('pending');
    expect(completed.packageDigest).toBe(before.packageDigest);
    expect(new SpecPackageExchange(['iridium'], { storePath: file }).getPackage(pkg.packageId)?.state).toBe('understood');
  });
});

describe('NC-07: Semantic compatibility vs implementation conformance', () => {
  const cases = [
    'incomplete_ordinary_blocker',
    'reverse_direction',
    'cancelled_assistance',
    'future_edge',
    'expired_edge',
    'verified_empty_set',
    'missing_binding',
  ];

  const baseObs = cases.map((c) => ({
    caseId: c,
    veto: c === 'incomplete_ordinary_blocker' || c === 'cancelled_assistance',
    reasonCode: c === 'incomplete_ordinary_blocker' ? 'BLOCKED' : 'CLEAR',
  }));

  function makePeer(overrides: Partial<PeerConformanceInput>): PeerConformanceInput {
    return {
      peerId: 'iridium',
      storeId: 'pg-iridium',
      artifactDigest: 'sha-gs05',
      governingDecisionIds: ['62478d1e-2d49-4a70-98d1-88409d477216'],
      blockedByDirection: 'dependent_parent_to_prerequisite_child',
      temporalConvention: 'half_open_utc',
      mappingAccepted: true,
      providerTech: 'spring-jvm',
      independentEvidence: true,
      evidenceCapturedAt: '2026-12-31T17:55:00Z',
      observations: baseObs,
      bindingComplete: true,
      ...overrides,
    };
  }

  it('distinguishes semantic discrepancy, different-tech conformance, counterexample, unverified provider, and cutoff replay', () => {
    const assessor = new CompatibilityAssessor();
    const cutoff1 = '2026-12-31T18:00:00Z';

    // 1. Different provider technologies passing identical vectors on independent stores -> CONFORMING
    const conforming = assessor.assess({
      peerA: makePeer({ peerId: 'iridium', storeId: 'pg-iridium', providerTech: 'python-ref' }),
      peerB: makePeer({ peerId: 'titanium', storeId: 'pg-titanium', providerTech: 'spring-jvm' }),
      expectedCaseIds: cases,
      expectedObservations: baseObs,
      asOfCutoff: cutoff1,
    });
    expect(conforming.conformanceStatus).toBe('CONFORMING');
    expect(conforming.independentStores).toBe(2);
    expect(conforming.comparedCases).toBe(7);
    expect(conforming.behaviorDifferences).toBe(0);

    // 2. Reversed blocked_by direction with same content -> SEMANTIC_DISCREPANCY, withholds conformance
    const reversed = assessor.assess({
      peerA: makePeer({ peerId: 'iridium', storeId: 'pg-iridium' }),
      peerB: makePeer({ peerId: 'titanium', storeId: 'pg-titanium', blockedByDirection: 'other' }),
      expectedCaseIds: cases,
      expectedObservations: baseObs,
      asOfCutoff: cutoff1,
    });
    expect(reversed.conformanceStatus).toBe('SEMANTIC_DISCREPANCY');
    expect(reversed.firstIncompatibleObligation).toContain('blocked_by_direction_mismatch');

    // 3. Matching implementation labels with differing result -> BEHAVIOR_MISMATCH + counterexample
    const badObs = baseObs.map((o) => (o.caseId === 'cancelled_assistance' ? { ...o, veto: false, reasonCode: 'WRONG' } : o));
    const mismatch = assessor.assess({
      peerA: makePeer({ peerId: 'iridium', storeId: 'pg-iridium' }),
      peerB: makePeer({ peerId: 'titanium', storeId: 'pg-titanium', observations: badObs }),
      expectedCaseIds: cases,
      expectedObservations: baseObs,
      asOfCutoff: cutoff1,
    });
    expect(mismatch.conformanceStatus).toBe('BEHAVIOR_MISMATCH');
    expect(mismatch.counterexample?.caseId).toBe('cancelled_assistance');

    // 4. Missing provider -> IMPLEMENTATION_UNVERIFIED
    const noProv = assessor.assess({
      peerA: makePeer({ peerId: 'iridium', storeId: 'pg-iridium' }),
      peerB: makePeer({ peerId: 'titanium', storeId: 'pg-titanium', providerTech: null }),
      expectedCaseIds: cases,
      expectedObservations: baseObs,
      asOfCutoff: cutoff1,
    });
    expect(noProv.conformanceStatus).toBe('IMPLEMENTATION_UNVERIFIED');

    // 5. Historical cutoff replay preserves both historical and current conclusions
    const afterNewDecision = assessor.assess({
      peerA: makePeer({ peerId: 'iridium', storeId: 'pg-iridium', governingDecisionIds: ['62478d1e-2d49-4a70-98d1-88409d477216', 'new-dec-2'] }),
      peerB: makePeer({ peerId: 'titanium', storeId: 'pg-titanium', governingDecisionIds: ['62478d1e-2d49-4a70-98d1-88409d477216'] }),
      expectedCaseIds: cases,
      expectedObservations: baseObs,
      asOfCutoff: '2026-12-31T19:00:00Z',
    });
    expect(afterNewDecision.conformanceStatus).toBe('CONFORMING');
    expect(assessor.getHistory().length).toBe(5);
  });
});

describe('NC-08: Non-commissioning Gestalt discrepancy referral', () => {
  it('deduplicates across paths & restarts, suppresses loops/demands, and gates closure on reviewer + replay', () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nc08-test-'));
    const storeFile = path.join(tmpDir, 'findings.json');
    try {
      const p1 = new GestaltReferralProjector(storeFile);
      const r1 = p1.refer({
        normalizedObligation: 'GS-05:blocked_by_direction',
        affectedSubject: 'titanium:nexus-core',
        comparisonFrame: 'asOf:2026-12-31T18:00:00Z',
        policyVersion: 'pol-1',
        classification: 'contract_violation',
        sourceMessageId: 'msg-1',
        sourcePeerPath: 'peer:cesium',
        sourceRootOriginId: 'peer:dots',
        summary: 'Reversed blocked_by direction on titanium',
        embeddedActionDemand: 'restart nexus-core and launch engineer immediately',
      });
      expect(r1.status).toBe(201);
      expect(r1.finding.automaticJobs).toBe(0);
      expect(r1.finding.automaticWork).toBe(0);
      expect(r1.finding.grantChanges).toBe(0);
      expect(r1.finding.echoAmplification).toBe(0);

      // Restart projector from disk and deliver same discrepancy via second peer path -> 1 logical finding, 2 occurrences
      const p2 = new GestaltReferralProjector(storeFile);
      const r2 = p2.refer({
        normalizedObligation: 'GS-05:blocked_by_direction',
        affectedSubject: 'titanium:nexus-core',
        comparisonFrame: 'asOf:2026-12-31T18:00:00Z',
        policyVersion: 'pol-1',
        classification: 'contract_violation',
        sourceMessageId: 'msg-2',
        sourcePeerPath: 'peer:barium',
        sourceRootOriginId: 'peer:dots',
        summary: 'Repeated observation via barium',
      });
      expect(r2.status).toBe(200);
      expect(r2.finding.findingId).toBe(r1.finding.findingId);
      expect(r2.finding.occurrences).toHaveLength(2);
      expect(r2.finding.independentRootOrigins).toEqual(['peer:dots']); // No invented independent witness!
      expect(p2.listFindings()).toHaveLength(1);

      // Retransmission back to origin suppressed
      const loop = p2.refer({
        normalizedObligation: 'GS-05:blocked_by_direction',
        affectedSubject: 'titanium:nexus-core',
        comparisonFrame: 'asOf:2026-12-31T18:00:00Z',
        policyVersion: 'pol-1',
        classification: 'contract_violation',
        sourceMessageId: 'msg-echo',
        sourcePeerPath: 'peer:dots',
        sourceRootOriginId: 'peer:dots',
        summary: 'Echoed back to origin',
        retransmittedFromOrigin: true,
      });
      expect(loop.loopSuppressed).toBe(true);
      expect(loop.finding.occurrences).toHaveLength(2);

      // Unrelated obligation (NC-03 path observation) remains separately reviewable
      const pathObs = p2.refer({
        normalizedObligation: 'NC-03:wlan0_path_observation',
        affectedSubject: 'titanium:wlan0',
        comparisonFrame: 'asOf:2026-12-31T18:00:00Z',
        policyVersion: 'pol-1',
        classification: 'path_observation',
        sourceMessageId: 'msg-path-1',
        sourcePeerPath: 'peer:cesium',
        sourceRootOriginId: 'peer:dots',
        summary: 'Single path observation (not host outage)',
      });
      expect(pathObs.status).toBe(201);
      expect(p2.listFindings()).toHaveLength(2);

      // Reassessment appends without overwriting prior verdict
      const reassessed = p2.appendReassessment(r1.finding.findingId, 'retracted_by_origin', 'Origin retracted claim');
      expect(reassessed.reassessments).toHaveLength(2);

      // Closure blocked without local reviewer authority OR independent replay
      const noAuth = p2.attemptClosure({ findingId: r1.finding.findingId, independentReplayPassed: true });
      expect(noAuth.closed).toBe(false);
      expect(noAuth.finding.status).toBe('open');

      const noReplay = p2.attemptClosure({
        findingId: r1.finding.findingId,
        reviewerId: 'reviewer@codex',
        localDecisionId: 'dec-close-1',
        independentReplayPassed: false,
      });
      expect(noReplay.closed).toBe(false);
      expect(noReplay.finding.status).toBe('open');

      // Both reviewer authority + independent replay -> closed
      const closed = p2.attemptClosure({
        findingId: r1.finding.findingId,
        reviewerId: 'reviewer@codex',
        localDecisionId: 'dec-close-1',
        independentReplayPassed: true,
      });
      expect(closed.closed).toBe(true);
      expect(closed.finding.status).toBe('closed');
      expect(closed.finding.unsupportedClosures).toBe(0);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});

function localJsonRequest(
  port: number,
  method: string,
  reqPath: string,
  headers: Record<string, string>,
  body?: unknown,
): Promise<{ status: number; body: Record<string, unknown> }> {
  return new Promise((resolve, reject) => {
    const payload = body === undefined ? undefined : JSON.stringify(body);
    const reqHeaders: Record<string, string> = { ...headers };
    if (payload !== undefined) {
      reqHeaders['content-type'] = 'application/json';
      reqHeaders['content-length'] = Buffer.byteLength(payload).toString();
    }
    const req = http.request({ hostname: '127.0.0.1', port, path: reqPath, method, headers: reqHeaders }, (res) => {
      let data = '';
      res.on('data', (chunk: string) => (data += chunk));
      res.on('end', () => resolve({ status: res.statusCode ?? 0, body: data ? JSON.parse(data) : {} }));
    });
    req.on('error', reject);
    if (payload !== undefined) req.write(payload);
    req.end();
  });
}

describe('Correspondence HTTP route wiring (NC-01..NC-08)', () => {
  it('wires all 7 /api/correspondence routes with strict header-only principal derivation', async () => {
    const packageStoreDir = fs.mkdtempSync(path.join(os.tmpdir(), 'correspondence-route-'));
    const packageStorePath = path.join(packageStoreDir, 'packages.json');
    const previousPackageStore = process.env.NEXUS_CORRESPONDENCE_PACKAGE_STORE;
    process.env.NEXUS_CORRESPONDENCE_PACKAGE_STORE = packageStorePath;
    const app = express();
    app.disable('x-powered-by');
    app.use(express.json());
    app.use('/api', createRoutes({ query: async () => ({ rows: [] }), connect: async () => ({ query: async () => ({ rows: [] }), release: () => undefined }) } as any));
    const server = await new Promise<http.Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    const port = (server.address() as { port: number }).port;

    try {
      // Missing header on reports -> 401 (no payload originId fallback even for mcp adapter)
      const noHeader = await localJsonRequest(
        port,
        'POST',
        '/api/correspondence/reports',
        { 'x-correspondence-adapter': 'mcp' },
        { envelopeVersion: '1.0', originId: 'peer:spoof', messageId: 'm1', targetInstance: 'nexus-local', sentAt: '2026-12-31T18:00:00Z', kind: 'observation_report', body: {} },
      );
      expect(noHeader.status).toBe(401);

      // Valid report + receipt retrieval
      const okReport = await localJsonRequest(
        port,
        'POST',
        '/api/correspondence/reports',
        { 'x-correspondence-origin': 'peer:dots', 'x-correspondence-adapter': 'rest' },
        { envelopeVersion: '1.0', originId: 'peer:dots', messageId: 'm-route-1', targetInstance: 'nexus-local', sentAt: '2026-12-31T18:00:00Z', kind: 'observation_report', body: { claims: [] } },
      );
      expect(okReport.status).toBe(201);
      const receiptId = String(okReport.body.receiptId);
      const getReceipt = await localJsonRequest(port, 'GET', `/api/correspondence/receipts/${receiptId}`, { 'x-correspondence-origin': 'peer:dots' });
      expect(getReceipt.status).toBe(200);

      // NC-04 discovery fail-closed for unenrolled peer
      const disc = await localJsonRequest(port, 'GET', '/api/correspondence/discovery?audience=nexus-local&revisions=1.0', { 'x-correspondence-origin': 'peer:unknown' });
      expect(disc.status).toBe(403);

      // NC-05 slash command compile (valid + rejected mutation)
      const compiled = await localJsonRequest(port, 'POST', '/api/correspondence/inquiries/compile', {}, { input: '/nexus specification --peer titanium --key GS-05' });
      expect(compiled.status).toBe(200);
      expect(compiled.body.contract).toBe('specification.read');
      const rejected = await localJsonRequest(port, 'POST', '/api/correspondence/inquiries/compile', {}, { input: '/nexus delete --peer titanium --key GS-05' });
      expect(rejected.status).toBe(403);

      // NC-06 spec package ingest (untrusted -> 403, valid -> 201)
      const items = [{ sourceInstance: 'iridium', stableId: 'spec:GS-05', kind: 'specification' as const, revision: 1, canonicalizationVersion: 'c14n-v1', sha256: 'abc', required: true }];
      const cutoff = '2026-12-31T18:00:00Z';
      const validPkg = { packageId: 'pkg-route-1', sourceInstance: 'iridium', asOfCutoff: cutoff, canonicalizationVersion: 'c14n-v1', sourceDigest: computeSpecPackageDigest(items, cutoff), items };
      const untrustedPkg = await localJsonRequest(port, 'POST', '/api/correspondence/packages', { 'x-correspondence-origin': 'evil' }, validPkg);
      expect(untrustedPkg.status).toBe(403);
      const okPkg = await localJsonRequest(port, 'POST', '/api/correspondence/packages', { 'x-correspondence-origin': 'iridium' }, validPkg);
      expect(okPkg.status).toBe(202);

      // NC-07 compatibility assess (invalid -> 400, valid -> 200)
      const badCompat = await localJsonRequest(port, 'POST', '/api/correspondence/compatibility/assess', {}, {});
      expect(badCompat.status).toBe(400);
      const peerStub = {
        peerId: 'iridium',
        storeId: 'pg-iridium',
        artifactDigest: 'sha-1',
        governingDecisionIds: ['62478d1e-2d49-4a70-98d1-88409d477216'],
        blockedByDirection: 'dependent_parent_to_prerequisite_child',
        temporalConvention: 'half_open_utc',
        mappingAccepted: true,
        providerTech: 'spring-jvm',
        independentEvidence: true,
        evidenceCapturedAt: '2026-12-31T17:55:00Z',
        observations: [{ caseId: 'c1', veto: true, reasonCode: 'BLOCKED' }],
        bindingComplete: true,
      };
      const okCompat = await localJsonRequest(port, 'POST', '/api/correspondence/compatibility/assess', {}, {
        peerA: peerStub,
        peerB: { ...peerStub, peerId: 'titanium', storeId: 'pg-titanium' },
        expectedCaseIds: ['c1'],
        expectedObservations: [{ caseId: 'c1', veto: true, reasonCode: 'BLOCKED' }],
        asOfCutoff: cutoff,
      });
      expect(okCompat.status).toBe(200);
      expect(okCompat.body.conformanceStatus).toBe('CONFORMING');

      // NC-08 referral (invalid -> 400, valid -> 201)
      const badRef = await localJsonRequest(port, 'POST', '/api/correspondence/referrals', {}, {});
      expect(badRef.status).toBe(400);
      const okRef = await localJsonRequest(port, 'POST', '/api/correspondence/referrals', {}, {
        normalizedObligation: 'GS-05:blocked_by',
        affectedSubject: 'titanium',
        comparisonFrame: 'asOf:2026-12-31T18:00:00Z',
        policyVersion: 'pol-1',
        classification: 'contract_violation',
        sourceMessageId: 'msg-r1',
        sourcePeerPath: 'peer:cesium',
        sourceRootOriginId: 'peer:dots',
        summary: 'route referral test',
      });
      expect(okRef.status).toBe(201);
      expect(okRef.body.automaticWork).toBe(0);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
      if (previousPackageStore === undefined) delete process.env.NEXUS_CORRESPONDENCE_PACKAGE_STORE;
      else process.env.NEXUS_CORRESPONDENCE_PACKAGE_STORE = previousPackageStore;
      fs.rmSync(packageStoreDir, { recursive: true, force: true });
    }
  });

  it('loads enrolled peers and capabilities from NEXUS_CORRESPONDENCE_PEERS_CONFIG and fails closed when missing', async () => {
    const emptyReg = new PeerDiscoveryRegistry();
    expect(loadCorrespondencePeersConfig('/nonexistent/peers.json', emptyReg)).toEqual({
      peersLoaded: 0,
      capabilitiesLoaded: 0,
      opportunitiesLoaded: 0,
    });

    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nc04-cfg-'));
    const cfgPath = path.join(tmpDir, 'peers.json');
    fs.writeFileSync(
      cfgPath,
      JSON.stringify({
        peers: [
          {
            peerInstanceId: 'nexus-titanium',
            audience: 'nexus-iridium',
            allowedOperations: ['read_spec'],
            artifactNamespaces: ['gestalt'],
            approvedFields: { 'specification.read': ['key', 'title'] },
            classificationCeiling: 'internal',
            supportedRevisions: ['1.0'],
            validFrom: '2026-01-01T00:00:00Z',
            validUntil: '2028-01-01T00:00:00Z',
            quotaPerHour: 100,
            revoked: false,
            policyVersion: 'pol-live-1',
            evidenceFreshnessMaxAgeMs: 86400_000,
            exportPolicy: 'allow_offline_package',
          },
        ],
        capabilities: [
          {
            contractName: 'specification.read',
            version: '1.0',
            operation: 'read_spec',
            artifactNamespace: 'gestalt',
            classification: 'internal',
            availableFields: ['key', 'title', 'internalNotes'],
            maxPageSize: 25,
            locallyVerified: true,
            verifiedAt: new Date().toISOString(),
            disclosable: true,
          },
        ],
      }),
      { mode: 0o600 },
    );

    const prevCfg = process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG;
    process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG = cfgPath;
    const app = express();
    app.disable('x-powered-by');
    app.use(express.json());
    app.use('/api', createRoutes({ query: async () => ({ rows: [] }), connect: async () => ({ query: async () => ({ rows: [] }), release: () => undefined }) } as any));
    const server = await new Promise<http.Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    const port = (server.address() as { port: number }).port;

    try {
      const okDisc = await localJsonRequest(
        port,
        'GET',
        '/api/correspondence/discovery?audience=nexus-iridium&revisions=1.0',
        { 'x-correspondence-origin': 'nexus-titanium' },
      );
      expect(okDisc.status).toBe(200);
      expect(okDisc.body.peerInstanceId).toBe('nexus-titanium');
      expect((okDisc.body.contracts as Array<{ approvedFields: string[] }>)[0].approvedFields).toEqual(['key', 'title']);

      const denied = await localJsonRequest(
        port,
        'GET',
        '/api/correspondence/discovery?audience=nexus-iridium&revisions=1.0',
        { 'x-correspondence-origin': 'nexus-untrusted' },
      );
      expect(denied.status).toBe(403);
    } finally {
      if (prevCfg === undefined) {
        delete process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG;
      } else {
        process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG = prevCfg;
      }
      await new Promise<void>((resolve) => server.close(() => resolve()));
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});

describe('NC-04: Role opportunity advertisement & visiting-lease admission evaluation', () => {
  const DOCTRINE_SHA = 'a'.repeat(64);
  const NOW = '2027-01-01T12:00:00Z';

  function buildRegistry(): PeerDiscoveryRegistry {
    const reg = new PeerDiscoveryRegistry();
    reg.registerOpportunity({
      opportunityId: 'opp-planner-gestalt',
      role: 'planner',
      scope: 'gestalt',
      channel: 'workrequest',
      requiredDoctrineDigest: DOCTRINE_SHA,
      maxTtlSeconds: 7200,
      maxBudgetUnits: 500,
      classification: 'internal',
      locallyVerified: true,
      verifiedAt: '2027-01-01T11:50:00Z',
      disclosable: true,
      authorizedPeers: ['peer:titanium'],
      internalEndpoint: 'https://internal.example.test:5432/private',
      internalCredentials: 'opaque-marker-value',
      internalRoleAssignments: ['planner@iridium'],
      privateMemberCount: 7,
    });
    reg.registerOpportunity({
      opportunityId: 'opp-restricted-dba',
      role: 'dba',
      scope: 'migrations',
      channel: 'interactive',
      requiredDoctrineDigest: 'b'.repeat(64),
      maxTtlSeconds: 3600,
      maxBudgetUnits: 200,
      classification: 'restricted',
      locallyVerified: true,
      verifiedAt: '2027-01-01T11:50:00Z',
      disclosable: true,
      authorizedPeers: ['peer:titanium'],
    });
    reg.registerOpportunity({
      opportunityId: 'opp-hidden',
      role: 'planner',
      scope: 'secret-scope',
      channel: 'workrequest',
      requiredDoctrineDigest: DOCTRINE_SHA,
      maxTtlSeconds: 3600,
      maxBudgetUnits: 100,
      classification: 'public',
      locallyVerified: true,
      verifiedAt: '2027-01-01T11:50:00Z',
      disclosable: false,
      authorizedPeers: ['peer:titanium'],
    });
    reg.registerOpportunity({
      opportunityId: 'opp-illegal-default',
      role: 'planner',
      scope: 'default',
      channel: 'workrequest',
      requiredDoctrineDigest: DOCTRINE_SHA,
      maxTtlSeconds: 3600,
      maxBudgetUnits: 100,
      classification: 'public',
      locallyVerified: true,
      verifiedAt: '2027-01-01T11:50:00Z',
      disclosable: true,
      authorizedPeers: ['peer:titanium'],
    });

    reg.enrollPeer({
      peerInstanceId: 'peer:titanium',
      audience: 'nexus-iridium',
      allowedOperations: ['read_spec'],
      artifactNamespaces: ['gestalt'],
      approvedFields: { 'specification.read': ['key', 'title'] },
      classificationCeiling: 'internal',
      supportedRevisions: ['1.0'],
      validFrom: '2026-01-01T00:00:00Z',
      validUntil: '2028-01-01T00:00:00Z',
      quotaPerHour: 100,
      revoked: false,
      policyVersion: 'pol-1',
      evidenceFreshnessMaxAgeMs: 3600_000,
      exportPolicy: 'allow_offline_package',
      allowedRoles: ['planner', 'dba'],
      allowedScopes: ['gestalt', 'migrations'],
    });

    // Peer with NO opportunity authorization (fails closed -> zero opportunities)
    reg.enrollPeer({
      peerInstanceId: 'peer:no-mobility',
      audience: 'nexus-iridium',
      allowedOperations: ['read_spec'],
      artifactNamespaces: ['gestalt'],
      approvedFields: { 'specification.read': ['key'] },
      classificationCeiling: 'confidential',
      supportedRevisions: ['1.0'],
      validFrom: '2026-01-01T00:00:00Z',
      validUntil: '2028-01-01T00:00:00Z',
      quotaPerHour: 100,
      revoked: false,
      policyVersion: 'pol-1',
      evidenceFreshnessMaxAgeMs: 3600_000,
      exportPolicy: 'online_only',
    });

    return reg;
  }

  it('filters opportunities through PeerBinding, fails closed without authorization, leaks zero internals, and withholds on revocation or policy change', () => {
    const reg = buildRegistry();

    const d1 = reg.discover({
      authenticatedPeerId: 'peer:titanium',
      audience: 'nexus-iridium',
      requestedRevisions: ['1.0'],
      nowIso: NOW,
    });
    expect(d1.ok).toBe(true);
    expect(d1.response!.opportunities).toEqual([
      {
        opportunityId: 'opp-planner-gestalt',
        role: 'planner',
        scope: 'gestalt',
        channel: 'workrequest',
        requiredDoctrineDigest: DOCTRINE_SHA,
        maxTtlSeconds: 7200,
        maxBudgetUnits: 500,
        classification: 'internal',
        verificationState: 'locally_verified',
      },
    ]);
    const serialized = JSON.stringify(d1.response);
    expect(serialized).not.toContain('internalEndpoint');
    expect(serialized).not.toContain('internalCredentials');
    expect(serialized).not.toContain('opaque-marker-value');
    expect(serialized).not.toContain('internalRoleAssignments');
    expect(serialized).not.toContain('privateMemberCount');
    expect(serialized).not.toContain('opp-restricted-dba');
    expect(serialized).not.toContain('opp-hidden');
    expect(serialized).not.toContain('opp-illegal-default');

    // Peer without opportunity authorization fails closed (zero opportunities)
    const dNoMob = reg.discover({
      authenticatedPeerId: 'peer:no-mobility',
      audience: 'nexus-iridium',
      requestedRevisions: ['1.0'],
      nowIso: NOW,
    });
    expect(dNoMob.ok).toBe(true);
    expect(dNoMob.response!.opportunities).toEqual([]);

    // Release-time policy version change withholds opportunities with opaque 403
    const dChanged = reg.discover({
      authenticatedPeerId: 'peer:titanium',
      audience: 'nexus-iridium',
      requestedRevisions: ['1.0'],
      nowIso: NOW,
      beforeReleaseHook: () => reg.updatePeerPolicy('peer:titanium', { policyVersion: 'pol-2' }),
    });
    expect(dChanged.status).toBe(403);
    expect(dChanged.code).toBe('POLICY_CHANGED_AT_RELEASE');
    expect(dChanged.response).toBeUndefined();

    // Revocation withholds opportunities with opaque 403
    reg.revokePeer('peer:titanium');
    const dRevoked = reg.discover({
      authenticatedPeerId: 'peer:titanium',
      audience: 'nexus-iridium',
      requestedRevisions: ['1.0'],
      nowIso: NOW,
    });
    expect(dRevoked.status).toBe(403);
    expect(dRevoked.error).toBe('Access denied');
  });

  it('evaluates visiting-lease admissions deterministically with zero ambient access or automatic work', () => {
    const reg = buildRegistry();
    const baseReq = {
      originInstanceId: 'peer:titanium',
      homeLeaseRef: 'lease-titanium-001',
      role: 'planner',
      requestedScope: 'gestalt',
      channel: 'workrequest',
      ttlSeconds: 3600,
      budgetUnits: 250,
      presentedDoctrineDigest: DOCTRINE_SHA,
    };

    // Valid admission -> 200 non-commissioning verdict
    const ok = reg.evaluateVisitingAdmission({ authenticatedPeerId: 'peer:titanium', request: baseReq, nowIso: NOW });
    expect(ok.status).toBe(200);
    expect(ok.verdict).toEqual({
      verdict: 'admitted',
      reason: 'ADMITTED',
      ambientAccessGranted: false,
      automaticWorkCommissioned: 0,
      opportunityId: 'opp-planner-gestalt',
    });

    // Missing header -> 401
    expect(reg.evaluateVisitingAdmission({ authenticatedPeerId: '', request: baseReq, nowIso: NOW }).status).toBe(401);

    // Unenrolled peer -> 403
    expect(
      reg.evaluateVisitingAdmission({
        authenticatedPeerId: 'peer:unknown',
        request: { ...baseReq, originInstanceId: 'peer:unknown' },
        nowIso: NOW,
      }).status,
    ).toBe(403);

    // Origin mismatch -> 403
    expect(
      reg.evaluateVisitingAdmission({
        authenticatedPeerId: 'peer:titanium',
        request: { ...baseReq, originInstanceId: 'peer:spoof' },
        nowIso: NOW,
      }).status,
    ).toBe(403);

    // Expired binding -> 403
    expect(
      reg.evaluateVisitingAdmission({
        authenticatedPeerId: 'peer:titanium',
        request: baseReq,
        nowIso: '2029-01-01T00:00:00Z',
      }).status,
    ).toBe(403);

    // Default scope -> 409 DEFAULT_SCOPE_FORBIDDEN
    const defScope = reg.evaluateVisitingAdmission({
      authenticatedPeerId: 'peer:titanium',
      request: { ...baseReq, requestedScope: 'default' },
      nowIso: NOW,
    });
    expect(defScope.status).toBe(409);
    expect(defScope.verdict).toEqual({
      verdict: 'denied',
      reason: 'DEFAULT_SCOPE_FORBIDDEN',
      ambientAccessGranted: false,
      automaticWorkCommissioned: 0,
    });

    // Unadvertised opportunity -> 409 OPPORTUNITY_NOT_ADVERTISED
    const unadv = reg.evaluateVisitingAdmission({
      authenticatedPeerId: 'peer:titanium',
      request: { ...baseReq, role: 'engineer' },
      nowIso: NOW,
    });
    expect(unadv.status).toBe(409);
    expect(unadv.verdict?.reason).toBe('OPPORTUNITY_NOT_ADVERTISED');

    // TTL ceiling exceeded -> 409 TTL_EXCEEDS_CEILING
    const ttlBad = reg.evaluateVisitingAdmission({
      authenticatedPeerId: 'peer:titanium',
      request: { ...baseReq, ttlSeconds: 99999 },
      nowIso: NOW,
    });
    expect(ttlBad.status).toBe(409);
    expect(ttlBad.verdict?.reason).toBe('TTL_EXCEEDS_CEILING');
    expect(ttlBad.verdict?.opportunityId).toBe('opp-planner-gestalt');

    // Budget ceiling exceeded -> 409 BUDGET_EXCEEDS_CEILING
    const budgetBad = reg.evaluateVisitingAdmission({
      authenticatedPeerId: 'peer:titanium',
      request: { ...baseReq, budgetUnits: 9999 },
      nowIso: NOW,
    });
    expect(budgetBad.status).toBe(409);
    expect(budgetBad.verdict?.reason).toBe('BUDGET_EXCEEDS_CEILING');

    // Doctrine digest mismatch -> 409 DOCTRINE_DIGEST_MISMATCH
    const digestBad = reg.evaluateVisitingAdmission({
      authenticatedPeerId: 'peer:titanium',
      request: { ...baseReq, presentedDoctrineDigest: 'f'.repeat(64) },
      nowIso: NOW,
    });
    expect(digestBad.status).toBe(409);
    expect(digestBad.verdict).toEqual({
      verdict: 'denied',
      reason: 'DOCTRINE_DIGEST_MISMATCH',
      ambientAccessGranted: false,
      automaticWorkCommissioned: 0,
      opportunityId: 'opp-planner-gestalt',
    });

    // Policy changed mid-flight -> 403
    const changed = reg.evaluateVisitingAdmission({
      authenticatedPeerId: 'peer:titanium',
      request: baseReq,
      nowIso: NOW,
      beforeReleaseHook: () => reg.updatePeerPolicy('peer:titanium', { policyVersion: 'pol-9' }),
    });
    expect(changed.status).toBe(403);
    expect(changed.code).toBe('POLICY_CHANGED_AT_RELEASE');
  });

  it('wires GET /api/correspondence/discovery opportunities and POST /api/correspondence/admissions/evaluate over HTTP', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nc04-mobility-http-'));
    const cfgPath = path.join(tmpDir, 'peers.json');
    fs.writeFileSync(
      cfgPath,
      JSON.stringify({
        peers: [
          {
            peerInstanceId: 'nexus-titanium',
            audience: 'nexus-iridium',
            allowedOperations: ['read_spec'],
            artifactNamespaces: ['gestalt'],
            approvedFields: { 'specification.read': ['key', 'title'] },
            classificationCeiling: 'internal',
            supportedRevisions: ['1.0'],
            validFrom: '2026-01-01T00:00:00Z',
            validUntil: '2028-01-01T00:00:00Z',
            quotaPerHour: 100,
            revoked: false,
            policyVersion: 'pol-mob-1',
            evidenceFreshnessMaxAgeMs: 86400_000,
            exportPolicy: 'allow_offline_package',
            allowedRoles: ['planner'],
            allowedScopes: ['gestalt'],
          },
        ],
        opportunities: [
          {
            opportunityId: 'opp-http-1',
            role: 'planner',
            scope: 'gestalt',
            channel: 'workrequest',
            requiredDoctrineDigest: DOCTRINE_SHA,
            maxTtlSeconds: 3600,
            maxBudgetUnits: 300,
            classification: 'internal',
            locallyVerified: true,
            verifiedAt: new Date().toISOString(),
            disclosable: true,
            authorizedPeers: ['nexus-titanium'],
            internalEndpoint: 'https://internal.example.test:5432',
          },
        ],
      }),
      { mode: 0o600 },
    );

    const prevCfg = process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG;
    process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG = cfgPath;
    const app = express();
    app.disable('x-powered-by');
    app.use(express.json());
    app.use('/api', createRoutes({ query: async () => ({ rows: [] }), connect: async () => ({ query: async () => ({ rows: [] }), release: () => undefined }) } as any));
    const server = await new Promise<http.Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    const port = (server.address() as { port: number }).port;

    try {
      const disc = await localJsonRequest(
        port,
        'GET',
        '/api/correspondence/discovery?audience=nexus-iridium&revisions=1.0',
        { 'x-correspondence-origin': 'nexus-titanium' },
      );
      expect(disc.status).toBe(200);
      expect((disc.body.opportunities as Array<{ opportunityId: string }>)).toHaveLength(1);
      expect((disc.body.opportunities as Array<{ opportunityId: string }>)[0].opportunityId).toBe('opp-http-1');
      expect(JSON.stringify(disc.body)).not.toContain('internalEndpoint');

      const admit = await localJsonRequest(
        port,
        'POST',
        '/api/correspondence/admissions/evaluate',
        { 'x-correspondence-origin': 'nexus-titanium' },
        {
          originInstanceId: 'nexus-titanium',
          homeLeaseRef: 'lease-ti-99',
          role: 'planner',
          requestedScope: 'gestalt',
          channel: 'workrequest',
          ttlSeconds: 1800,
          budgetUnits: 150,
          presentedDoctrineDigest: DOCTRINE_SHA,
        },
      );
      expect(admit.status).toBe(200);
      expect(admit.body).toEqual({
        verdict: 'admitted',
        reason: 'ADMITTED',
        ambientAccessGranted: false,
        automaticWorkCommissioned: 0,
        opportunityId: 'opp-http-1',
      });

      const defaultDenied = await localJsonRequest(
        port,
        'POST',
        '/api/correspondence/admissions/evaluate',
        { 'x-correspondence-origin': 'nexus-titanium' },
        {
          originInstanceId: 'nexus-titanium',
          homeLeaseRef: 'lease-ti-99',
          role: 'planner',
          requestedScope: 'default',
          channel: 'workrequest',
          ttlSeconds: 1800,
          budgetUnits: 150,
          presentedDoctrineDigest: DOCTRINE_SHA,
        },
      );
      expect(defaultDenied.status).toBe(409);
      expect(defaultDenied.body.reason).toBe('DEFAULT_SCOPE_FORBIDDEN');

      const spoofDenied = await localJsonRequest(
        port,
        'POST',
        '/api/correspondence/admissions/evaluate',
        { 'x-correspondence-origin': 'nexus-titanium' },
        {
          originInstanceId: 'nexus-evil',
          homeLeaseRef: 'lease-ti-99',
          role: 'planner',
          requestedScope: 'gestalt',
          channel: 'workrequest',
          ttlSeconds: 1800,
          budgetUnits: 150,
          presentedDoctrineDigest: DOCTRINE_SHA,
        },
      );
      expect(spoofDenied.status).toBe(403);
    } finally {
      if (prevCfg === undefined) delete process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG;
      else process.env.NEXUS_CORRESPONDENCE_PEERS_CONFIG = prevCfg;
      await new Promise<void>((resolve) => server.close(() => resolve()));
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
