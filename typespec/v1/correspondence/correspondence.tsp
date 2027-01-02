import "@typespec/http";

using TypeSpec.Http;

/**
 * Nexus-to-Nexus Correspondence Contract v1 (NC-01 through NC-08).
 * Protocol-neutral envelope, external observation intake, epistemic separation,
 * peer disclosure discovery, local slash-command inquiry compilation,
 * specification+decisions package exchange, semantic/conformance assessment,
 * and non-commissioning Gestalt discrepancy referral.
 */
@service(#{ title: "Nexus Correspondence Service" })
namespace Nexus.Correspondence.V1;

enum AdapterKind {
  rest,
  mcp,
  file,
}

enum EnvelopeKind {
  observation_report,
  correction,
  retraction,
  inquiry,
  inquiry_response,
  spec_package,
  discrepancy_referral,
}

enum ReceiptState {
  stored,
  replayed,
  quarantined_collision,
  unresolved_predecessor,
}

enum AssessmentVerdict {
  SUPPORTED,
  REFUTED,
  UNDETERMINED,
  CONFLICTING,
  INAPPLICABLE,
}

model CorrespondenceEnvelope {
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
  body: Record<unknown>;
}

model DeliveryAttempt {
  attemptId: string;
  adapter: AdapterKind;
  receivedAt: string;
  callerOrigin: string;
}

model CorrespondenceReceipt {
  correspondenceId: string;
  receiptId: string;
  originId: string;
  messageId: string;
  contentDigest: string;
  state: ReceiptState;
  receiptOnly: boolean;
  replayed: boolean;
  deliveryCount: int32;
  lineageChain: string[];
  directDotsAdvertised: boolean;
  recordedAt: string;
}

model PublishedContractSummary {
  contractName: string;
  version: string;
  approvedFields: string[];
  maxPageSize: int32;
  verificationState: "locally_verified" | "unverified_claim";
}

model RoleOpportunitySummary {
  opportunityId: string;
  role: string;
  scope: string;
  channel: string;
  requiredDoctrineDigest: string;
  maxTtlSeconds: int32;
  maxBudgetUnits: int32;
  classification: "public" | "internal" | "restricted" | "confidential";
  verificationState: "locally_verified" | "unverified_claim";
}

model PeerDiscoveryResponse {
  peerInstanceId: string;
  audience: string;
  policyVersion: string;
  negotiatedRevision: string;
  contracts: PublishedContractSummary[];
  opportunities?: RoleOpportunitySummary[];
  claimsAutoTrusted: boolean;
  directDotsAdvertised: boolean;
}

model VisitingAdmissionRequest {
  originInstanceId: string;
  homeLeaseRef: string;
  role: string;
  requestedScope: string;
  channel: string;
  ttlSeconds: int32;
  budgetUnits: int32;
  presentedDoctrineDigest: string;
}

model VisitingAdmissionVerdict {
  verdict: "admitted" | "denied";
  reason: string;
  ambientAccessGranted: boolean;
  automaticWorkCommissioned: int32;
  opportunityId?: string;
}

model CompiledPeerInquiry {
  inquiryId: string;
  expectedRespondent: string;
  intendedAudience: string;
  contract: string;
  schemaVersion: string;
  args: Record<unknown>;
  projection: string[];
  policyVersion: string;
  expiresAt: string;
  maxBytes: int32;
  maxPages: int32;
  maxHops: int32;
  requestDigest: string;
  rawDispatches: int32;
  mutations: int32;
}

model PackageManifestItem {
  sourceInstance: string;
  stableId: string;
  kind: "specification" | "governing_decision" | "doctrine" | "predicate" | "supersession" | "evidence_ref";
  revision: int32;
  canonicalizationVersion: string;
  sha256: string;
  required: boolean;
  dependsOn?: string[];
  withheld?: boolean;
  payload?: Record<unknown>;
}

model SpecPackageIntakeRequest {
  packageId: string;
  sourceInstance: string;
  asOfCutoff: string;
  canonicalizationVersion: string;
  sourceDigest: string;
  items: PackageManifestItem[];
}

model PackageSignature {
  algorithm: "ed25519" | "hmac-sha256";
  keyId: string;
  originId: string;
  signedAt: string;
  signatureB64: string;
}

model SignedPackageBundle {
  bundleVersion: "1.0";
  `package`: SpecPackageIntakeRequest;
  signature: PackageSignature;
  bundleSha256: string;
}

model PeerAuthHeaders {
  @header("x-correspondence-origin")
  originId: string;

  @header("x-correspondence-key-id")
  keyId?: string;

  @header("x-correspondence-timestamp")
  timestamp?: string;

  @header("x-correspondence-signature")
  signature?: string;
}

model ContractVectorObservation {
  caseId: string;
  veto: boolean;
  reasonCode: string;
  evidenceRef?: string;
}

model PeerConformanceInput {
  peerId: string;
  storeId: string;
  artifactDigest: string;
  governingDecisionIds: string[];
  blockedByDirection: "dependent_parent_to_prerequisite_child" | "omitted" | "other";
  temporalConvention: "half_open_utc" | "closed_local";
  mappingAccepted: boolean;
  providerTech?: string;
  independentEvidence: boolean;
  evidenceCapturedAt: string;
  observations: ContractVectorObservation[];
  bindingComplete: boolean;
}

model CompatibilityAssessmentRequest {
  peerA: PeerConformanceInput;
  peerB: PeerConformanceInput;
  expectedCaseIds: string[];
  expectedObservations: ContractVectorObservation[];
  asOfCutoff: string;
}

model DiscrepancyReferralRequest {
  normalizedObligation: string;
  affectedSubject: string;
  comparisonFrame: string;
  policyVersion: string;
  classification: "path_observation" | "host_unavailability" | "incomplete_evidence" | "contract_violation";
  sourceMessageId: string;
  sourcePeerPath: string;
  sourceRootOriginId: string;
  summary: string;
  embeddedActionDemand?: string;
  retransmittedFromOrigin?: boolean;
}

model SpecPackageReceipt {
  packageId: string;
  sourceInstance: string;
  packageDigest: string;
  sourceDigest: string;
  requiredItems: int32;
  verifiedItems: int32;
  unresolvedRequired: int32;
  state: "received" | "integrity_checked" | "understood" | "quarantined" | "incomplete";
  localAdoptionStatus: "pending" | "accepted" | "declined";
  automaticAdoptions: int32;
  executionEffects: int32;
  rulingAccounted: boolean;
}

model CompatibilityAssessmentResult {
  comparisonId: string;
  contentMatched: boolean;
  governingContextMatched: boolean;
  mappingAccepted: boolean;
  conformanceStatus: "CONFORMING" | "SEMANTIC_DISCREPANCY" | "BEHAVIOR_MISMATCH" | "IMPLEMENTATION_UNVERIFIED" | "INCOMPLETE_EVIDENCE";
  firstIncompatibleObligation?: string;
  independentStores: int32;
  expectedCases: int32;
  comparedCases: int32;
  unresolvedCases: int32;
  behaviorDifferences: int32;
  independentEvidence: boolean;
  asOfCutoff: string;
}

model GestaltReferralFinding {
  findingId: string;
  findingKey: string;
  classification: "path_observation" | "host_unavailability" | "incomplete_evidence" | "contract_violation";
  status: "open" | "closed";
  occurrenceCount: int32;
  sourceLineageKept: boolean;
  automaticJobs: int32;
  automaticWork: int32;
  grantChanges: int32;
  echoAmplification: int32;
  unsupportedClosures: int32;
}

@route("/api/correspondence")
interface CorrespondenceApi {
  @post
  @route("/reports")
  submitObservationReport(
    @header("x-correspondence-origin") callerOrigin: string,
    @body envelope: CorrespondenceEnvelope,
  ): {
    @statusCode statusCode: 201 | 200;
    @body receipt: CorrespondenceReceipt;
  } | {
    @statusCode statusCode: 400 | 401 | 403 | 409 | 413 | 503;
    @body error: { error: string; code: string; details?: Record<unknown> };
  };

  @get
  @route("/receipts/{receiptId}")
  getReceipt(
    @header("x-correspondence-origin") callerOrigin: string,
    @path receiptId: string,
  ): CorrespondenceReceipt | {
    @statusCode statusCode: 401 | 403 | 404;
    @body error: { error: string; code: string };
  };

  @get
  @route("/discovery")
  discoverCapabilities(
    @header("x-correspondence-origin") callerOrigin: string,
    @query audience: string,
    @query revisions?: string,
  ): PeerDiscoveryResponse | {
    @statusCode statusCode: 401 | 403 | 409;
    @body error: { error: string; code: string };
  };

  @post
  @route("/admissions/evaluate")
  evaluateVisitingAdmission(
    @header("x-correspondence-origin") callerOrigin: string,
    @body request: VisitingAdmissionRequest,
  ): {
    @statusCode statusCode: 200;
    @body verdict: VisitingAdmissionVerdict;
  } | {
    @statusCode statusCode: 409;
    @body verdict: VisitingAdmissionVerdict;
  } | {
    @statusCode statusCode: 400 | 401 | 403;
    @body error: { error: string; code: string };
  };

  @post
  @route("/inquiries/compile")
  compileSlashInquiry(
    @body payload: { input: string; policyVersion?: string; asOf?: string },
  ): CompiledPeerInquiry | {
    @statusCode statusCode: 400 | 403;
    @body error: { error: string; code: string };
  };

  @post
  @route("/packages")
  ingestSpecPackage(
    @header("x-correspondence-origin") callerOrigin: string,
    @body pkg: SpecPackageIntakeRequest,
  ): SpecPackageReceipt | {
    @statusCode statusCode: 400 | 401 | 403 | 409;
    @body error: { error: string; code: string };
  };

  @post
  @route("/compatibility/assess")
  assessCompatibility(
    @body payload: CompatibilityAssessmentRequest,
  ): CompatibilityAssessmentResult | {
    @statusCode statusCode: 400;
    @body error: { error: string; code: string };
  };

  @post
  @route("/referrals")
  referDiscrepancy(
    @body payload: DiscrepancyReferralRequest,
  ): GestaltReferralFinding | {
    @statusCode statusCode: 400 | 409 | 429;
    @body error: { error: string; code: string };
  };
}
