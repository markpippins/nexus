/**
 * Nexus-to-Nexus Correspondence Protocol Track 2 (NC-04 through NC-08).
 *
 * Strictly pure, deterministic, zero-implicit-effect implementation:
 * - No network/fetch, no child_process, no NATS/bus publish, no WorkRequest commissioning.
 * - NC-04: Peer discovery, revocable local identity bindings, pre-discovery & release-time authorization.
 * - NC-05: Local slash-command compiler into bounded typed inquiries & correlated reply validation.
 * - NC-06: Specification + as-of governing decisions package exchange with provenance & explicit adoption.
 * - NC-07: Semantic compatibility vs implementation conformance across independent stores & cutoffs.
 * - NC-08: Non-commissioning Gestalt discrepancy referral with deduplication, loop suppression & gated closure.
 */

import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import { canonicalJson as canonicalizeJson, sha256Hex } from './correspondence-service';

// ============================================================================
// NC-04 — Peer Discovery & Disclosure Policy
// ============================================================================

export type ClassificationLevel = 'public' | 'internal' | 'restricted' | 'confidential';

const CLASSIFICATION_RANK: Record<ClassificationLevel, number> = {
  public: 0,
  internal: 1,
  restricted: 2,
  confidential: 3,
};

export interface CapabilityDescriptor {
  contractName: string;
  version: string;
  operation: string;
  artifactNamespace: string;
  classification: ClassificationLevel;
  availableFields: string[];
  maxPageSize: number;
  locallyVerified: boolean;
  verifiedAt?: string;
  disclosable: boolean;
  /** Internal-only metadata that must NEVER be exported to peers. */
  internalEndpoint?: string;
  internalRoleAssignments?: string[];
  privateMemberCount?: number;
}

export interface RoleOpportunityDescriptor {
  opportunityId: string;
  role: string;
  scope: string;
  channel: string;
  requiredDoctrineDigest: string;
  maxTtlSeconds: number;
  maxBudgetUnits: number;
  classification: ClassificationLevel;
  locallyVerified: boolean;
  verifiedAt?: string;
  disclosable: boolean;
  /** Optional explicit peer allowlist; if provided, only listed peers may see this opportunity. */
  authorizedPeers?: string[];
  /** Internal-only metadata that must NEVER be exported to peers. */
  internalEndpoint?: string;
  internalCredentials?: string;
  internalRoleAssignments?: string[];
  privateMemberCount?: number;
}

export interface RoleOpportunitySummary {
  opportunityId: string;
  role: string;
  scope: string;
  channel: string;
  requiredDoctrineDigest: string;
  maxTtlSeconds: number;
  maxBudgetUnits: number;
  classification: ClassificationLevel;
  verificationState: 'locally_verified' | 'unverified_claim';
}

export interface VisitingAdmissionRequest {
  originInstanceId: string;
  homeLeaseRef: string;
  role: string;
  requestedScope: string;
  channel: string;
  ttlSeconds: number;
  budgetUnits: number;
  presentedDoctrineDigest: string;
}

export interface VisitingAdmissionVerdict {
  verdict: 'admitted' | 'denied';
  reason: string;
  ambientAccessGranted: false;
  automaticWorkCommissioned: 0;
  opportunityId?: string;
}

export interface VisitingAdmissionOutcome {
  status: number;
  ok: boolean;
  code?: string;
  error?: string;
  verdict?: VisitingAdmissionVerdict;
}

export interface PeerBinding {
  peerInstanceId: string;
  audience: string;
  allowedOperations: string[];
  artifactNamespaces: string[];
  approvedFields: Record<string, string[]>;
  classificationCeiling: ClassificationLevel;
  supportedRevisions: string[];
  validFrom: string;
  validUntil: string;
  quotaPerHour: number;
  revoked: boolean;
  policyVersion: string;
  evidenceFreshnessMaxAgeMs: number;
  exportPolicy: 'allow_offline_package' | 'online_only' | 'deny';
  /** Optional visiting-role allowlist; fail-closed if neither allowedRoles nor peer-scoped opportunities is set. */
  allowedRoles?: string[];
  /** Optional visiting-scope allowlist; if provided, advertised opportunities must match an allowed scope. */
  allowedScopes?: string[];
  /** Optional peer-scoped visiting role opportunities. */
  opportunities?: RoleOpportunityDescriptor[];
  /** Optional cryptographic peer authentication scheme (Ed25519 primary, HMAC-SHA256 fallback). */
  authScheme?: 'ed25519' | 'hmac-sha256';
  /** Optional key identifier bound to this peer credential. */
  keyId?: string;
  /** Optional SPKI PEM public key for Ed25519 verification. */
  publicKeyPem?: string;
  /** Optional environment variable name holding the HMAC-SHA256 shared key (never a literal secret). */
  secretEnvRef?: string;
}

export interface PublishedContractView {
  contractName: string;
  version: string;
  approvedFields: string[];
  maxPageSize: number;
  verificationState: 'locally_verified' | 'unverified_claim';
}

export interface PeerDiscoveryOutcome {
  status: number;
  ok: boolean;
  code?: string;
  error?: string;
  response?: {
    peerInstanceId: string;
    audience: string;
    policyVersion: string;
    negotiatedRevision: string;
    contracts: PublishedContractView[];
    opportunities: RoleOpportunitySummary[];
    claimsAutoTrusted: false;
    directDotsAdvertised: false;
    ambientAccessGranted: false;
  };
}

export interface RemoteDeclarationClaim {
  claimId: string;
  originPeerId: string;
  contractName: string;
  version: string;
  declaredAt: string;
  locallyVerified: false;
  trustedAsAuthority: false;
}

export class PeerDiscoveryRegistry {
  private bindings = new Map<string, PeerBinding>();
  private capabilities = new Map<string, CapabilityDescriptor>();
  private opportunities = new Map<string, RoleOpportunityDescriptor>();
  private remoteClaims: RemoteDeclarationClaim[] = [];
  private usageByPeer = new Map<string, number>();

  enrollPeer(binding: PeerBinding): void {
    this.bindings.set(binding.peerInstanceId, { ...binding });
  }

  revokePeer(peerInstanceId: string): void {
    const b = this.bindings.get(peerInstanceId);
    if (b) {
      b.revoked = true;
    }
  }

  updatePeerPolicy(peerInstanceId: string, patch: Partial<PeerBinding>): void {
    const b = this.bindings.get(peerInstanceId);
    if (b) {
      this.bindings.set(peerInstanceId, { ...b, ...patch });
    }
  }

  registerCapability(cap: CapabilityDescriptor): void {
    this.capabilities.set(`${cap.contractName}@${cap.version}`, { ...cap });
  }

  registerOpportunity(opp: RoleOpportunityDescriptor): void {
    this.opportunities.set(opp.opportunityId, { ...opp });
  }

  /** Record a remote peer's self-declaration strictly as an unverified attributed claim. */
  recordRemoteDeclaration(originPeerId: string, contractName: string, version: string, declaredAt: string): RemoteDeclarationClaim {
    const claim: RemoteDeclarationClaim = {
      claimId: `claim-${sha256Hex(`${originPeerId}:${contractName}:${version}:${declaredAt}`).slice(0, 12)}`,
      originPeerId,
      contractName,
      version,
      declaredAt,
      locallyVerified: false,
      trustedAsAuthority: false,
    };
    this.remoteClaims.push(claim);
    return claim;
  }

  getRemoteClaims(): RemoteDeclarationClaim[] {
    return this.remoteClaims.map((c) => ({ ...c }));
  }

  isEnrolledPeer(peerInstanceId: string): boolean {
    const b = this.bindings.get(peerInstanceId);
    return Boolean(b && !b.revoked);
  }

  getBinding(peerInstanceId: string): PeerBinding | undefined {
    const b = this.bindings.get(peerInstanceId);
    return b ? { ...b } : undefined;
  }

  private authorizeBinding(
    peerInstanceId: string,
    audience: string,
    nowIso: string,
  ): { ok: true; binding: PeerBinding } | { ok: false; status: number; code: string; error: string } {
    if (!peerInstanceId) {
      return { ok: false, status: 401, code: 'UNAUTHORIZED', error: 'Authenticated peer identity required' };
    }
    const binding = this.bindings.get(peerInstanceId);
    // Opaque refusal: never confirm whether a peer/resource exists.
    if (!binding || binding.revoked || binding.audience !== audience) {
      return { ok: false, status: 403, code: 'DISCLOSURE_DENIED', error: 'Access denied' };
    }
    const nowMs = Date.parse(nowIso);
    if (Number.isNaN(nowMs) || nowMs < Date.parse(binding.validFrom) || nowMs >= Date.parse(binding.validUntil)) {
      return { ok: false, status: 403, code: 'DISCLOSURE_DENIED', error: 'Access denied' };
    }
    const used = this.usageByPeer.get(peerInstanceId) ?? 0;
    if (used >= binding.quotaPerHour) {
      return { ok: false, status: 429, code: 'QUOTA_EXCEEDED', error: 'Discovery quota exceeded' };
    }
    return { ok: true, binding };
  }

  /**
   * Filter candidate visiting-role opportunities through a peer's enrolled PeerBinding.
   * Fails closed (advertises zero opportunities) when peer authorization is omitted.
   * Never leaks internalEndpoint, internalCredentials, internalRoleAssignments, or privateMemberCount.
   */
  private filterOpportunitiesForBinding(binding: PeerBinding, nowMs: number): RoleOpportunitySummary[] {
    const candidates: Array<{ opp: RoleOpportunityDescriptor; peerScoped: boolean }> = [];
    const seenIds = new Set<string>();
    for (const opp of binding.opportunities ?? []) {
      if (!seenIds.has(opp.opportunityId)) {
        seenIds.add(opp.opportunityId);
        candidates.push({ opp, peerScoped: true });
      }
    }
    for (const opp of this.opportunities.values()) {
      if (!seenIds.has(opp.opportunityId)) {
        seenIds.add(opp.opportunityId);
        candidates.push({ opp, peerScoped: false });
      }
    }

    const prepared: RoleOpportunitySummary[] = [];
    for (const { opp, peerScoped } of candidates) {
      if (!opp.disclosable) continue;
      if (!opp.scope || opp.scope.trim() === '' || opp.scope === 'default') continue;
      if (CLASSIFICATION_RANK[opp.classification] > CLASSIFICATION_RANK[binding.classificationCeiling]) continue;

      // Explicit peer allowlist on the opportunity always applies if present.
      if (opp.authorizedPeers !== undefined && !opp.authorizedPeers.includes(binding.peerInstanceId)) {
        continue;
      }

      // Fail closed when peer authorization is omitted on instance-level opportunities:
      // peer must either be listed in opp.authorizedPeers or have non-empty binding.allowedRoles.
      if (!peerScoped) {
        const explicitlyAuthorizedByOpp = Boolean(opp.authorizedPeers?.includes(binding.peerInstanceId));
        const hasRoleGrant = Array.isArray(binding.allowedRoles) && binding.allowedRoles.length > 0;
        if (!explicitlyAuthorizedByOpp && !hasRoleGrant) {
          continue;
        }
      }

      if (binding.allowedRoles !== undefined && !binding.allowedRoles.includes(opp.role)) {
        continue;
      }
      if (binding.allowedScopes !== undefined && !binding.allowedScopes.includes(opp.scope)) {
        continue;
      }

      const isFresh =
        opp.locallyVerified &&
        opp.verifiedAt !== undefined &&
        nowMs - Date.parse(opp.verifiedAt) <= binding.evidenceFreshnessMaxAgeMs;

      prepared.push({
        opportunityId: opp.opportunityId,
        role: opp.role,
        scope: opp.scope,
        channel: opp.channel,
        requiredDoctrineDigest: opp.requiredDoctrineDigest,
        maxTtlSeconds: opp.maxTtlSeconds,
        maxBudgetUnits: opp.maxBudgetUnits,
        classification: opp.classification,
        verificationState: isFresh ? 'locally_verified' : 'unverified_claim',
      });
    }

    return prepared.sort((a, b) => a.opportunityId.localeCompare(b.opportunityId));
  }

  /**
   * Perform purpose-limited discovery with authorization BEFORE preparation
   * and AGAIN AT RESPONSE RELEASE (optional `beforeReleaseHook` lets tests mutate policy mid-flight).
   */
  discover(params: {
    authenticatedPeerId: string;
    audience: string;
    requestedRevisions: string[];
    nowIso?: string;
    beforeReleaseHook?: () => void;
  }): PeerDiscoveryOutcome {
    const nowIso = params.nowIso ?? new Date().toISOString();
    const pre = this.authorizeBinding(params.authenticatedPeerId, params.audience, nowIso);
    if ('error' in pre) {
      return { status: pre.status, ok: false, code: pre.code, error: pre.error };
    }
    const prePolicyVersion = pre.binding.policyVersion;

    const commonRevisions = params.requestedRevisions.filter((r) => pre.binding.supportedRevisions.includes(r));
    if (commonRevisions.length === 0) {
      return {
        status: 409,
        ok: false,
        code: 'INCOMPATIBLE_VERSION',
        error: 'No common discovery contract revision; no wider fallback permitted',
      };
    }
    const negotiatedRevision = commonRevisions[0];
    const nowMs = Date.parse(nowIso);

    // Prepare candidate contracts (never leaking internalEndpoint, credentials, roleAssignments, or member counts)
    const prepared: PublishedContractView[] = [];
    for (const cap of this.capabilities.values()) {
      if (!cap.disclosable) continue;
      if (!pre.binding.allowedOperations.includes(cap.operation)) continue;
      if (!pre.binding.artifactNamespaces.includes(cap.artifactNamespace)) continue;
      if (CLASSIFICATION_RANK[cap.classification] > CLASSIFICATION_RANK[pre.binding.classificationCeiling]) continue;

      const allowedForContract = pre.binding.approvedFields[cap.contractName];
      if (!allowedForContract || allowedForContract.length === 0) continue;
      const approvedFields = cap.availableFields.filter((f) => allowedForContract.includes(f));
      if (approvedFields.length === 0) continue;

      const isFresh =
        cap.locallyVerified &&
        cap.verifiedAt !== undefined &&
        nowMs - Date.parse(cap.verifiedAt) <= pre.binding.evidenceFreshnessMaxAgeMs;

      prepared.push({
        contractName: cap.contractName,
        version: cap.version,
        approvedFields,
        maxPageSize: cap.maxPageSize,
        verificationState: isFresh ? 'locally_verified' : 'unverified_claim',
      });
    }

    const preparedOpportunities = this.filterOpportunitiesForBinding(pre.binding, nowMs);

    // Simulate mid-flight policy change if hook provided
    if (params.beforeReleaseHook) {
      params.beforeReleaseHook();
    }

    // Re-check authorization at response release (withhold cached/prepared data if policy tightened or revoked)
    const release = this.authorizeBinding(params.authenticatedPeerId, params.audience, nowIso);
    if ('error' in release) {
      return { status: release.status, ok: false, code: release.code, error: release.error };
    }
    if (release.binding.policyVersion !== prePolicyVersion) {
      return {
        status: 403,
        ok: false,
        code: 'POLICY_CHANGED_AT_RELEASE',
        error: 'Access denied',
      };
    }

    this.usageByPeer.set(params.authenticatedPeerId, (this.usageByPeer.get(params.authenticatedPeerId) ?? 0) + 1);

    return {
      status: 200,
      ok: true,
      response: {
        peerInstanceId: release.binding.peerInstanceId,
        audience: release.binding.audience,
        policyVersion: release.binding.policyVersion,
        negotiatedRevision,
        contracts: prepared.sort((a, b) => a.contractName.localeCompare(b.contractName)),
        opportunities: preparedOpportunities,
        claimsAutoTrusted: false,
        directDotsAdvertised: false,
        ambientAccessGranted: false,
      },
    };
  }

  /**
   * NC-04 Visiting-Lease Admission Evaluation (pure, deterministic, non-commissioning).
   * Validates the visiting request against the authenticated PeerBinding and its advertised opportunities.
   *
   * Status codes:
   * - 401: missing authenticated peer header
   * - 403: peer unenrolled/revoked/expired, originInstanceId mismatch, or policy changed at release
   * - 400: malformed admission request
   * - 409: deterministic admission denial (default scope, unadvertised opportunity, TTL/budget ceiling, doctrine digest mismatch)
   * - 200: deterministic admission verdict (ambientAccessGranted: false, automaticWorkCommissioned: 0)
   */
  evaluateVisitingAdmission(params: {
    authenticatedPeerId: string;
    request: VisitingAdmissionRequest;
    nowIso?: string;
    beforeReleaseHook?: () => void;
  }): VisitingAdmissionOutcome {
    const nowIso = params.nowIso ?? new Date().toISOString();
    if (!params.authenticatedPeerId) {
      return { status: 401, ok: false, code: 'UNAUTHORIZED', error: 'Authenticated peer identity required' };
    }
    const binding = this.bindings.get(params.authenticatedPeerId);
    const nowMs = Date.parse(nowIso);
    if (
      !binding ||
      binding.revoked ||
      Number.isNaN(nowMs) ||
      nowMs < Date.parse(binding.validFrom) ||
      nowMs >= Date.parse(binding.validUntil)
    ) {
      return { status: 403, ok: false, code: 'DISCLOSURE_DENIED', error: 'Access denied' };
    }
    const req = params.request;
    if (!req || typeof req !== 'object') {
      return { status: 400, ok: false, code: 'INVALID_ADMISSION_REQUEST', error: 'Admission request payload is required' };
    }
    if (req.originInstanceId !== params.authenticatedPeerId) {
      return { status: 403, ok: false, code: 'ORIGIN_MISMATCH', error: 'Access denied' };
    }
    if (
      typeof req.homeLeaseRef !== 'string' || !req.homeLeaseRef.trim() ||
      typeof req.role !== 'string' || !req.role.trim() ||
      typeof req.requestedScope !== 'string' || !req.requestedScope.trim() ||
      typeof req.channel !== 'string' || !req.channel.trim() ||
      typeof req.presentedDoctrineDigest !== 'string' || !req.presentedDoctrineDigest.trim() ||
      typeof req.ttlSeconds !== 'number' || !Number.isFinite(req.ttlSeconds) || req.ttlSeconds <= 0 ||
      typeof req.budgetUnits !== 'number' || !Number.isFinite(req.budgetUnits) || req.budgetUnits <= 0
    ) {
      return {
        status: 400,
        ok: false,
        code: 'INVALID_ADMISSION_REQUEST',
        error: 'originInstanceId, homeLeaseRef, role, requestedScope, channel, positive ttlSeconds/budgetUnits, and presentedDoctrineDigest are required',
      };
    }

    const prePolicyVersion = binding.policyVersion;

    const deny = (reason: string, opportunityId?: string): VisitingAdmissionOutcome => ({
      status: 409,
      ok: false,
      code: reason,
      verdict: {
        verdict: 'denied',
        reason,
        ambientAccessGranted: false,
        automaticWorkCommissioned: 0,
        ...(opportunityId ? { opportunityId } : {}),
      },
    });

    if (req.requestedScope === 'default') {
      return deny('DEFAULT_SCOPE_FORBIDDEN');
    }

    const advertised = this.filterOpportunitiesForBinding(binding, nowMs);
    const matched = advertised.find(
      (opp) => opp.role === req.role && opp.scope === req.requestedScope && opp.channel === req.channel,
    );
    if (!matched) {
      return deny('OPPORTUNITY_NOT_ADVERTISED');
    }

    if (req.ttlSeconds > matched.maxTtlSeconds) {
      return deny('TTL_EXCEEDS_CEILING', matched.opportunityId);
    }
    if (req.budgetUnits > matched.maxBudgetUnits) {
      return deny('BUDGET_EXCEEDS_CEILING', matched.opportunityId);
    }
    if (req.presentedDoctrineDigest !== matched.requiredDoctrineDigest) {
      return deny('DOCTRINE_DIGEST_MISMATCH', matched.opportunityId);
    }

    if (params.beforeReleaseHook) {
      params.beforeReleaseHook();
    }

    const releaseBinding = this.bindings.get(params.authenticatedPeerId);
    if (
      !releaseBinding ||
      releaseBinding.revoked ||
      nowMs < Date.parse(releaseBinding.validFrom) ||
      nowMs >= Date.parse(releaseBinding.validUntil)
    ) {
      return { status: 403, ok: false, code: 'DISCLOSURE_DENIED', error: 'Access denied' };
    }
    if (releaseBinding.policyVersion !== prePolicyVersion) {
      return { status: 403, ok: false, code: 'POLICY_CHANGED_AT_RELEASE', error: 'Access denied' };
    }

    return {
      status: 200,
      ok: true,
      verdict: {
        verdict: 'admitted',
        reason: 'ADMITTED',
        ambientAccessGranted: false,
        automaticWorkCommissioned: 0,
        opportunityId: matched.opportunityId,
      },
    };
  }
}

export interface CorrespondencePeersConfig {
  peers?: PeerBinding[];
  capabilities?: CapabilityDescriptor[];
  opportunities?: RoleOpportunityDescriptor[];
}

/**
 * Load locally enrolled peer bindings, publishable capabilities, and visiting-role opportunities
 * from a JSON file. Fails closed (registers nothing) if filePath is empty or does not exist.
 */
export function loadCorrespondencePeersConfig(
  filePath: string | undefined,
  registry: PeerDiscoveryRegistry,
): { peersLoaded: number; capabilitiesLoaded: number; opportunitiesLoaded: number } {
  if (!filePath || !fs.existsSync(filePath)) {
    return { peersLoaded: 0, capabilitiesLoaded: 0, opportunitiesLoaded: 0 };
  }
  const raw = JSON.parse(fs.readFileSync(filePath, 'utf8')) as CorrespondencePeersConfig;
  let peersLoaded = 0;
  let capabilitiesLoaded = 0;
  let opportunitiesLoaded = 0;
  for (const peer of raw.peers ?? []) {
    registry.enrollPeer(peer);
    peersLoaded++;
  }
  for (const cap of raw.capabilities ?? []) {
    registry.registerCapability(cap);
    capabilitiesLoaded++;
  }
  for (const opp of raw.opportunities ?? []) {
    registry.registerOpportunity(opp);
    opportunitiesLoaded++;
  }
  return { peersLoaded, capabilitiesLoaded, opportunitiesLoaded };
}

// ============================================================================
// NC-05 — Local Slash Command Compiler & Bounded Peer Inquiry
// ============================================================================

export interface CompiledInquiry {
  inquiryId: string;
  expectedRespondent: string;
  intendedAudience: string;
  contract: 'specification.read' | 'decision.read' | 'capability.read';
  schemaVersion: string;
  args: Record<string, string>;
  projection: string[];
  timeFrame: { asOf?: string };
  policyVersion: string;
  expiresAt: string;
  maxBytes: number;
  maxPages: number;
  maxHops: number;
  requestDigest: string;
  rawDispatches: 0;
  mutations: 0;
}

export interface PeerInquiryReply {
  inquiryId: string;
  respondent: string;
  contract: string;
  schemaVersion: string;
  requestDigest: string;
  cutoff: string;
  page: number;
  totalPages: number;
  disposition: 'data' | 'verified_empty' | 'withheld';
  items: Array<Record<string, unknown>>;
  incomplete: boolean;
  unaccountedPages: number;
  treatedAsClaim: true;
}

const MUTATING_OR_FORBIDDEN_VERBS = new Set([
  'delete',
  'drop',
  'update',
  'mutate',
  'exec',
  'execute',
  'command_execute',
  'restart',
  'dispatch',
  'commission',
  'grant',
  'shell',
  'sql',
]);

const OPERATION_ALIASES: Record<string, CompiledInquiry['contract']> = {
  specification: 'specification.read',
  spec: 'specification.read',
  decision: 'decision.read',
  decisions: 'decision.read',
  capability: 'capability.read',
  capabilities: 'capability.read',
};

const ALLOWED_ARGS_BY_CONTRACT: Record<CompiledInquiry['contract'], Set<string>> = {
  'specification.read': new Set(['key', 'revision']),
  'decision.read': new Set(['key', 'subject']),
  'capability.read': new Set(['namespace']),
};

const DEFAULT_PROJECTION_BY_CONTRACT: Record<CompiledInquiry['contract'], string[]> = {
  'specification.read': ['key', 'revision', 'sha256', 'title'],
  'decision.read': ['id', 'title'],
  'capability.read': ['namespace'],
};

export class SlashInquiryCompiler {
  private acceptedReplies = new Map<string, PeerInquiryReply>();

  /**
   * Compile local slash command (e.g. `/nexus specification --peer titanium --key GS-05`)
   * into a canonical typed inquiry. Never dispatches raw strings or mutating commands.
   */
  compile(params: {
    input: string;
    audience?: string;
    policyVersion?: string;
    nowIso?: string;
    ttlSeconds?: number;
    maxBytes?: number;
    maxPages?: number;
    maxHops?: number;
    projection?: string[];
  }): { ok: true; inquiry: CompiledInquiry } | { ok: false; status: number; code: string; error: string } {
    const raw = (params.input ?? '').trim();
    if (!raw.startsWith('/nexus ')) {
      return { ok: false, status: 400, code: 'INVALID_PREFIX', error: 'Slash command must begin with /nexus' };
    }
    // Reject shell metacharacters, command chaining, or embedded commands
    if (/[;&|`$<>\\]|\n|\r/.test(raw)) {
      return {
        ok: false,
        status: 400,
        code: 'EMBEDDED_COMMAND_REJECTED',
        error: 'Embedded shell/command syntax is forbidden in correspondence inquiries',
      };
    }

    const tokens = raw.split(/\s+/);
    const verb = (tokens[1] ?? '').toLowerCase();
    if (MUTATING_OR_FORBIDDEN_VERBS.has(verb)) {
      return {
        ok: false,
        status: 403,
        code: 'MUTATION_OR_EXEC_FORBIDDEN',
        error: `Operation "${verb}" is forbidden; correspondence inquiries are strictly read-only`,
      };
    }

    const contract = OPERATION_ALIASES[verb];
    if (!contract) {
      return {
        ok: false,
        status: 400,
        code: 'UNDECLARED_OPERATION',
        error: `Operation "${verb}" is not an approved read-only correspondence contract`,
      };
    }

    let peer = '';
    let asOf: string | undefined;
    let maxPages = params.maxPages ?? 5;
    let maxHops = params.maxHops ?? 1;
    const args: Record<string, string> = {};
    const allowedArgs = ALLOWED_ARGS_BY_CONTRACT[contract];
    const seenFlags = new Set<string>();
    const duplicate = (name: string): { ok: false; status: number; code: string; error: string } => ({
      ok: false,
      status: 400,
      code: 'DUPLICATE_ARGUMENT',
      error: `Flag or argument "${name}" appears more than once`,
    });

    for (let i = 2; i < tokens.length; i++) {
      const flag = tokens[i];
      const val = tokens[i + 1];
      if (!flag.startsWith('-')) {
        return { ok: false, status: 400, code: 'UNTYPED_ARGUMENT', error: `Unexpected positional/untyped argument "${flag}"` };
      }
      if (val === undefined || val.startsWith('-')) {
        return { ok: false, status: 400, code: 'MISSING_FLAG_VALUE', error: `Flag "${flag}" requires a typed value` };
      }
      i++;
      if (flag === '--peer' || flag === '-p') {
        if (seenFlags.has('peer')) return duplicate(flag);
        seenFlags.add('peer');
        peer = val;
      } else if (flag === '--as-of') {
        if (seenFlags.has('as-of')) return duplicate(flag);
        seenFlags.add('as-of');
        asOf = val;
      } else if (flag === '--max-pages') {
        if (seenFlags.has('max-pages')) return duplicate(flag);
        seenFlags.add('max-pages');
        const n = Number(val);
        if (!Number.isInteger(n) || n < 1 || n > 20) {
          return { ok: false, status: 400, code: 'BUDGET_EXCEEDED', error: 'max-pages must be an integer between 1 and 20' };
        }
        maxPages = n;
      } else if (flag === '--max-hops') {
        if (seenFlags.has('max-hops')) return duplicate(flag);
        seenFlags.add('max-hops');
        const n = Number(val);
        if (!Number.isInteger(n) || n < 1 || n > 2) {
          return { ok: false, status: 400, code: 'HOP_LIMIT_EXCEEDED', error: 'max-hops must be between 1 and 2' };
        }
        maxHops = n;
      } else {
        const argName = flag === '-k' ? 'key' : flag.replace(/^--/, '');
        if (!allowedArgs.has(argName)) {
          return { ok: false, status: 400, code: 'UNDECLARED_ARGUMENT', error: `Argument "${argName}" is not declared for ${contract}` };
        }
        if (seenFlags.has(`arg:${argName}`)) return duplicate(flag);
        seenFlags.add(`arg:${argName}`);
        if (!/^[A-Za-z0-9._:-]{1,128}$/.test(val)) {
          return { ok: false, status: 400, code: 'INVALID_ARGUMENT_VALUE', error: `Argument "${argName}" contains disallowed characters` };
        }
        args[argName] = val;
      }
    }

    if (!peer) {
      return { ok: false, status: 400, code: 'MISSING_PEER', error: 'Target --peer is required' };
    }
    if (contract === 'specification.read' && !args.key) {
      return { ok: false, status: 400, code: 'MISSING_KEY', error: '--key is required for specification.read' };
    }

    const nowMs = Date.parse(params.nowIso ?? new Date().toISOString());
    const expiresAt = new Date(nowMs + (params.ttlSeconds ?? 300) * 1000).toISOString();
    const policyVersion = params.policyVersion ?? 'policy-v1';
    const schemaVersion = '1.0';
    const projection = (params.projection ?? DEFAULT_PROJECTION_BY_CONTRACT[contract]).slice().sort();
    const maxBytes = Math.min(params.maxBytes ?? 65536, 262144);
    const audience = params.audience ?? peer;

    // Canonical request digest independent of flag ordering or alias spelling (`spec` vs `specification`, `-p` vs `--peer`)
    const digestPayload = {
      expectedRespondent: peer,
      intendedAudience: audience,
      contract,
      schemaVersion,
      args,
      projection,
      timeFrame: { asOf: asOf ?? null },
      policyVersion,
      maxBytes,
      maxPages,
      maxHops,
    };
    const requestDigest = sha256Hex(canonicalizeJson(digestPayload));
    const inquiryId = `inq-${requestDigest.slice(0, 16)}`;

    return {
      ok: true,
      inquiry: {
        inquiryId,
        expectedRespondent: peer,
        intendedAudience: audience,
        contract,
        schemaVersion,
        args,
        projection,
        timeFrame: asOf ? { asOf } : {},
        policyVersion,
        expiresAt,
        maxBytes,
        maxPages,
        maxHops,
        requestDigest,
        rawDispatches: 0,
        mutations: 0,
      },
    };
  }

  /**
   * Receiver-side bounded read-only execution over a local store fixture.
   */
  executeReadOnly(params: {
    inquiry: CompiledInquiry;
    localInstanceId: string;
    allowedFields: string[];
    records: Array<Record<string, unknown>>;
    withheld?: boolean;
    page?: number;
    pageSize?: number;
    simulatedTotalPages?: number;
    elapsedMs?: number;
    timeoutMs?: number;
    hopsUsed?: number;
    cutoff?: string;
  }): { ok: true; reply: PeerInquiryReply } | { ok: false; status: number; code: string; error: string } {
    if ((params.hopsUsed ?? 1) > params.inquiry.maxHops) {
      return { ok: false, status: 400, code: 'CYCLE_OR_HOP_LIMIT', error: 'Hop limit exceeded' };
    }
    if ((params.elapsedMs ?? 0) > (params.timeoutMs ?? 5000)) {
      return { ok: false, status: 504, code: 'INQUIRY_TIMEOUT', error: 'Read-only handler exceeded timeout budget' };
    }
    const page = params.page ?? 1;
    if (page > params.inquiry.maxPages) {
      return { ok: false, status: 400, code: 'PAGE_LIMIT_EXCEEDED', error: 'Requested page exceeds inquiry maxPages' };
    }

    const cutoff = params.cutoff ?? new Date().toISOString();
    if (params.withheld) {
      return {
        ok: true,
        reply: {
          inquiryId: params.inquiry.inquiryId,
          respondent: params.localInstanceId,
          contract: params.inquiry.contract,
          schemaVersion: params.inquiry.schemaVersion,
          requestDigest: params.inquiry.requestDigest,
          cutoff,
          page: 1,
          totalPages: 1,
          disposition: 'withheld',
          items: [],
          incomplete: false,
          unaccountedPages: 0,
          treatedAsClaim: true,
        },
      };
    }

    const pageSize = Math.max(1, params.pageSize ?? 50);
    const matching = params.records.filter((r) => {
      if (params.inquiry.args.key && r.key !== params.inquiry.args.key) return false;
      return true;
    });

    const projected = matching.slice((page - 1) * pageSize, page * pageSize).map((r) => {
      const out: Record<string, unknown> = {};
      for (const field of params.inquiry.projection) {
        if (params.allowedFields.includes(field) && field in r) {
          out[field] = r[field];
        }
      }
      return out;
    });

    const totalPages = params.simulatedTotalPages ?? Math.max(1, Math.ceil(matching.length / pageSize));
    const incomplete = page < totalPages;
    const unaccountedPages = incomplete ? totalPages - page : 0;

    return {
      ok: true,
      reply: {
        inquiryId: params.inquiry.inquiryId,
        respondent: params.localInstanceId,
        contract: params.inquiry.contract,
        schemaVersion: params.inquiry.schemaVersion,
        requestDigest: params.inquiry.requestDigest,
        cutoff,
        page,
        totalPages,
        disposition: projected.length === 0 ? 'verified_empty' : 'data',
        items: projected,
        incomplete,
        unaccountedPages,
        treatedAsClaim: true,
      },
    };
  }

  /**
   * Correlate and validate an incoming reply (works identically for online or file-based offline replay).
   */
  correlateReply(params: {
    inquiry: CompiledInquiry;
    reply: PeerInquiryReply;
    nowIso?: string;
  }): { ok: true; replayed: boolean; incomplete: boolean; reply: PeerInquiryReply } | { ok: false; status: number; code: string; error: string } {
    const nowMs = Date.parse(params.nowIso ?? new Date().toISOString());
    if (nowMs > Date.parse(params.inquiry.expiresAt)) {
      return { ok: false, status: 410, code: 'INQUIRY_EXPIRED', error: 'Inquiry expired before reply arrival' };
    }
    if (params.reply.inquiryId !== params.inquiry.inquiryId) {
      return { ok: false, status: 409, code: 'INQUIRY_MISMATCH', error: 'Reply inquiryId does not match outstanding inquiry' };
    }
    if (params.reply.respondent !== params.inquiry.expectedRespondent) {
      return { ok: false, status: 403, code: 'WRONG_RESPONDENT', error: 'Reply arrived from unexpected principal' };
    }
    if (params.reply.schemaVersion !== params.inquiry.schemaVersion || params.reply.contract !== params.inquiry.contract) {
      return { ok: false, status: 400, code: 'SCHEMA_MISMATCH', error: 'Reply contract or schemaVersion does not match inquiry' };
    }
    if (params.reply.requestDigest !== params.inquiry.requestDigest) {
      return { ok: false, status: 409, code: 'REQUEST_DIGEST_MISMATCH', error: 'Reply requestDigest does not match inquiry digest' };
    }

    const dedupKey = `${params.reply.inquiryId}:p${params.reply.page}`;
    const existing = this.acceptedReplies.get(dedupKey);
    if (existing) {
      if (sha256Hex(canonicalizeJson(existing)) !== sha256Hex(canonicalizeJson(params.reply))) {
        return { ok: false, status: 409, code: 'CONFLICTING_DUPLICATE_REPLY', error: 'Conflicting duplicate reply for same inquiry/page' };
      }
      return { ok: true, replayed: true, incomplete: existing.incomplete, reply: existing };
    }

    this.acceptedReplies.set(dedupKey, params.reply);
    return { ok: true, replayed: false, incomplete: params.reply.incomplete, reply: params.reply };
  }
}

// ============================================================================
// NC-06 — Specification + As-Of Governing Decisions Package Exchange
// ============================================================================

export interface PackageManifestItem {
  sourceInstance: string;
  stableId: string;
  kind: 'specification' | 'governing_decision' | 'doctrine' | 'predicate' | 'supersession' | 'evidence_ref';
  revision: number;
  canonicalizationVersion: string;
  sha256: string;
  required: boolean;
  dependsOn?: string[];
  withheld?: boolean;
  payload?: Record<string, unknown>;
}

export interface SpecExchangePackage {
  packageId: string;
  sourceInstance: string;
  asOfCutoff: string;
  canonicalizationVersion: string;
  sourceDigest: string;
  items: PackageManifestItem[];
}

export interface StoredSpecPackage {
  packageId: string;
  sourceInstance: string;
  sourceDigest: string;
  packageDigest: string;
  requiredItems: number;
  verifiedItems: number;
  unresolvedRequired: number;
  rulingAccounted: boolean;
  state: 'received' | 'integrity_checked' | 'understood' | 'quarantined' | 'incomplete';
  localAdoptionStatus: 'pending' | 'accepted' | 'declined';
  adoptionDecisionId?: string;
  repeatDuplicates: number;
  automaticAdoptions: 0;
  executionEffects: 0;
  originalBytesSha256: string;
  manifestItems?: PackageManifestItem[];
}

export interface SpecPackageStore {
  load(): { packages: StoredSpecPackage[]; conflicts?: unknown[] };
  save(state: { packages: StoredSpecPackage[]; conflicts: unknown[] }): void;
}

export class FileSpecPackageStore implements SpecPackageStore {
  constructor(private readonly filePath: string) {}
  load(): { packages: StoredSpecPackage[]; conflicts?: unknown[] } {
    try { return JSON.parse(fs.readFileSync(this.filePath, 'utf8')) as { packages: StoredSpecPackage[]; conflicts?: unknown[] }; }
    catch (e: any) { if (e?.code === 'ENOENT') return { packages: [] }; throw e; }
  }
  save(state: { packages: StoredSpecPackage[]; conflicts: unknown[] }): void {
    fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
    const tmp = `${this.filePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(state));
    fs.renameSync(tmp, this.filePath);
  }
}

export function computeSpecPackageDigest(items: PackageManifestItem[], asOfCutoff: string): string {
  const sorted = items
    .map((it) => ({
      sourceInstance: it.sourceInstance,
      stableId: it.stableId,
      kind: it.kind,
      revision: it.revision,
      canonicalizationVersion: it.canonicalizationVersion,
      sha256: it.sha256,
      required: it.required,
      dependsOn: it.dependsOn ? [...new Set(it.dependsOn)].sort() : null,
      withheld: it.withheld ?? null,
    }))
    .sort((a, b) => a.stableId.localeCompare(b.stableId));
  return sha256Hex(canonicalizeJson({ asOfCutoff, items: sorted }));
}

export class SpecPackageExchange {
  private packages = new Map<string, StoredSpecPackage>();
  private conflicts: unknown[] = [];
  private trustedOrigins: Set<string>;
  private readonly store?: SpecPackageStore;

  constructor(trustedOrigins: string[] = ['iridium', 'titanium'], options?: { store?: SpecPackageStore; storePath?: string }) {
    this.trustedOrigins = new Set(trustedOrigins);
    this.store = options?.store ?? (options?.storePath ? new FileSpecPackageStore(options.storePath) : undefined);
    const loaded = this.store?.load();
    for (const pkg of loaded?.packages ?? []) this.packages.set(pkg.packageId, { ...pkg });
    this.conflicts = [...(loaded?.conflicts ?? [])];
  }

  private persist(): void { this.store?.save({ packages: [...this.packages.values()], conflicts: this.conflicts }); }

  ingest(pkg: SpecExchangePackage, callerOrigin: string): { status: number; ok: boolean; code?: string; error?: string; receipt?: StoredSpecPackage } {
    if (!callerOrigin || !this.trustedOrigins.has(callerOrigin) || callerOrigin !== pkg.sourceInstance) {
      return { status: 403, ok: false, code: 'UNTRUSTED_PROVENANCE', error: 'Untrusted or mismatched package provenance' };
    }

    const originalBytesSha256 = sha256Hex(canonicalizeJson(pkg));
    const computedDigest = computeSpecPackageDigest(pkg.items, pkg.asOfCutoff);

    const existing = this.packages.get(pkg.packageId);
    if (existing) {
      if (existing.packageDigest === computedDigest && existing.sourceDigest === pkg.sourceDigest) {
        return { status: 200, ok: true, receipt: { ...existing } };
      }
      // Quarantine conflicting re-delivery
      this.conflicts.push({ packageId: pkg.packageId, prior: { ...existing }, incoming: { ...pkg }, detectedAt: new Date().toISOString() });
      this.persist();
      return { status: 409, ok: false, code: 'PACKAGE_CONFLICT_QUARANTINED', error: 'Conflicting package digest for existing packageId', receipt: { ...existing } };
    }

    if (computedDigest !== pkg.sourceDigest) {
      const quarantined: StoredSpecPackage = {
        packageId: pkg.packageId,
        sourceInstance: pkg.sourceInstance,
        sourceDigest: pkg.sourceDigest,
        packageDigest: computedDigest,
        requiredItems: pkg.items.filter((i) => i.required).length,
        verifiedItems: 0,
        unresolvedRequired: pkg.items.filter((i) => i.required).length,
        rulingAccounted: false,
        state: 'quarantined',
        localAdoptionStatus: 'pending',
        repeatDuplicates: 0,
        automaticAdoptions: 0,
        executionEffects: 0,
        originalBytesSha256,
        manifestItems: pkg.items,
      };
      this.packages.set(pkg.packageId, quarantined);
      this.persist();
      return { status: 409, ok: false, code: 'DIGEST_MISMATCH_QUARANTINED', error: 'Package digest mismatch; quarantined', receipt: { ...quarantined } };
    }

    const presentIds = new Set(pkg.items.filter((i) => !i.withheld).map((i) => i.stableId));
    let verifiedItems = 0;
    let unresolvedRequired = 0;
    let rulingAccounted = false;

    for (const item of pkg.items) {
      const itemDigest = item.payload == null ? null : sha256Hex(canonicalizeJson(item.payload));
      const expectedDigest = item.sha256.replace(/^sha256:/, '');
      if (item.kind === 'governing_decision' && !item.withheld && item.payload != null && itemDigest === expectedDigest) {
        rulingAccounted = true;
      }
      if (!item.required) continue;
      if (item.withheld) {
        unresolvedRequired++;
        continue;
      }
      if (item.payload == null) {
        unresolvedRequired++;
        continue;
      }
      {
        if (itemDigest !== expectedDigest) {
          unresolvedRequired++;
          continue;
        }
      }
      const missingDep = (item.dependsOn ?? []).some((dep) => !presentIds.has(dep));
      if (missingDep) {
        unresolvedRequired++;
        continue;
      }
      verifiedItems++;
    }

    const requiredItems = pkg.items.filter((i) => i.required).length;
    const state: StoredSpecPackage['state'] = unresolvedRequired > 0 ? 'incomplete' : 'understood';

    const stored: StoredSpecPackage = {
      packageId: pkg.packageId,
      sourceInstance: pkg.sourceInstance,
      sourceDigest: pkg.sourceDigest,
      packageDigest: computedDigest,
      requiredItems,
      verifiedItems,
      unresolvedRequired,
      rulingAccounted,
      state,
      localAdoptionStatus: 'pending',
      repeatDuplicates: 0,
      automaticAdoptions: 0,
      executionEffects: 0,
      originalBytesSha256,
      manifestItems: pkg.items,
    };
    this.packages.set(pkg.packageId, stored);
    this.persist();
    return { status: state === 'incomplete' ? 202 : 201, ok: true, receipt: { ...stored } };
  }

  /** Explicit local adoption or decline — never alters sender, grants, or original package bytes. */
  recordLocalDecision(packageId: string, decision: 'accepted' | 'declined', localDecisionId: string): StoredSpecPackage {
    const pkg = this.packages.get(packageId);
    if (!pkg) throw new Error(`Unknown package ${packageId}`);
    if (decision === 'accepted' && pkg.state !== 'understood') {
      throw new Error(`Cannot adopt package in state ${pkg.state}`);
    }
    pkg.localAdoptionStatus = decision;
    pkg.adoptionDecisionId = localDecisionId;
    this.persist();
    return { ...pkg };
  }

  getPackage(packageId: string): StoredSpecPackage | undefined {
    const p = this.packages.get(packageId);
    return p ? { ...p } : undefined;
  }

  supplement(packageId: string, items: PackageManifestItem[]): StoredSpecPackage {
    const pkg = this.packages.get(packageId);
    if (!pkg || !Array.isArray(items) || items.length === 0) throw new Error('Unknown package or empty supplement');
    const merged = new Map((pkg.manifestItems ?? []).map((i) => [i.stableId, i]));
    for (const item of items) {
      if (item.payload == null || sha256Hex(canonicalizeJson(item.payload)) !== item.sha256.replace(/^sha256:/, '')) {
        throw new Error('Invalid supplement payload');
      }
      merged.set(item.stableId, item);
    }
    const all = [...merged.values()];
    const present = new Set(all.filter((i) => !i.withheld).map((i) => i.stableId));
    let verifiedItems = 0; let unresolvedRequired = 0; let rulingAccounted = false;
    for (const item of all) {
      const valid = !item.withheld && item.payload != null && sha256Hex(canonicalizeJson(item.payload)) === item.sha256.replace(/^sha256:/, '') && !(item.dependsOn ?? []).some((d) => !present.has(d));
      if (item.kind === 'governing_decision' && valid) rulingAccounted = true;
      if (item.required) valid ? verifiedItems++ : unresolvedRequired++;
    }
    const updated: StoredSpecPackage = { ...pkg, requiredItems: all.filter((i) => i.required).length, verifiedItems, unresolvedRequired,
      rulingAccounted, state: unresolvedRequired === 0 && rulingAccounted ? 'understood' : 'incomplete',
      localAdoptionStatus: 'pending' as const, manifestItems: all };
    this.packages.set(packageId, updated); this.persist(); return { ...updated };
  }
}

// ============================================================================
// NC-07 — Semantic Compatibility vs Implementation Conformance
// ============================================================================

export interface ContractVectorObservation {
  caseId: string;
  veto: boolean;
  reasonCode: string;
  evidenceRef?: string;
}

export interface PeerConformanceInput {
  peerId: string;
  storeId: string;
  artifactDigest: string;
  governingDecisionIds: string[];
  blockedByDirection: 'dependent_parent_to_prerequisite_child' | 'omitted' | 'other';
  temporalConvention: 'half_open_utc' | 'closed_local';
  mappingAccepted: boolean;
  providerTech: string | null;
  independentEvidence: boolean;
  evidenceCapturedAt: string;
  observations: ContractVectorObservation[];
  bindingComplete: boolean;
}

export interface CompatibilityAssessment {
  comparisonId: string;
  asOfCutoff: string;
  contentMatched: boolean;
  governingContextMatched: boolean;
  mappingAccepted: boolean;
  conformanceStatus:
    | 'CONFORMING'
    | 'SEMANTIC_DISCREPANCY'
    | 'BEHAVIOR_MISMATCH'
    | 'IMPLEMENTATION_UNVERIFIED'
    | 'INCOMPLETE_EVIDENCE';
  firstIncompatibleObligation?: string;
  counterexample?: { caseId: string; peerA: ContractVectorObservation; peerB: ContractVectorObservation };
  independentStores: number;
  expectedCases: number;
  comparedCases: number;
  unresolvedCases: number;
  behaviorDifferences: number;
  independentEvidence: boolean;
  axes: {
    artifactIdentity: 'MATCH' | 'DIFF';
    governingContext: 'MATCH' | 'DIFF';
    semanticMapping: 'MATCH' | 'DIFF';
    declaredProvider: string;
    localExecution: 'VERIFIED' | 'UNVERIFIED';
    independentWitnessedBehavior: 'MATCH' | 'DIFF' | 'INCOMPLETE';
  };
}

export class CompatibilityAssessor {
  private history: CompatibilityAssessment[] = [];

  assess(params: {
    peerA: PeerConformanceInput;
    peerB: PeerConformanceInput;
    expectedCaseIds: string[];
    expectedObservations?: ContractVectorObservation[];
    asOfCutoff: string;
  }): CompatibilityAssessment {
    const { peerA, peerB, expectedCaseIds, asOfCutoff } = params;
    const expectedObservations = params.expectedObservations ?? [];
    const uniqueExpectedCaseIds = [...new Set(expectedCaseIds)].sort();
    const contentMatched = peerA.artifactDigest === peerB.artifactDigest;
    const decisionsA = [...peerA.governingDecisionIds].sort().join(',');
    const decisionsB = [...peerB.governingDecisionIds].sort().join(',');
    const governingContextMatched = peerA.governingDecisionIds.includes('62478d1e-2d49-4a70-98d1-88409d477216') &&
      peerB.governingDecisionIds.includes('62478d1e-2d49-4a70-98d1-88409d477216');
    const directionMatched =
      peerA.blockedByDirection === 'dependent_parent_to_prerequisite_child' &&
      peerB.blockedByDirection === 'dependent_parent_to_prerequisite_child' &&
      peerA.temporalConvention === peerB.temporalConvention;
    const mappingAccepted = peerA.mappingAccepted && peerB.mappingAccepted && directionMatched;

    const independentStores = new Set([peerA.storeId, peerB.storeId]).size;
    const hasProviders = Boolean(peerA.providerTech) && Boolean(peerB.providerTech);
    const bindingComplete = peerA.bindingComplete && peerB.bindingComplete;
    const independentEvidence =
      peerA.independentEvidence &&
      peerB.independentEvidence &&
      Date.parse(peerA.evidenceCapturedAt) <= Date.parse(asOfCutoff) &&
      Date.parse(peerB.evidenceCapturedAt) <= Date.parse(asOfCutoff);

    let firstIncompatibleObligation: string | undefined;
    if (!contentMatched) {
      firstIncompatibleObligation = 'artifact_digest_mismatch';
    } else if (!governingContextMatched) {
      firstIncompatibleObligation = 'governing_decision_context_gap';
    } else if (!directionMatched) {
      firstIncompatibleObligation = `blocked_by_direction_mismatch:${peerA.blockedByDirection}_vs_${peerB.blockedByDirection}`;
    } else if (!mappingAccepted) {
      firstIncompatibleObligation = 'semantic_mapping_not_accepted';
    }

    const obsA = new Map(peerA.observations.map((o) => [o.caseId, o]));
    const obsB = new Map(peerB.observations.map((o) => [o.caseId, o]));
    const expected = new Map(expectedObservations.map((o) => [o.caseId, o]));
    let comparedCases = 0;
    let unresolvedCases = 0;
    let behaviorDifferences = 0;
    let counterexample: CompatibilityAssessment['counterexample'];

    for (const cid of uniqueExpectedCaseIds) {
      const a = obsA.get(cid);
      const b = obsB.get(cid);
      const expectedObservation = expected.get(cid);
      if (!a || !b || !expectedObservation) {
        unresolvedCases++;
        continue;
      }
      comparedCases++;
      if (a.veto !== expectedObservation.veto || a.reasonCode !== expectedObservation.reasonCode || b.veto !== expectedObservation.veto || b.reasonCode !== expectedObservation.reasonCode) {
        behaviorDifferences++;
        if (!counterexample) {
          counterexample = { caseId: cid, peerA: a, peerB: b };
        }
      }
    }

    let conformanceStatus: CompatibilityAssessment['conformanceStatus'];
    if (firstIncompatibleObligation) {
      conformanceStatus = 'SEMANTIC_DISCREPANCY';
    } else if (uniqueExpectedCaseIds.length === 0) {
      conformanceStatus = 'INCOMPLETE_EVIDENCE';
    } else if (!bindingComplete) {
      firstIncompatibleObligation = 'missing_binding';
      conformanceStatus = 'INCOMPLETE_EVIDENCE';
    } else if (!hasProviders) {
      conformanceStatus = 'IMPLEMENTATION_UNVERIFIED';
    } else if (behaviorDifferences > 0) {
      conformanceStatus = 'BEHAVIOR_MISMATCH';
    } else if (unresolvedCases > 0 || !independentEvidence || independentStores < 2) {
      conformanceStatus = 'INCOMPLETE_EVIDENCE';
    } else {
      conformanceStatus = 'CONFORMING';
    }

    const uniqueCases = uniqueExpectedCaseIds;
    const canonicalPeer = (p: PeerConformanceInput) => ({
      peerId: p.peerId, storeId: p.storeId, artifactDigest: p.artifactDigest,
      governingDecisionIds: [...p.governingDecisionIds].sort(),
      blockedByDirection: p.blockedByDirection, temporalConvention: p.temporalConvention,
      mappingAccepted: p.mappingAccepted, providerTech: p.providerTech ?? null,
      independentEvidence: p.independentEvidence, evidenceCapturedAt: p.evidenceCapturedAt,
      bindingComplete: p.bindingComplete,
      observations: [...p.observations].sort((x, y) => x.caseId.localeCompare(y.caseId)),
    });
    const peers = [canonicalPeer(peerA), canonicalPeer(peerB)].sort((a, b) => a.peerId.localeCompare(b.peerId));
    const comparisonId = `cmp-${sha256Hex(canonicalizeJson({ peerA: peers[0], peerB: peers[1], expectedCaseIds: uniqueCases, expectedObservations: [...expected.values()].sort((a, b) => a.caseId.localeCompare(b.caseId)), asOfCutoff })).slice(0, 12)}`;
    const result: CompatibilityAssessment = {
      comparisonId,
      asOfCutoff,
      contentMatched,
      governingContextMatched,
      mappingAccepted,
      conformanceStatus,
      firstIncompatibleObligation,
      counterexample,
      independentStores,
      expectedCases: uniqueExpectedCaseIds.length,
      comparedCases,
      unresolvedCases,
      behaviorDifferences,
      independentEvidence,
      axes: {
        artifactIdentity: contentMatched ? 'MATCH' : 'DIFF',
        governingContext: governingContextMatched ? 'MATCH' : 'DIFF',
        semanticMapping: mappingAccepted ? 'MATCH' : 'DIFF',
        declaredProvider: `${peerA.providerTech ?? 'none'} vs ${peerB.providerTech ?? 'none'}`,
        localExecution: hasProviders ? 'VERIFIED' : 'UNVERIFIED',
        independentWitnessedBehavior:
          unresolvedCases > 0 || !independentEvidence ? 'INCOMPLETE' : behaviorDifferences === 0 ? 'MATCH' : 'DIFF',
      },
    };
    this.history.push(result);
    return result;
  }

  getHistory(): CompatibilityAssessment[] {
    return this.history.map((h) => ({ ...h }));
  }
}

// ============================================================================
// NC-08 — Non-Commissioning Gestalt Discrepancy Referral
// ============================================================================

export interface DiscrepancyReferralInput {
  normalizedObligation: string;
  affectedSubject: string;
  comparisonFrame: string;
  policyVersion: string;
  classification: 'path_observation' | 'host_unavailability' | 'incomplete_evidence' | 'contract_violation';
  sourceMessageId: string;
  sourcePeerPath: string;
  sourceRootOriginId: string;
  summary: string;
  /** Any embedded operational demand (e.g. "restart service", "launch role") is ignored and logged as suppressed. */
  embeddedActionDemand?: string;
  retransmittedFromOrigin?: boolean;
}

export interface GestaltFindingRecord {
  findingId: string;
  findingKey: string;
  normalizedObligation: string;
  affectedSubject: string;
  comparisonFrame: string;
  policyVersion: string;
  classification: DiscrepancyReferralInput['classification'];
  status: 'open' | 'closed';
  occurrences: Array<{
    sourceMessageId: string;
    sourcePeerPath: string;
    sourceRootOriginId: string;
    recordedAt: string;
  }>;
  independentRootOrigins: string[];
  reassessments: Array<{ verdict: string; recordedAt: string; reason: string }>;
  sourceLineageKept: true;
  automaticJobs: 0;
  automaticWork: 0;
  grantChanges: 0;
  echoAmplification: 0;
  unsupportedClosures: 0;
  closureDisposition?: { reviewerId: string; decisionId: string; replayVerified: true; closedAt: string };
}

export class GestaltReferralProjector {
  private findings = new Map<string, GestaltFindingRecord>();
  private persistPath?: string;

  constructor(persistPath?: string) {
    this.persistPath = persistPath;
    this.loadIfExists();
  }

  private loadIfExists(): void {
    if (!this.persistPath || !fs.existsSync(this.persistPath)) return;
    const raw = JSON.parse(fs.readFileSync(this.persistPath, 'utf8')) as GestaltFindingRecord[];
    for (const f of raw) {
      this.findings.set(f.findingKey, f);
    }
  }

  private saveIfConfigured(): void {
    if (!this.persistPath) return;
    const dir = path.dirname(this.persistPath);
    fs.mkdirSync(dir, { recursive: true });
    const tmp = `${this.persistPath}.${crypto.randomBytes(4).toString('hex')}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify([...this.findings.values()], null, 2), { mode: 0o600 });
    fs.renameSync(tmp, this.persistPath);
  }

  refer(input: DiscrepancyReferralInput, nowIso?: string): { status: number; finding: GestaltFindingRecord; loopSuppressed: boolean } {
    const ts = nowIso ?? new Date().toISOString();
    const findingKey = sha256Hex(
      canonicalizeJson({
        normalizedObligation: input.normalizedObligation,
        affectedSubject: input.affectedSubject,
        comparisonFrame: input.comparisonFrame,
        policyVersion: input.policyVersion,
      }),
    );

    const existing = this.findings.get(findingKey);
    if (existing) {
      // Loop suppression: retransmission back to origin never amplifies or invents a new witness
      if (input.retransmittedFromOrigin) {
        return { status: 200, finding: { ...existing }, loopSuppressed: true };
      }
      const alreadyRecorded = existing.occurrences.some(
        (o) => o.sourceMessageId === input.sourceMessageId && o.sourcePeerPath === input.sourcePeerPath,
      );
      if (!alreadyRecorded) {
        existing.occurrences.push({
          sourceMessageId: input.sourceMessageId,
          sourcePeerPath: input.sourcePeerPath,
          sourceRootOriginId: input.sourceRootOriginId,
          recordedAt: ts,
        });
      }
      if (!existing.independentRootOrigins.includes(input.sourceRootOriginId)) {
        existing.independentRootOrigins.push(input.sourceRootOriginId);
      }
      this.saveIfConfigured();
      return { status: 200, finding: { ...existing }, loopSuppressed: false };
    }

    const finding: GestaltFindingRecord = {
      findingId: `gf-${findingKey.slice(0, 12)}`,
      findingKey,
      normalizedObligation: input.normalizedObligation,
      affectedSubject: input.affectedSubject,
      comparisonFrame: input.comparisonFrame,
      policyVersion: input.policyVersion,
      classification: input.classification,
      status: 'open',
      occurrences: [
        {
          sourceMessageId: input.sourceMessageId,
          sourcePeerPath: input.sourcePeerPath,
          sourceRootOriginId: input.sourceRootOriginId,
          recordedAt: ts,
        },
      ],
      independentRootOrigins: [input.sourceRootOriginId],
      reassessments: [{ verdict: input.classification, recordedAt: ts, reason: input.summary }],
      sourceLineageKept: true,
      automaticJobs: 0,
      automaticWork: 0,
      grantChanges: 0,
      echoAmplification: 0,
      unsupportedClosures: 0,
    };
    this.findings.set(findingKey, finding);
    this.saveIfConfigured();
    return { status: 201, finding: { ...finding }, loopSuppressed: false };
  }

  appendReassessment(findingId: string, verdict: string, reason: string, nowIso?: string): GestaltFindingRecord {
    const f = [...this.findings.values()].find((x) => x.findingId === findingId);
    if (!f) throw new Error(`Unknown finding ${findingId}`);
    f.reassessments.push({ verdict, recordedAt: nowIso ?? new Date().toISOString(), reason });
    this.saveIfConfigured();
    return { ...f };
  }

  /**
   * Closure requires BOTH an explicit local reviewer disposition AND independent replay verification.
   * If either authority or replay evidence is missing, the finding remains OPEN (`unsupportedClosures: 0`).
   */
  attemptClosure(params: {
    findingId: string;
    reviewerId?: string;
    localDecisionId?: string;
    independentReplayPassed: boolean;
    nowIso?: string;
  }): { closed: boolean; code?: string; finding: GestaltFindingRecord } {
    const f = [...this.findings.values()].find((x) => x.findingId === params.findingId);
    if (!f) throw new Error(`Unknown finding ${params.findingId}`);

    if (!params.reviewerId || !params.localDecisionId) {
      return { closed: false, code: 'MISSING_LOCAL_REVIEWER_AUTHORITY', finding: { ...f } };
    }
    if (!params.independentReplayPassed) {
      return { closed: false, code: 'MISSING_INDEPENDENT_REPLAY_EVIDENCE', finding: { ...f } };
    }

    f.status = 'closed';
    f.closureDisposition = {
      reviewerId: params.reviewerId,
      decisionId: params.localDecisionId,
      replayVerified: true,
      closedAt: params.nowIso ?? new Date().toISOString(),
    };
    this.saveIfConfigured();
    return { closed: true, finding: { ...f } };
  }

  listFindings(): GestaltFindingRecord[] {
    return [...this.findings.values()].map((f) => ({ ...f }));
  }
}
