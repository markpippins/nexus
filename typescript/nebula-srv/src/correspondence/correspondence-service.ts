import crypto from 'crypto';
import fs from 'fs';
import path from 'path';

export type AdapterKind = 'rest' | 'mcp' | 'file';
export type EnvelopeKind = 'observation_report' | 'correction' | 'retraction' | 'inquiry' | 'inquiry_response';
export type ReceiptState = 'stored' | 'replayed' | 'quarantined_collision' | 'unresolved_predecessor';
export type AssessmentVerdict = 'SUPPORTED' | 'REFUTED' | 'UNDETERMINED' | 'CONFLICTING' | 'INAPPLICABLE';

export interface CorrespondenceEnvelope {
  envelopeVersion: string;
  originId: string;
  messageId: string;
  targetInstance: string;
  sentAt: string;
  kind: EnvelopeKind;
  classification?: string;
  quotesMessageId?: string;
  supersedesMessageId?: string;
  retractsMessageId?: string;
  body: Record<string, unknown>;
}

export interface DeliveryAttempt {
  attemptId: string;
  adapter: AdapterKind;
  receivedAt: string;
  callerOrigin: string;
}

export interface CorrespondenceReceipt {
  correspondenceId: string;
  receiptId: string;
  originId: string;
  messageId: string;
  contentDigest: string;
  state: ReceiptState;
  receiptOnly: true;
  replayed: boolean;
  deliveryCount: number;
  recordedAt: string;
  lineageChain: string[];
  directDotsAdvertised: false;
}

export interface StoredMessageRecord {
  correspondenceId: string;
  receiptId: string;
  originId: string;
  messageId: string;
  targetInstance: string;
  sentAt: string;
  kind: EnvelopeKind;
  classification: string;
  contentDigest: string;
  state: ReceiptState;
  quotesMessageId?: string;
  supersedesMessageId?: string;
  retractsMessageId?: string;
  lineageChain: string[];
  body: Record<string, unknown>;
  deliveries: DeliveryAttempt[];
  recordedAt: string;
}

export interface CollisionRecord {
  collisionId: string;
  originId: string;
  messageId: string;
  existingDigest: string;
  incomingDigest: string;
  detectedAt: string;
  adapter: AdapterKind;
}

export interface AttributedCandidateClaim {
  claimId: string;
  correspondenceId: string;
  sourceRootOriginId: string;
  propositionKey: string;
  scope: 'path_observation' | 'host_outage' | 'capability_declaration' | 'general';
  subject: string;
  vantage?: string;
  interfaceName?: string;
  statement: string;
  effectiveAt: string;
  recordedAt: string;
  retractedAt?: string;
  retractedByCorrespondenceId?: string;
}

export interface IndependentEvidence {
  evidenceId: string;
  witnessRootOriginId: string;
  sourceCorrespondenceId?: string;
  propositionKey: string;
  scope: 'path_observation' | 'host_outage' | 'capability_declaration' | 'general';
  subject: string;
  vantage?: string;
  interfaceName?: string;
  polarity: 'SUPPORTS' | 'CONTRADICTS';
  authorityWeight: number;
  effectiveAt: string;
  recordedAt: string;
  readable: boolean;
}

export interface FramedAssessment {
  claimId: string;
  propositionKey: string;
  verdict: AssessmentVerdict;
  validAt: string;
  recordedCutoff: string;
  independentSupportingCount: number;
  independentContraryCount: number;
  echoesIgnored: number;
  outOfFrameCount: number;
  unreadableCount: number;
  reasons: string[];
  operationalEffects: 0;
  assessmentDigest: string;
}

export interface IntakeResult {
  status: number;
  body: Record<string, unknown>;
}

export interface DurableStoreState {
  messages: Record<string, StoredMessageRecord>;
  receiptIndex: Record<string, string>;
  collisions: CollisionRecord[];
  claims: Record<string, AttributedCandidateClaim>;
  evidence: IndependentEvidence[];
}

export interface CorrespondenceStoragePort {
  load(): DurableStoreState;
  save(state: DurableStoreState): void;
}

export class InMemoryCorrespondenceStore implements CorrespondenceStoragePort {
  private state: DurableStoreState = emptyState();
  public failNextWrite = false;

  load(): DurableStoreState {
    return JSON.parse(JSON.stringify(this.state)) as DurableStoreState;
  }

  save(state: DurableStoreState): void {
    if (this.failNextWrite) {
      this.failNextWrite = false;
      throw new Error('SIMULATED_DURABLE_WRITE_FAILURE');
    }
    this.state = JSON.parse(JSON.stringify(state)) as DurableStoreState;
  }
}

export class FileCorrespondenceStore implements CorrespondenceStoragePort {
  constructor(private readonly filePath: string) {}

  load(): DurableStoreState {
    if (!fs.existsSync(this.filePath)) {
      return emptyState();
    }
    return JSON.parse(fs.readFileSync(this.filePath, 'utf-8')) as DurableStoreState;
  }

  save(state: DurableStoreState): void {
    fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
    const tmp = `${this.filePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(state, null, 2), { mode: 0o600 });
    fs.renameSync(tmp, this.filePath);
  }
}

function emptyState(): DurableStoreState {
  return { messages: {}, receiptIndex: {}, collisions: [], claims: {}, evidence: [] };
}

const MAX_ENVELOPE_BYTES = 65_536;
const SUPPORTED_VERSIONS = new Set(['1.0']);
const ALLOWED_KINDS = new Set<EnvelopeKind>([
  'observation_report',
  'correction',
  'retraction',
  'inquiry',
  'inquiry_response',
]);
const FORBIDDEN_ROUTING_PATTERN = /(nats:\/\/|nexus\.write\.|workflow\.|workrequest\.dispatch|subject\s*:)/i;

export function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return '[' + value.map(canonicalJson).join(',') + ']';
  }
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj).sort();
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + canonicalJson(obj[k])).join(',') + '}';
}

export function sha256Hex(input: string): string {
  return crypto.createHash('sha256').update(input, 'utf8').digest('hex');
}

function identityKey(originId: string, messageId: string): string {
  return `${originId}::${messageId}`;
}

/**
 * Shared Correspondence Service implementing NC-01, NC-02, and NC-03.
 * Zero outbound dereferencing, zero workflow dispatch, zero implicit operational effects.
 */
export class CorrespondenceService {
  private readonly localInstanceId: string;
  private readonly allowedOrigins: Set<string>;
  private readonly store: CorrespondenceStoragePort;

  constructor(opts?: {
    localInstanceId?: string;
    allowedOrigins?: string[];
    store?: CorrespondenceStoragePort;
  }) {
    this.localInstanceId = opts?.localInstanceId ?? 'nexus-local';
    this.allowedOrigins = new Set(opts?.allowedOrigins ?? []);
    this.store = opts?.store ?? new InMemoryCorrespondenceStore();
  }

  public submitObservationReport(
    rawEnvelope: unknown,
    adapter: AdapterKind,
    callerOrigin: string | undefined,
    nowIso?: string
  ): IntakeResult {
    const now = nowIso ?? new Date().toISOString();

    if (!callerOrigin || !callerOrigin.trim()) {
      return { status: 401, body: { error: 'Missing verified caller origin', code: 'UNAUTHORIZED_CALLER' } };
    }
    const verifiedCaller = callerOrigin.trim();
    if (this.allowedOrigins.size > 0 && !this.allowedOrigins.has(verifiedCaller)) {
      return { status: 403, body: { error: 'Caller origin not authorized', code: 'FORBIDDEN_ORIGIN' } };
    }

    const rawSerialized = JSON.stringify(rawEnvelope ?? null);
    if (Buffer.byteLength(rawSerialized, 'utf8') > MAX_ENVELOPE_BYTES) {
      return { status: 413, body: { error: 'Envelope exceeds maximum bounded size', code: 'ENVELOPE_OVERSIZED' } };
    }

    if (!rawEnvelope || typeof rawEnvelope !== 'object' || Array.isArray(rawEnvelope)) {
      return { status: 400, body: { error: 'Envelope must be a JSON object', code: 'MALFORMED_ENVELOPE' } };
    }

    const env = rawEnvelope as Partial<CorrespondenceEnvelope>;
    if (!env.envelopeVersion || !SUPPORTED_VERSIONS.has(env.envelopeVersion)) {
      return { status: 400, body: { error: 'Unsupported envelopeVersion', code: 'UNSUPPORTED_VERSION' } };
    }
    if (!env.originId || typeof env.originId !== 'string' || !env.originId.trim()) {
      return { status: 400, body: { error: 'originId is required', code: 'MALFORMED_ENVELOPE' } };
    }
    if (env.originId.trim() !== verifiedCaller) {
      return { status: 403, body: { error: 'Envelope originId does not match authenticated caller', code: 'ORIGIN_MISMATCH' } };
    }
    if (!env.messageId || typeof env.messageId !== 'string' || !env.messageId.trim()) {
      return { status: 400, body: { error: 'messageId is required', code: 'MALFORMED_ENVELOPE' } };
    }
    if (!env.targetInstance || env.targetInstance !== this.localInstanceId) {
      return { status: 400, body: { error: 'Envelope misaddressed for local instance', code: 'MISADDRESSED_ENVELOPE' } };
    }
    if (!env.kind || !ALLOWED_KINDS.has(env.kind)) {
      return { status: 400, body: { error: 'Unsupported envelope kind', code: 'UNSUPPORTED_KIND' } };
    }
    if (!env.sentAt || Number.isNaN(Date.parse(env.sentAt))) {
      return { status: 400, body: { error: 'Valid ISO-8601 sentAt is required', code: 'MALFORMED_ENVELOPE' } };
    }
    if (!env.body || typeof env.body !== 'object' || Array.isArray(env.body)) {
      return { status: 400, body: { error: 'body must be a JSON object', code: 'MALFORMED_ENVELOPE' } };
    }

    // NC-01: No remote envelope metadata field may select an internal NATS execution subject or local workflow
    for (const field of [env.messageId, env.targetInstance, env.classification ?? '']) {
      if (FORBIDDEN_ROUTING_PATTERN.test(field)) {
        return { status: 400, body: { error: 'Forbidden internal routing or workflow reference', code: 'FORBIDDEN_ROUTING_FIELD' } };
      }
    }
    if (typeof env.body.natsSubject === 'string' || typeof env.body.workflowTarget === 'string') {
      return { status: 400, body: { error: 'Remote body cannot select local workflow or NATS subject', code: 'FORBIDDEN_ROUTING_FIELD' } };
    }

    const contentDigest = sha256Hex(canonicalJson({
      envelopeVersion: env.envelopeVersion,
      originId: env.originId.trim(),
      messageId: env.messageId.trim(),
      targetInstance: env.targetInstance,
      sentAt: env.sentAt,
      kind: env.kind,
      quotesMessageId: env.quotesMessageId ?? null,
      supersedesMessageId: env.supersedesMessageId ?? null,
      retractsMessageId: env.retractsMessageId ?? null,
      body: env.body,
    }));

    const state = this.store.load();
    const key = identityKey(env.originId.trim(), env.messageId.trim());
    const existing = state.messages[key];

    const attempt: DeliveryAttempt = {
      attemptId: crypto.randomUUID(),
      adapter,
      receivedAt: now,
      callerOrigin: verifiedCaller,
    };

    if (existing) {
      if (existing.contentDigest !== contentDigest) {
        // NC-01 / NC-02: Quarantine changed-content collision with both digests
        const collision: CollisionRecord = {
          collisionId: crypto.randomUUID(),
          originId: env.originId.trim(),
          messageId: env.messageId.trim(),
          existingDigest: existing.contentDigest,
          incomingDigest: contentDigest,
          detectedAt: now,
          adapter,
        };
        state.collisions.push(collision);
        try {
          this.store.save(state);
        } catch {
          return { status: 503, body: { error: 'Durable storage unavailable', code: 'STORAGE_UNAVAILABLE' } };
        }
        return {
          status: 409,
          body: {
            error: 'Content collision quarantined under existing (originId, messageId)',
            code: 'COLLISION_QUARANTINED',
            details: {
              collisionId: collision.collisionId,
              existingDigest: existing.contentDigest,
              incomingDigest: contentDigest,
            },
          },
        };
      }

      // Same (originId, messageId) + identical canonical digest -> retain delivery attempt & return same durable receipt
      existing.deliveries.push(attempt);
      try {
        this.store.save(state);
      } catch {
        return { status: 503, body: { error: 'Durable storage unavailable', code: 'STORAGE_UNAVAILABLE' } };
      }
      return {
        status: 200,
        body: this.toReceipt(existing, true) as unknown as Record<string, unknown>,
      };
    }

    // Build lineage chain for quotes / corrections / retractions
    const lineageChain: string[] = [];
    let receiptState: ReceiptState = 'stored';

    if (env.quotesMessageId) {
      const quoted = Object.values(state.messages).find((m) => m.messageId === env.quotesMessageId);
      if (quoted) {
        lineageChain.push(...quoted.lineageChain, quoted.correspondenceId);
      } else {
        lineageChain.push(`external:${env.quotesMessageId}`);
      }
    }

    const predecessorId = env.supersedesMessageId ?? env.retractsMessageId;
    if (predecessorId) {
      const predKey = identityKey(env.originId.trim(), predecessorId);
      const pred = state.messages[predKey];
      if (!pred) {
        // Out-of-order correction/retraction staged as unresolved until predecessor is established
        receiptState = 'unresolved_predecessor';
        lineageChain.push(`unresolved:${predecessorId}`);
      } else {
        lineageChain.push(...pred.lineageChain, pred.correspondenceId);
        if (env.kind === 'retraction') {
          for (const c of Object.values(state.claims)) {
            if (c.correspondenceId === pred.correspondenceId && !c.retractedAt) {
              c.retractedAt = now;
              c.retractedByCorrespondenceId = `pending:${env.messageId.trim()}`;
            }
          }
        }
      }
    }

    const correspondenceId = crypto.randomUUID();
    const receiptId = crypto.randomUUID();
    const record: StoredMessageRecord = {
      correspondenceId,
      receiptId,
      originId: env.originId.trim(),
      messageId: env.messageId.trim(),
      targetInstance: env.targetInstance,
      sentAt: env.sentAt,
      kind: env.kind,
      classification: env.classification?.trim() || 'restricted_unreviewed',
      contentDigest,
      state: receiptState,
      quotesMessageId: env.quotesMessageId,
      supersedesMessageId: env.supersedesMessageId,
      retractsMessageId: env.retractsMessageId,
      lineageChain,
      body: env.body,
      deliveries: [attempt],
      recordedAt: now,
    };

    // Finalize retraction correspondenceId reference if applied
    if (env.kind === 'retraction' && predecessorId) {
      for (const c of Object.values(state.claims)) {
        if (c.retractedByCorrespondenceId === `pending:${env.messageId.trim()}`) {
          c.retractedByCorrespondenceId = correspondenceId;
        }
      }
    }

    state.messages[key] = record;
    state.receiptIndex[receiptId] = key;

    // Extract source-attributed candidate claims (staged ONLY, never asserted as truth)
    const rawClaims = Array.isArray(env.body.claims) ? env.body.claims : [];
    for (const rc of rawClaims) {
      if (rc && typeof rc === 'object') {
        const c = rc as Record<string, unknown>;
        const claimId = crypto.randomUUID();
        state.claims[claimId] = {
          claimId,
          correspondenceId,
          sourceRootOriginId: typeof c.sourceRootOriginId === 'string' ? c.sourceRootOriginId : record.originId,
          propositionKey: String(c.propositionKey ?? 'unspecified'),
          scope: (c.scope as AttributedCandidateClaim['scope']) ?? 'general',
          subject: String(c.subject ?? ''),
          vantage: typeof c.vantage === 'string' ? c.vantage : undefined,
          interfaceName: typeof c.interfaceName === 'string' ? c.interfaceName : undefined,
          statement: String(c.statement ?? ''),
          effectiveAt: typeof c.effectiveAt === 'string' ? c.effectiveAt : record.sentAt,
          recordedAt: now,
        };
      }
    }

    // NC-02: Durable write BEFORE acknowledgement (withhold ack if write fails!)
    try {
      this.store.save(state);
    } catch {
      return { status: 503, body: { error: 'Durable storage write failed; acknowledgement withheld', code: 'STORAGE_UNAVAILABLE' } };
    }

    return {
      status: 201,
      body: this.toReceipt(record, false) as unknown as Record<string, unknown>,
    };
  }

  public getReceipt(receiptId: string, callerOrigin: string | undefined): IntakeResult {
    if (!callerOrigin || !callerOrigin.trim()) {
      return { status: 401, body: { error: 'Missing verified caller origin', code: 'UNAUTHORIZED_CALLER' } };
    }
    const state = this.store.load();
    const key = state.receiptIndex[receiptId];
    if (!key || !state.messages[key]) {
      return { status: 404, body: { error: 'Receipt not found', code: 'RECEIPT_NOT_FOUND' } };
    }
    const rec = state.messages[key];
    // NC-02: Reporter may retrieve ONLY its own receipt under local policy
    if (rec.originId !== callerOrigin.trim()) {
      return { status: 403, body: { error: 'Cross-origin receipt read forbidden', code: 'FORBIDDEN_RECEIPT_READ' } };
    }
    return { status: 200, body: this.toReceipt(rec, false) as unknown as Record<string, unknown> };
  }

  public addIndependentEvidence(ev: IndependentEvidence): void {
    const state = this.store.load();
    state.evidence.push(ev);
    this.store.save(state);
  }

  /**
   * NC-03: Assess a staged candidate claim against independent evidence at (validAt, recordedCutoff).
   * - Never counts echoes from the same sourceRootOriginId as independent support.
   * - Narrow path observations never prove a host_outage conclusion.
   * - Preserves SUPPORTED, REFUTED, CONFLICTING, UNDETERMINED, INAPPLICABLE with historical replay.
   */
  public assessClaim(claimId: string, validAt: string, recordedCutoff: string): FramedAssessment {
    const state = this.store.load();
    const claim = state.claims[claimId];
    const reasons: string[] = [];

    if (!claim) {
      return this.buildAssessment(claimId, 'unknown', 'INAPPLICABLE', validAt, recordedCutoff, 0, 0, 0, 0, 0, ['CLAIM_NOT_FOUND']);
    }

    const cutoffMs = Date.parse(recordedCutoff);
    const validMs = Date.parse(validAt);
    if (Date.parse(claim.recordedAt) > cutoffMs) {
      return this.buildAssessment(claimId, claim.propositionKey, 'INAPPLICABLE', validAt, recordedCutoff, 0, 0, 0, 0, 0, ['CLAIM_AFTER_CUTOFF']);
    }

    // Check if claim was retracted on or before recordedCutoff (historic replay before retraction stays intact!)
    if (claim.retractedAt && Date.parse(claim.retractedAt) <= cutoffMs) {
      return this.buildAssessment(claimId, claim.propositionKey, 'INAPPLICABLE', validAt, recordedCutoff, 0, 0, 0, 0, 0, ['CLAIM_RETRACTED']);
    }

    if (!claim.subject || !claim.subject.trim()) {
      reasons.push('AMBIGUOUS_SUBJECT');
      return this.buildAssessment(claimId, claim.propositionKey, 'UNDETERMINED', validAt, recordedCutoff, 0, 0, 0, 0, 0, reasons);
    }
    if (!claim.vantage || !claim.vantage.trim()) {
      reasons.push('MISSING_VANTAGE');
      return this.buildAssessment(claimId, claim.propositionKey, 'UNDETERMINED', validAt, recordedCutoff, 0, 0, 0, 0, 0, reasons);
    }

    let supporting = 0;
    let contrary = 0;
    let maxSupportWeight = 0;
    let maxContraryWeight = 0;
    let echoesIgnored = 0;
    let outOfFrameCount = 0;
    let unreadableCount = 0;

    for (const ev of state.evidence) {
      if (ev.propositionKey !== claim.propositionKey || ev.subject !== claim.subject) {
        continue;
      }
      if (!ev.readable) {
        unreadableCount++;
        reasons.push(`UNREADABLE_EVIDENCE:${ev.evidenceId}`);
        continue;
      }
      // Frame bounds: recordedAt <= recordedCutoff and effectiveAt <= validAt
      if (Date.parse(ev.recordedAt) > cutoffMs || Date.parse(ev.effectiveAt) > validMs) {
        outOfFrameCount++;
        continue;
      }
      // Interface-specific observation on a different interface cannot rewrite this interface's assessment
      if (claim.interfaceName && ev.interfaceName && claim.interfaceName !== ev.interfaceName) {
        continue;
      }
      // Scope discipline: narrower path_observation evidence CANNOT prove a host_outage claim
      if (claim.scope === 'host_outage' && ev.scope === 'path_observation') {
        reasons.push(`INSUFFICIENT_SCOPE:${ev.evidenceId}`);
        continue;
      }
      // Echo immunity: witness sharing sourceRootOriginId is an echo, NOT independent support
      if (ev.witnessRootOriginId === claim.sourceRootOriginId) {
        echoesIgnored++;
        reasons.push(`ECHO_IGNORED:${ev.evidenceId}`);
        continue;
      }

      if (ev.polarity === 'SUPPORTS') {
        supporting++;
        maxSupportWeight = Math.max(maxSupportWeight, ev.authorityWeight);
      } else {
        contrary++;
        maxContraryWeight = Math.max(maxContraryWeight, ev.authorityWeight);
      }
    }

    let verdict: AssessmentVerdict;
    if (supporting > 0 && contrary > 0) {
      if (maxSupportWeight === maxContraryWeight) {
        verdict = 'CONFLICTING';
        reasons.push('EQUALLY_AUTHORITATIVE_INCOMPATIBLE_WITNESSES');
      } else {
        verdict = maxSupportWeight > maxContraryWeight ? 'SUPPORTED' : 'REFUTED';
      }
    } else if (supporting > 0) {
      verdict = 'SUPPORTED';
    } else if (contrary > 0) {
      verdict = 'REFUTED';
    } else {
      verdict = 'UNDETERMINED';
      if (claim.scope === 'host_outage') {
        reasons.push('INSUFFICIENT_INDEPENDENT_HOST_WIDE_EVIDENCE');
      } else {
        reasons.push('NO_INDEPENDENT_IN_FRAME_EVIDENCE');
      }
    }

    return this.buildAssessment(
      claimId, claim.propositionKey, verdict, validAt, recordedCutoff,
      supporting, contrary, echoesIgnored, outOfFrameCount, unreadableCount, reasons
    );
  }

  public snapshotState(): DurableStoreState {
    return this.store.load();
  }

  private buildAssessment(
    claimId: string,
    propositionKey: string,
    verdict: AssessmentVerdict,
    validAt: string,
    recordedCutoff: string,
    independentSupportingCount: number,
    independentContraryCount: number,
    echoesIgnored: number,
    outOfFrameCount: number,
    unreadableCount: number,
    reasons: string[]
  ): FramedAssessment {
    const assessmentDigest = sha256Hex(canonicalJson({
      claimId, propositionKey, verdict, validAt, recordedCutoff,
      independentSupportingCount, independentContraryCount, echoesIgnored,
      outOfFrameCount, unreadableCount, reasons,
    }));
    return {
      claimId,
      propositionKey,
      verdict,
      validAt,
      recordedCutoff,
      independentSupportingCount,
      independentContraryCount,
      echoesIgnored,
      outOfFrameCount,
      unreadableCount,
      reasons,
      operationalEffects: 0,
      assessmentDigest,
    };
  }

  private toReceipt(rec: StoredMessageRecord, replayed: boolean): CorrespondenceReceipt {
    return {
      correspondenceId: rec.correspondenceId,
      receiptId: rec.receiptId,
      originId: rec.originId,
      messageId: rec.messageId,
      contentDigest: rec.contentDigest,
      state: replayed ? 'replayed' : rec.state,
      receiptOnly: true,
      replayed,
      deliveryCount: rec.deliveries.length,
      recordedAt: rec.recordedAt,
      lineageChain: rec.lineageChain,
      directDotsAdvertised: false,
    };
  }
}
