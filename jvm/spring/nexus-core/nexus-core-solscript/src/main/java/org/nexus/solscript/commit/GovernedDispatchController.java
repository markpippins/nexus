package org.nexus.solscript.commit;

import org.nexus.solscript.commit.GovernedDispatchModels.AuthorityGrant;
import org.nexus.solscript.commit.GovernedDispatchModels.DispatchPolicyConfig;
import org.nexus.solscript.commit.GovernedDispatchModels.GovernedDispatchReceipt;
import org.nexus.solscript.commit.GovernedDispatchModels.GovernedDispatchRequest;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

import java.time.Instant;
import java.util.Map;

/**
 * GS-07 REST endpoints for governed offline JVM dispatch commit, receipt recovery,
 * and runtime policy metadata updates without rebuilding.
 */
@RestController
@RequestMapping("/api/solscript")
public class GovernedDispatchController {

    private final GovernedDispatchCommitter committer;
    private final GovernedDispatchPolicyStore policyStore;

    public GovernedDispatchController(
        GovernedDispatchCommitter committer,
        GovernedDispatchPolicyStore policyStore
    ) {
        this.committer = committer;
        this.policyStore = policyStore;
    }

    @PostMapping("/dispatch-commit")
    public ResponseEntity<GovernedDispatchReceipt> commit(@RequestBody Map<String, Object> body) {
        String idempotencyKey = str(body.get("idempotencyKey"));
        String workRequestId = str(body.get("workRequestId"));
        String expectedRevision = str(body.get("expectedRevision"));
        Instant validAt = parseInstant(body.get("validAt"), Instant.now());
        Instant cutoff = parseInstant(body.get("recordedCutoff"), validAt);

        @SuppressWarnings("unchecked")
        Map<String, Object> authMap = (Map<String, Object>) body.get("authority");
        AuthorityGrant grant = null;
        if (authMap != null) {
            grant = new AuthorityGrant(
                str(authMap.get("grantId")),
                str(authMap.get("role")),
                str(authMap.get("scope")),
                parseInstant(authMap.get("issuedAt"), validAt),
                parseInstant(authMap.get("expiresAt"), null),
                Boolean.TRUE.equals(authMap.get("revoked"))
            );
        }

        GovernedDispatchReceipt receipt = committer.commit(new GovernedDispatchRequest(
            idempotencyKey, workRequestId, expectedRevision, grant, validAt, cutoff
        ));
        return ResponseEntity.status(receipt.httpStatus()).body(receipt);
    }

    @GetMapping("/dispatch-receipt/{idempotencyKey}")
    public GovernedDispatchReceipt getReceipt(@PathVariable("idempotencyKey") String idempotencyKey) {
        GovernedDispatchReceipt receipt = committer.getReceiptByIdempotencyKey(idempotencyKey);
        if (receipt == null) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Receipt not found for key: " + idempotencyKey);
        }
        return receipt;
    }

    @GetMapping("/dispatch-policy")
    public Map<String, Object> getPolicy() {
        DispatchPolicyConfig p = policyStore.current();
        return Map.of(
            "policyVersion", p.policyVersion(),
            "requireApprovedStatus", p.requireApprovedStatus(),
            "requireNonEmptyIntent", p.requireNonEmptyIntent(),
            "allowOrdinaryCancelledClear", p.allowOrdinaryCancelledClear(),
            "policyDigest", p.policyDigest()
        );
    }

    @PostMapping("/dispatch-policy")
    public Map<String, Object> updatePolicy(@RequestBody DispatchPolicyConfig next) {
        DispatchPolicyConfig updated = policyStore.update(next);
        return Map.of(
            "updated", true,
            "policyVersion", updated.policyVersion(),
            "requireApprovedStatus", updated.requireApprovedStatus(),
            "requireNonEmptyIntent", updated.requireNonEmptyIntent(),
            "allowOrdinaryCancelledClear", updated.allowOrdinaryCancelledClear(),
            "policyDigest", updated.policyDigest()
        );
    }

    private static String str(Object o) {
        return o == null ? null : String.valueOf(o).trim();
    }

    private static Instant parseInstant(Object o, Instant fallback) {
        if (o == null || String.valueOf(o).isBlank()) {
            return fallback;
        }
        return Instant.parse(String.valueOf(o).trim());
    }
}
