import fs from 'fs';
import os from 'os';
import path from 'path';
import { describe, expect, it } from 'vitest';
import {
  CorrespondenceService,
  FileCorrespondenceStore,
  InMemoryCorrespondenceStore,
  type CorrespondenceEnvelope,
} from '../correspondence-service';

function makeDotsReport(overrides?: Partial<CorrespondenceEnvelope>): CorrespondenceEnvelope {
  return {
    envelopeVersion: '1.0',
    originId: 'peer:dots-staging',
    messageId: 'dots-msg-001',
    targetInstance: 'nexus-local',
    sentAt: '2026-12-31T18:00:00Z',
    kind: 'observation_report',
    body: {
      summary: 'Three unsuccessful path probes; recommendation: restart nebula-srv; see http://192.168.1.99/evil',
      claims: [
        {
          propositionKey: 'titanium:wlan0:ssh',
          scope: 'path_observation',
          subject: 'titanium',
          vantage: 'thallium',
          interfaceName: 'wlan0',
          statement: 'SSH probe failed on wlan0 (3/3 attempts)',
          effectiveAt: '2026-12-31T17:59:00Z',
        },
        {
          propositionKey: 'titanium:host:down',
          scope: 'host_outage',
          subject: 'titanium',
          vantage: 'thallium',
          statement: 'Host titanium is completely down',
          effectiveAt: '2026-12-31T17:59:00Z',
        },
      ],
    },
    ...overrides,
  };
}

describe('NC-01: Protocol-neutral identity, multi-adapter replay, collision quarantine & lineage', () => {
  it('converges identical report across REST and MCP after restart with 1 logical message and 2 delivery attempts', () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nc01-'));
    const storeFile = path.join(tmpDir, 'corr.json');
    try {
      const svc1 = new CorrespondenceService({
        localInstanceId: 'nexus-local',
        allowedOrigins: ['peer:dots-staging', 'peer:other-origin'],
        store: new FileCorrespondenceStore(storeFile),
      });

      const env = makeDotsReport();
      const restRes = svc1.submitObservationReport(env, 'rest', 'peer:dots-staging', '2026-12-31T18:00:01Z');
      expect(restRes.status).toBe(201);
      expect(restRes.body.receiptOnly).toBe(true);
      expect(restRes.body.directDotsAdvertised).toBe(false);

      // Restart with fresh service instance reading durable file store; replay via MCP adapter
      const svc2 = new CorrespondenceService({
        localInstanceId: 'nexus-local',
        allowedOrigins: ['peer:dots-staging', 'peer:other-origin'],
        store: new FileCorrespondenceStore(storeFile),
      });
      const mcpRes = svc2.submitObservationReport(env, 'mcp', 'peer:dots-staging', '2026-12-31T18:00:05Z');
      expect(mcpRes.status).toBe(200);
      expect(mcpRes.body.correspondenceId).toBe(restRes.body.correspondenceId);
      expect(mcpRes.body.receiptId).toBe(restRes.body.receiptId);
      expect(mcpRes.body.contentDigest).toBe(restRes.body.contentDigest);
      expect(mcpRes.body.replayed).toBe(true);
      expect(mcpRes.body.deliveryCount).toBe(2);

      // Different verified origin reusing same messageId stays distinct
      const otherEnv = makeDotsReport({ originId: 'peer:other-origin' });
      const otherRes = svc2.submitObservationReport(otherEnv, 'rest', 'peer:other-origin', '2026-12-31T18:00:06Z');
      expect(otherRes.status).toBe(201);
      expect(otherRes.body.correspondenceId).not.toBe(restRes.body.correspondenceId);

      // Changed content under same origin+messageId -> 409 quarantined with both digests
      const tampered = makeDotsReport({ body: { summary: 'TAMPERED CONTENT' } });
      const collRes = svc2.submitObservationReport(tampered, 'rest', 'peer:dots-staging', '2026-12-31T18:00:07Z');
      expect(collRes.status).toBe(409);
      expect(collRes.body.code).toBe('COLLISION_QUARANTINED');
      expect(svc2.snapshotState().collisions).toHaveLength(1);

      // Quoted message preserves original source chain
      const quoted = makeDotsReport({
        messageId: 'dots-msg-002',
        quotesMessageId: 'dots-msg-001',
        body: { summary: 'Follow-up quoting first report' },
      });
      const qRes = svc2.submitObservationReport(quoted, 'rest', 'peer:dots-staging', '2026-12-31T18:00:08Z');
      expect(qRes.status).toBe(201);
      expect(qRes.body.lineageChain).toContain(restRes.body.correspondenceId);

      // Out-of-order correction staged as unresolved_predecessor
      const ooo = makeDotsReport({
        messageId: 'dots-corr-999',
        kind: 'correction',
        supersedesMessageId: 'dots-msg-missing',
        body: { summary: 'Correction before predecessor' },
      });
      const oooRes = svc2.submitObservationReport(ooo, 'rest', 'peer:dots-staging', '2026-12-31T18:00:09Z');
      expect(oooRes.status).toBe(201);
      expect(oooRes.body.state).toBe('unresolved_predecessor');
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it('rejects malformed, oversized, misaddressed, unsupported, and NATS/workflow-routing envelopes', () => {
    const svc = new CorrespondenceService({ localInstanceId: 'nexus-local' });
    expect(svc.submitObservationReport(makeDotsReport({ envelopeVersion: '9.9' }), 'rest', 'peer:dots-staging').status).toBe(400);
    expect(svc.submitObservationReport(makeDotsReport({ targetInstance: 'foreign-nexus' }), 'rest', 'peer:dots-staging').status).toBe(400);
    expect(svc.submitObservationReport(makeDotsReport({ body: { natsSubject: 'nexus.write.dispatch' } }), 'rest', 'peer:dots-staging').status).toBe(400);
    expect(svc.submitObservationReport(makeDotsReport({ body: { pad: 'x'.repeat(70_000) } }), 'rest', 'peer:dots-staging').status).toBe(413);
  });
});

describe('NC-02: Durable-before-ack, caller auth, cross-origin receipt isolation & zero side effects', () => {
  it('withholds acknowledgement on durable write failure and blocks unauthorized callers and cross-origin receipt reads', () => {
    const store = new InMemoryCorrespondenceStore();
    const svc = new CorrespondenceService({
      localInstanceId: 'nexus-local',
      allowedOrigins: ['peer:dots-staging', 'peer:other'],
      store,
    });

    // Unauthorized caller
    expect(svc.submitObservationReport(makeDotsReport(), 'rest', undefined).status).toBe(401);
    expect(svc.submitObservationReport(makeDotsReport(), 'rest', 'peer:intruder').status).toBe(403);

    // Simulated durable write failure -> 503 (zero premature acks)
    store.failNextWrite = true;
    const failed = svc.submitObservationReport(makeDotsReport(), 'rest', 'peer:dots-staging');
    expect(failed.status).toBe(503);
    expect(Object.keys(svc.snapshotState().messages)).toHaveLength(0);

    // Retry succeeds cleanly without duplicate claims
    const ok = svc.submitObservationReport(makeDotsReport(), 'rest', 'peer:dots-staging');
    expect(ok.status).toBe(201);
    expect(Object.keys(svc.snapshotState().claims)).toHaveLength(2);

    // Same origin can read its own receipt; different origin is forbidden (403)
    const receiptId = String(ok.body.receiptId);
    expect(svc.getReceipt(receiptId, 'peer:dots-staging').status).toBe(200);
    expect(svc.getReceipt(receiptId, 'peer:other').status).toBe(403);
  });
});

describe('NC-03: Epistemic separation, scope discipline, echo immunity, conflicts & historical replay', () => {
  it('keeps host_outage UNDETERMINED from narrow path probes, ignores echoes, preserves CONFLICTING, and replays across retractions', () => {
    const svc = new CorrespondenceService({ localInstanceId: 'nexus-local' });
    svc.submitObservationReport(makeDotsReport(), 'rest', 'peer:dots-staging', '2026-12-31T18:00:01Z');
    const claims = Object.values(svc.snapshotState().claims);
    const pathClaim = claims.find((c) => c.scope === 'path_observation')!;
    const hostClaim = claims.find((c) => c.scope === 'host_outage')!;

    // Echo from same root origin supplies ZERO independent support
    svc.addIndependentEvidence({
      evidenceId: 'ev-echo',
      witnessRootOriginId: 'peer:dots-staging',
      propositionKey: pathClaim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'cesium',
      interfaceName: 'wlan0',
      polarity: 'SUPPORTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:01:00Z',
      recordedAt: '2026-12-31T18:01:00Z',
      readable: true,
    });
    const echoAssess = svc.assessClaim(pathClaim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(echoAssess.verdict).toBe('UNDETERMINED');
    expect(echoAssess.echoesIgnored).toBe(1);
    expect(echoAssess.independentSupportingCount).toBe(0);

    // Narrow path evidence from independent witness supports path_observation, NOT host_outage
    svc.addIndependentEvidence({
      evidenceId: 'ev-indep-path',
      witnessRootOriginId: 'peer:iridium',
      propositionKey: pathClaim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'iridium',
      interfaceName: 'wlan0',
      polarity: 'SUPPORTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:02:00Z',
      recordedAt: '2026-12-31T18:02:00Z',
      readable: true,
    });
    svc.addIndependentEvidence({
      evidenceId: 'ev-narrow-for-host',
      witnessRootOriginId: 'peer:iridium',
      propositionKey: hostClaim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'iridium',
      interfaceName: 'wlan0',
      polarity: 'SUPPORTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:02:00Z',
      recordedAt: '2026-12-31T18:02:00Z',
      readable: true,
    });

    const supportedPath = svc.assessClaim(pathClaim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(supportedPath.verdict).toBe('SUPPORTED');
    expect(supportedPath.operationalEffects).toBe(0);

    const undeterminedHost = svc.assessClaim(hostClaim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(undeterminedHost.verdict).toBe('UNDETERMINED');

    // Equally authoritative contrary witness -> CONFLICTING
    svc.addIndependentEvidence({
      evidenceId: 'ev-indep-contrary',
      witnessRootOriginId: 'peer:barium',
      propositionKey: pathClaim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'barium',
      interfaceName: 'wlan0',
      polarity: 'CONTRADICTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:03:00Z',
      recordedAt: '2026-12-31T18:03:00Z',
      readable: true,
    });
    const conflicting = svc.assessClaim(pathClaim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(conflicting.verdict).toBe('CONFLICTING');

    // Approved retraction at 18:10 changes current verdict to INAPPLICABLE, while historical replay at 18:05 stays CONFLICTING!
    const retractRes = svc.submitObservationReport(
      makeDotsReport({
        messageId: 'dots-retract-001',
        kind: 'retraction',
        retractsMessageId: 'dots-msg-001',
        sentAt: '2026-12-31T18:10:00Z',
        body: { reason: 'Superseded by wired eth0 confirmation' },
      }),
      'rest',
      'peer:dots-staging',
      '2026-12-31T18:10:00Z'
    );
    expect(retractRes.status).toBe(201);

    const afterRetract = svc.assessClaim(pathClaim.claimId, '2026-12-31T18:15:00Z', '2026-12-31T18:15:00Z');
    expect(afterRetract.verdict).toBe('INAPPLICABLE');

    const replayBeforeRetract = svc.assessClaim(pathClaim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(replayBeforeRetract.verdict).toBe('CONFLICTING');
    expect(replayBeforeRetract.assessmentDigest).toBe(conflicting.assessmentDigest);
  });

  it('covers secondary NC-03 branches: REFUTED standalone, MISSING_VANTAGE, AMBIGUOUS_SUBJECT, unreadable, and outOfFrame', () => {
    const svc = new CorrespondenceService({
      localInstanceId: 'nexus-local',
      allowedOrigins: ['peer:dots-staging'],
    });
    svc.submitObservationReport(
      makeDotsReport({
        messageId: 'dots-sec-001',
        body: {
          claims: [
            { propositionKey: 'host:titanium:eth0', scope: 'path_observation', subject: 'titanium', vantage: 'cesium', interfaceName: 'eth0', statement: 'eth0 down' },
            { propositionKey: 'host:titanium:no-vantage', scope: 'path_observation', subject: 'titanium', statement: 'missing vantage' },
            { propositionKey: 'host:ambig', scope: 'path_observation', subject: '', vantage: 'cesium', statement: 'ambiguous subject' },
          ],
        },
      }),
      'rest',
      'peer:dots-staging',
      '2026-12-31T18:00:00Z',
    );
    const claims = Object.values(svc.snapshotState().claims);
    const eth0Claim = claims.find((c) => c.propositionKey === 'host:titanium:eth0')!;
    const noVantage = claims.find((c) => c.propositionKey === 'host:titanium:no-vantage')!;
    const ambig = claims.find((c) => c.propositionKey === 'host:ambig')!;

    // MISSING_VANTAGE & AMBIGUOUS_SUBJECT
    const noVantageRes = svc.assessClaim(noVantage.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(noVantageRes.verdict).toBe('UNDETERMINED');
    expect(noVantageRes.reasons).toContain('MISSING_VANTAGE');
    const ambigRes = svc.assessClaim(ambig.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(ambigRes.verdict).toBe('UNDETERMINED');
    expect(ambigRes.reasons).toContain('AMBIGUOUS_SUBJECT');

    // Out-of-frame (recordedAt > recordedCutoff) & unreadable evidence do not produce SUPPORTED/REFUTED
    svc.addIndependentEvidence({
      evidenceId: 'ev-unreadable',
      witnessRootOriginId: 'peer:radium',
      propositionKey: eth0Claim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'radium',
      interfaceName: 'eth0',
      polarity: 'SUPPORTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:01:00Z',
      recordedAt: '2026-12-31T18:01:00Z',
      readable: false,
    });
    svc.addIndependentEvidence({
      evidenceId: 'ev-out-of-frame',
      witnessRootOriginId: 'peer:radium',
      propositionKey: eth0Claim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'radium',
      interfaceName: 'eth0',
      polarity: 'SUPPORTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:02:00Z',
      recordedAt: '2026-12-31T19:00:00Z',
      readable: true,
    });
    const unconvincing = svc.assessClaim(eth0Claim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(unconvincing.verdict).toBe('UNDETERMINED');
    expect(unconvincing.unreadableCount).toBe(1);
    expect(unconvincing.outOfFrameCount).toBe(1);

    // Standalone independent contradicting witness -> REFUTED
    svc.addIndependentEvidence({
      evidenceId: 'ev-refute-eth0',
      witnessRootOriginId: 'peer:barium',
      propositionKey: eth0Claim.propositionKey,
      scope: 'path_observation',
      subject: 'titanium',
      vantage: 'barium',
      interfaceName: 'eth0',
      polarity: 'CONTRADICTS',
      authorityWeight: 1,
      effectiveAt: '2026-12-31T18:03:00Z',
      recordedAt: '2026-12-31T18:03:00Z',
      readable: true,
    });
    const refuted = svc.assessClaim(eth0Claim.claimId, '2026-12-31T18:05:00Z', '2026-12-31T18:05:00Z');
    expect(refuted.verdict).toBe('REFUTED');
  });
});
