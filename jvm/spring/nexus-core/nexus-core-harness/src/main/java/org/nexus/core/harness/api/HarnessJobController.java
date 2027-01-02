package org.nexus.core.harness.api;

import org.nexus.core.harness.admission.AdmissionOutcome;
import org.nexus.core.harness.admission.HarnessAdmissionService;
import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.HarnessStreamEvent;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.List;
import java.util.Objects;
import java.util.Optional;

/**
 * Portable JVM Execution Harness REST surface (JH-01..JH-03).
 * Mounted under {@code /api/harness} with zero route collisions against existing nexus-core controllers.
 */
@RestController
@RequestMapping("/api/harness")
public class HarnessJobController {

    private final HarnessAdmissionService admissionService;

    public HarnessJobController(HarnessAdmissionService admissionService) {
        this.admissionService = Objects.requireNonNull(admissionService, "admissionService is required");
    }

    @PostMapping("/jobs")
    public ResponseEntity<Object> submitJob(@RequestBody HarnessJobRequest request) {
        AdmissionOutcome outcome = admissionService.submit(request);
        if (outcome.isAdmittedOrReconciled()) {
            return ResponseEntity.status(outcome.httpStatus()).body(outcome.envelope());
        }
        ErrorBody errorBody = new ErrorBody(outcome.reasonCode(), outcome.message(), outcome.receipt());
        return ResponseEntity.status(outcome.httpStatus()).body(errorBody);
    }

    @GetMapping("/jobs")
    public ResponseEntity<JobListBody> listJobs() {
        List<HarnessJobEnvelope> jobs = admissionService.listJobs();
        return ResponseEntity.ok(new JobListBody(ContractVersion.CURRENT, jobs, jobs.size()));
    }

    @GetMapping("/jobs/{jobId}")
    public ResponseEntity<Object> getJob(@PathVariable("jobId") String jobId) {
        Optional<HarnessJobEnvelope> job = admissionService.getJob(jobId);
        return job.<ResponseEntity<Object>>map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND)
                        .body(new ErrorBody("JOB_NOT_FOUND", "Job not found: " + jobId, null)));
    }

    @GetMapping("/jobs/{jobId}/events")
    public ResponseEntity<Object> getJobEvents(
            @PathVariable("jobId") String jobId,
            @RequestParam(name = "afterSequence", defaultValue = "0") long afterSequence
    ) {
        if (admissionService.getJob(jobId).isEmpty()) {
            return ResponseEntity.status(HttpStatus.NOT_FOUND)
                    .body(new ErrorBody("JOB_NOT_FOUND", "Job not found: " + jobId, null));
        }
        List<HarnessStreamEvent> events = admissionService.getEvents(jobId, afterSequence);
        long lastSeq = events.isEmpty() ? afterSequence : events.get(events.size() - 1).sequence();
        return ResponseEntity.ok(new JobEventsBody(ContractVersion.CURRENT, jobId, events, lastSeq));
    }

    @GetMapping("/jobs/{jobId}/receipts")
    public ResponseEntity<Object> getJobReceipts(@PathVariable("jobId") String jobId) {
        List<HarnessEvidenceReceipt> receipts = admissionService.getReceipts(jobId);
        if (receipts.isEmpty() && admissionService.getJob(jobId).isEmpty()) {
            return ResponseEntity.status(HttpStatus.NOT_FOUND)
                    .body(new ErrorBody("JOB_NOT_FOUND", "Job not found: " + jobId, null));
        }
        return ResponseEntity.ok(new JobReceiptsBody(ContractVersion.CURRENT, jobId, receipts, receipts.size()));
    }

    @PostMapping("/jobs/{jobId}/interrupt")
    public ResponseEntity<Object> interruptJob(
            @PathVariable("jobId") String jobId,
            @RequestBody(required = false) InterruptRequest body
    ) {
        String reason = body != null ? body.reason() : null;
        Optional<HarnessJobEnvelope> updated = admissionService.interrupt(jobId, reason);
        return updated.<ResponseEntity<Object>>map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND)
                        .body(new ErrorBody("JOB_NOT_FOUND", "Job not found: " + jobId, null)));
    }

    public record InterruptRequest(String reason) {
    }

    public record JobListBody(String contractVersion, List<HarnessJobEnvelope> jobs, int count) {
    }

    public record JobEventsBody(
            String contractVersion,
            String jobId,
            List<HarnessStreamEvent> events,
            long lastSequence
    ) {
    }

    public record JobReceiptsBody(
            String contractVersion,
            String jobId,
            List<HarnessEvidenceReceipt> receipts,
            int count
    ) {
    }

    public record ErrorBody(String code, String error, HarnessEvidenceReceipt receipt) {
    }
}
