package org.nexus.correspondence.adapter;

import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.PeerSignatureVerifier;
import org.nexus.correspondence.core.SlashInquiryCompiler;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

import java.time.Instant;
import java.util.Map;
import java.util.Objects;

@RestController
@RequestMapping("/api/correspondence")
public class CorrespondenceController {
    private final CorrespondenceService service;
    private final CapabilityRegistry capabilities;
    private final PeerSignatureVerifier verifier;
    private final SlashInquiryCompiler compiler = new SlashInquiryCompiler();

    public CorrespondenceController(CorrespondenceService service) {
        this(service, new CapabilityRegistry(), new PeerSignatureVerifier());
    }

    public CorrespondenceController(CorrespondenceService service, CapabilityRegistry capabilities) {
        this(service, capabilities, new PeerSignatureVerifier());
    }

    @Autowired
    public CorrespondenceController(
            CorrespondenceService service,
            CapabilityRegistry capabilities,
            @Autowired(required = false) PeerSignatureVerifier verifier
    ) {
        this.service = service;
        this.capabilities = capabilities;
        this.verifier = verifier != null ? verifier : new PeerSignatureVerifier();
    }

    @PostMapping("/reports")
    public Receipt report(
            @RequestHeader("x-correspondence-origin") String origin,
            @RequestHeader(value = "x-correspondence-key-id", required = false) String keyId,
            @RequestHeader(value = "x-correspondence-timestamp", required = false) String timestamp,
            @RequestHeader(value = "x-correspondence-signature", required = false) String signature,
            @RequestBody Envelope e
    ) {
        verifier.verifyHttpRequest(origin, keyId, timestamp, signature, "POST", "/api/correspondence/reports", e, capabilities, Instant.now(), PeerSignatureVerifier.DEFAULT_HTTP_MAX_SKEW_MS);
        return service.intake(e, origin, "rest");
    }

    @GetMapping("/receipts/{id}")
    public Receipt receipt(
            @RequestHeader("x-correspondence-origin") String origin,
            @RequestHeader(value = "x-correspondence-key-id", required = false) String keyId,
            @RequestHeader(value = "x-correspondence-timestamp", required = false) String timestamp,
            @RequestHeader(value = "x-correspondence-signature", required = false) String signature,
            @PathVariable String id
    ) {
        verifier.verifyHttpRequest(origin, keyId, timestamp, signature, "GET", "/api/correspondence/receipts/" + id, null, capabilities, Instant.now(), PeerSignatureVerifier.DEFAULT_HTTP_MAX_SKEW_MS);
        return service.receipt(id, origin);
    }

    @PostMapping("/packages")
    public PackageReceipt pkg(
            @RequestHeader("x-correspondence-origin") String origin,
            @RequestHeader(value = "x-correspondence-key-id", required = false) String keyId,
            @RequestHeader(value = "x-correspondence-timestamp", required = false) String timestamp,
            @RequestHeader(value = "x-correspondence-signature", required = false) String signature,
            @RequestBody PackageRequest p
    ) {
        verifier.verifyHttpRequest(origin, keyId, timestamp, signature, "POST", "/api/correspondence/packages", p, capabilities, Instant.now(), PeerSignatureVerifier.DEFAULT_HTTP_MAX_SKEW_MS);
        return service.ingest(p, origin);
    }

    @PostMapping("/packages/{id}/adoption")
    public PackageReceipt adoption(
            @RequestHeader("x-correspondence-origin") String origin,
            @PathVariable String id,
            @RequestParam boolean accepted
    ) {
        return service.adopt(origin, id, accepted);
    }

    @PostMapping("/packages/{id}/supplements")
    public PackageReceipt supplement(
            @RequestHeader("x-correspondence-origin") String origin,
            @PathVariable String id,
            @RequestBody Map<String, Object> body
    ) {
        PackageRequest p = org.nexus.correspondence.core.CanonicalJson.MAPPER.convertValue(body, PackageRequest.class);
        return service.supplement(origin, id, p);
    }

    @PostMapping("/compatibility/assess")
    public CompatibilityResult compatibility(@RequestBody CompatibilityRequest q) {
        return service.compare(q);
    }

    @PostMapping("/referrals")
    public Finding referral(@RequestBody ReferralRequest r) {
        return service.refer(r);
    }

    @GetMapping("/discovery")
    public PeerDiscoveryResponse discovery(
            @RequestHeader("x-correspondence-origin") String origin,
            @RequestHeader(value = "x-correspondence-key-id", required = false) String keyId,
            @RequestHeader(value = "x-correspondence-timestamp", required = false) String timestamp,
            @RequestHeader(value = "x-correspondence-signature", required = false) String signature,
            @RequestParam String audience,
            @RequestParam(required = false) String revisions
    ) {
        verifier.verifyHttpRequest(origin, keyId, timestamp, signature, "GET", "/api/correspondence/discovery", null, capabilities, Instant.now(), PeerSignatureVerifier.DEFAULT_HTTP_MAX_SKEW_MS);
        return capabilities.discoverResponse(origin, audience, revisions == null ? "1.0" : revisions);
    }

    @PostMapping("/admissions/evaluate")
    public ResponseEntity<VisitingAdmissionVerdict> evaluateVisitingAdmission(
            @RequestHeader(value = "x-correspondence-origin", required = false) String origin,
            @RequestHeader(value = "x-correspondence-key-id", required = false) String keyId,
            @RequestHeader(value = "x-correspondence-timestamp", required = false) String timestamp,
            @RequestHeader(value = "x-correspondence-signature", required = false) String signature,
            @RequestBody VisitingAdmissionRequest request
    ) {
        verifier.verifyHttpRequest(origin, keyId, timestamp, signature, "POST", "/api/correspondence/admissions/evaluate", request, capabilities, Instant.now(), PeerSignatureVerifier.DEFAULT_HTTP_MAX_SKEW_MS);
        VisitingAdmissionVerdict verdict = capabilities.evaluateVisitingAdmission(origin, request);
        return "admitted".equals(verdict.verdict())
                ? ResponseEntity.ok(verdict)
                : ResponseEntity.status(HttpStatus.CONFLICT).body(verdict);
    }

    @PostMapping("/inquiries/compile")
    public Inquiry compile(@RequestBody Map<String, Object> body) {
        Map<String, Object> fields = body == null ? Map.of() : body;
        String input = Objects.toString(fields.get("input"), "");
        String audience = fields.get("audience") instanceof String s ? s : null;
        String policyVersion = fields.get("policyVersion") instanceof String s ? s : null;
        String nowIso = fields.get("nowIso") instanceof String s ? s : null;
        return compiler.compile(input, audience, policyVersion, nowIso);
    }

    @ExceptionHandler(CorrespondenceService.Rejected.class)
    public ResponseEntity<Map<String, String>> rejected(CorrespondenceService.Rejected ex) {
        String code = ex.getMessage();
        int status = switch (code) {
            case "INVALID_ORIGIN_OR_TARGET", "MALFORMED_ENVELOPE", "MALFORMED_BUNDLE", "UNSUPPORTED_BUNDLE_VERSION",
                 "INVALID_PACKAGE", "INVALID_EXPECTED_CASES", "UNDECLARED_OR_MUTATING_INQUIRY", "UNTYPED_INQUIRY",
                 "INVALID_TYPED_ARGUMENT", "INVALID_ADMISSION_REQUEST" -> 400;
            case "MUTATION_OR_EXEC_FORBIDDEN" -> 403;
            case "NOT_FOUND" -> 404;
            case "INVALID_ORIGIN", "SIGNATURE_REQUIRED" -> 401;
            case "DISCLOSURE_REFUSED", "FORBIDDEN_ROUTING_FIELD", "ADOPTION_NOT_PERMITTED",
                 "INVALID_SIGNATURE", "EXPORT_POLICY_DENIED", "UNTRUSTED_PROVENANCE" -> 403;
            case "COLLISION_QUARANTINED", "PACKAGE_CONFLICT_QUARANTINED", "INCOMPATIBLE_VERSION",
                 "BUNDLE_SHA256_MISMATCH" -> 409;
            case "PAYLOAD_TOO_LARGE" -> 413;
            case "CORRESPONDENCE_DURABILITY_FAILURE" -> 503;
            default -> 400;
        };
        return ResponseEntity.status(status).body(Map.of("error", "request rejected", "code", code));
    }
}
