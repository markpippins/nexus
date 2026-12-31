package org.nexus.solscript.dispatch;

import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

import java.time.Instant;
import java.util.List;
import java.util.Map;

/**
 * Read-only GS-05 endpoint explaining WorkRequest APPROVED -> DISPATCHED
 * dependency eligibility from a single REPEATABLE READ snapshot.
 */
@RestController
@RequestMapping("/api/solscript")
public class DispatchEligibilityController {

    private final ObjectProvider<PgDispatchEligibilityRepository> repositoryProvider;
    private final DispatchEligibilityEvaluator evaluator = new DispatchEligibilityEvaluator();

    public DispatchEligibilityController(ObjectProvider<PgDispatchEligibilityRepository> repositoryProvider) {
        this.repositoryProvider = repositoryProvider;
    }

    @PostMapping("/explain-dispatch-eligibility")
    public DispatchEligibilityExplanation explain(@RequestBody Map<String, Object> body) {
        Object idObj = body.get("workRequestId");
        if (idObj == null || String.valueOf(idObj).isBlank()) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "workRequestId is required");
        }
        String workRequestId = String.valueOf(idObj).trim();
        Instant validAt = parseInstant(body.get("validAt"), Instant.now());
        Instant recordedCutoff = parseInstant(body.get("recordedCutoff"), Instant.now());

        PgDispatchEligibilityRepository repo = repositoryProvider.getIfAvailable();
        if (repo == null) {
            SnapshotFrame missingBinding = new SnapshotFrame(
                workRequestId, null, validAt, recordedCutoff,
                null, "NONE", false, -1, List.of(), "DATASOURCE_UNAVAILABLE"
            );
            return evaluator.evaluate(missingBinding);
        }

        SnapshotFrame frame = repo.readSnapshot(workRequestId, validAt, recordedCutoff);
        return evaluator.evaluate(frame);
    }

    private static Instant parseInstant(Object raw, Instant defaultVal) {
        if (raw == null || String.valueOf(raw).isBlank()) {
            return defaultVal;
        }
        try {
            return Instant.parse(String.valueOf(raw).trim());
        } catch (Exception e) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid ISO-8601 instant: " + raw);
        }
    }
}
