package org.nexus.correspondence.model;

import java.time.Instant;
import java.util.List;
import java.util.Map;

/** Immutable wire and assessment models. Incoming data never carries an executable operation. */
public final class CorrespondenceModels {
    private CorrespondenceModels() {}
    public enum Kind { observation_report, correction, retraction, inquiry, inquiry_response, spec_package, discrepancy_referral }
    public enum State { stored, replayed, quarantined_collision, unresolved_predecessor }
    public enum Disposition { SUPPORTED, REFUTED, UNDETERMINED, CONFLICTING, INAPPLICABLE }
    public record Envelope(String envelopeVersion, String originId, String messageId, String targetInstance,
                           String sentAt, Kind kind, String classification, String quotesMessageId,
                           String supersedesMessageId, String retractsMessageId, Map<String,Object> body) {}
    public record Receipt(String correspondenceId, String receiptId, String originId, String messageId,
                          String contentDigest, String rawDigest, State state, boolean receiptOnly,
                          boolean replayed, int deliveryCount, List<String> lineageChain, Instant recordedAt) {}
    public record Delivery(String attemptId, String adapter, String callerOrigin, Instant receivedAt) {}
    public record Evidence(String rootOrigin, boolean supports, boolean readable, String scope, String proposition, String subject, String vantage, String frame, double authorityWeight) {
        public Evidence(String rootOrigin, boolean supports, boolean readable, String scope, String proposition) { this(rootOrigin,supports,readable,scope,proposition,null,null,null,1.0); }
    }
    public record Assessment(String assessmentId, String claimId, String proposition, Disposition verdict,
                             int independentSupporting, int independentContrary, int echoesIgnored,
                             int outOfFrame, int unreadable, List<String> reasons,
                             Instant validAt, Instant recordedCutoff, List<Assessment> history) {
        public Assessment(String assessmentId, String claimId, String proposition, Disposition verdict,
                          int independentSupporting, int independentContrary, int echoesIgnored,
                          int outOfFrame, int unreadable, List<String> reasons) {
            this(assessmentId, claimId, proposition, verdict, independentSupporting, independentContrary,
                    echoesIgnored, outOfFrame, unreadable, reasons, Instant.now(), Instant.now(), List.of());
        }
    }
    public record ManifestItem(String sourceInstance, String stableId, String kind, int revision,
                               String canonicalizationVersion, String sha256, boolean required,
                               List<String> dependsOn, Boolean withheld, Map<String,?> payload) {}
    public record PackageRequest(String packageId, String sourceInstance, String asOfCutoff,
                                 String canonicalizationVersion, String sourceDigest, List<ManifestItem> items) {}
    public record PackageReceipt(String packageId, String sourceInstance, String packageDigest, String sourceDigest,
                                 int requiredItems, int verifiedItems, int unresolvedRequired, boolean rulingAccounted,
                                 String state, String localAdoptionStatus, int automaticAdoptions, int executionEffects) {}
    public record Observation(String caseId, boolean veto, String reasonCode, String evidenceRef) {}
    public record Peer(String peerId, String storeId, String artifactDigest, List<String> governingDecisionIds,
                       String blockedByDirection, String temporalConvention, boolean mappingAccepted,
                       String providerTech, boolean independentEvidence, String evidenceCapturedAt,
                       List<Observation> observations, boolean bindingComplete) {
        public Peer(String peerId, String storeId, String artifactDigest, List<String> governingDecisionIds,
                    String blockedByDirection, String temporalConvention, boolean mappingAccepted,
                    String providerTech, boolean independentEvidence, String evidenceCapturedAt,
                    List<Observation> observations) {
            this(peerId, storeId, artifactDigest, governingDecisionIds, blockedByDirection, temporalConvention,
                    mappingAccepted, providerTech, independentEvidence, evidenceCapturedAt, observations, false);
        }
    }
    public record CompatibilityRequest(Peer peerA, Peer peerB, List<String> expectedCaseIds,
                                       List<Observation> expectedObservations, String asOfCutoff) {
        public CompatibilityRequest(Peer peerA, Peer peerB, List<String> expectedCaseIds, String asOfCutoff) {
            this(peerA, peerB, expectedCaseIds, List.of(), asOfCutoff);
        }
    }
    public record CompatibilityResult(String comparisonId, boolean contentMatched, boolean governingContextMatched,
                                      boolean mappingAccepted, String conformanceStatus, String firstIncompatibleObligation,
                                      int independentStores, int expectedCases, int comparedCases, int unresolvedCases,
                                      int behaviorDifferences, boolean independentEvidence, String asOfCutoff) {}
    public record ReferralRequest(String normalizedObligation, String affectedSubject, String comparisonFrame,
                                  String policyVersion, String classification, String sourceMessageId,
                                  String sourcePeerPath, String sourceRootOriginId, String summary,
                                  String embeddedActionDemand, Boolean retransmittedFromOrigin) {}
    public record Finding(String findingId, String findingKey, String classification, int occurrenceCount,
                          List<String> sourceLineage, boolean sourceLineageKept, int automaticJobs,
                          int automaticWork, int grantChanges, int echoAmplification, int unsupportedClosures,
                          List<String> occurrences, List<String> reassessments, boolean closed,
                          String closedBy, String closureEvidence) {
        public Finding(String findingId, String findingKey, String classification, int occurrenceCount,
                       List<String> sourceLineage, boolean sourceLineageKept, int automaticJobs,
                       int automaticWork, int grantChanges, int echoAmplification, int unsupportedClosures) {
            this(findingId, findingKey, classification, occurrenceCount, sourceLineage, sourceLineageKept,
                    automaticJobs, automaticWork, grantChanges, echoAmplification, unsupportedClosures,
                    List.of(), List.of(), false, null, null);
        }
    }
    public record Inquiry(String inquiryId, String expectedRespondent, String intendedAudience, String contract,
                          String schemaVersion, Map<String,Object> args, List<String> projection,
                          Map<String,Object> timeFrame, String policyVersion, String expiresAt,
                          int maxBytes, int maxPages, int maxHops, String requestDigest,
                          int rawDispatches, int mutations) {
        public Inquiry(String inquiryId, String expectedRespondent, String contract, String schemaVersion,
                       Map<String,Object> args, List<String> projection, String requestDigest,
                       Instant expiresAt, int maxBytes, int maxPages, int maxHops, String policyVersion,
                       int rawDispatches, int mutations) {
            this(inquiryId, expectedRespondent, expectedRespondent, contract, schemaVersion, args,
                    projection, Map.of(), policyVersion, formatInstant(expiresAt), maxBytes, maxPages,
                    maxHops, requestDigest, rawDispatches, mutations);
        }
        public Inquiry(String inquiryId, String expectedRespondent, String contract, String schemaVersion,
                       Map<String,Object> args, List<String> projection, String requestDigest,
                       int rawDispatches, int mutations) {
            this(inquiryId, expectedRespondent, expectedRespondent, contract, schemaVersion, args,
                    projection, Map.of(), "v1", null, 256 * 1024, 10, 2, requestDigest,
                    rawDispatches, mutations);
        }
    }
    private static String formatInstant(Instant instant) {
        return instant == null ? null : java.time.format.DateTimeFormatter
                .ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'")
                .withZone(java.time.ZoneOffset.UTC)
                .format(instant);
    }
    public record PublishedContractSummary(String contractName, String version, List<String> approvedFields,
                                           int maxPageSize, String verificationState) {}
    public record RoleOpportunitySummary(String opportunityId, String role, String scope, String channel,
                                         String requiredDoctrineDigest, int maxTtlSeconds, int maxBudgetUnits,
                                         String classification, String verificationState) {}
    public record PeerDiscoveryResponse(String peerInstanceId, String audience, String policyVersion,
                                        String negotiatedRevision, List<PublishedContractSummary> contracts,
                                        List<RoleOpportunitySummary> opportunities, boolean claimsAutoTrusted,
                                        boolean directDotsAdvertised, boolean ambientAccessGranted) {}
    public record VisitingAdmissionRequest(String originInstanceId, String homeLeaseRef, String role,
                                           String requestedScope, String channel, int ttlSeconds,
                                           int budgetUnits, String presentedDoctrineDigest) {}
    public record VisitingAdmissionVerdict(String verdict, String reason, boolean ambientAccessGranted,
                                           int automaticWorkCommissioned, String opportunityId) {}
}
