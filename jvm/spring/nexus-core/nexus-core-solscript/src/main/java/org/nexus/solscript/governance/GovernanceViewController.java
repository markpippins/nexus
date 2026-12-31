package org.nexus.solscript.governance;

import org.nexus.solscript.governance.GovernanceViewModels.GovernanceView;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.time.Instant;

/**
 * GS-08 single-origin governance API & standalone loopback browser view
 * (zero external CDN, zero fleet calls, zero engineering helpers).
 */
@RestController
public class GovernanceViewController {

    private final GovernanceViewService viewService;

    public GovernanceViewController(GovernanceViewService viewService) {
        this.viewService = viewService;
    }

    @GetMapping("/api/solscript/governance-view/{workRequestId}")
    public GovernanceView getGovernanceView(
        @PathVariable("workRequestId") String workRequestId,
        @RequestParam(name = "validAt", required = false) String validAt,
        @RequestParam(name = "recordedCutoff", required = false) String recordedCutoff
    ) {
        Instant at = (validAt != null && !validAt.isBlank()) ? Instant.parse(validAt) : Instant.now();
        Instant cutoff = (recordedCutoff != null && !recordedCutoff.isBlank()) ? Instant.parse(recordedCutoff) : at;
        return viewService.buildView(workRequestId, at, cutoff);
    }

    @GetMapping(value = "/governance/{workRequestId}", produces = MediaType.TEXT_HTML_VALUE)
    public String renderGovernanceHtml(@PathVariable("workRequestId") String workRequestId) {
        GovernanceView v = viewService.buildView(workRequestId, Instant.now(), Instant.now());
        String receiptHtml = v.latestReceipt() != null
            ? escape(v.latestReceipt().receiptId()) + " (key=" + escape(v.latestReceipt().idempotencyKey()) + ")"
            : "none";
        return """
            <!doctype html>
            <html lang="en">
            <head><meta charset="utf-8"><title>Nexus Gestalt Governance View</title></head>
            <body data-governance-state="%s" data-work-request-id="%s">
              <h1>WorkRequest Governance View</h1>
              <dl>
                <dt>WorkRequest</dt><dd>%s (%s)</dd>
                <dt>Business Status</dt><dd>%s</dd>
                <dt>Governance State</dt><dd>%s</dd>
                <dt>Originating Plan</dt><dd>%s</dd>
                <dt>Authorized Next Actions</dt><dd>%s</dd>
                <dt>Blocking Edges</dt><dd>%s</dd>
                <dt>Non-Proof Reasons</dt><dd>%s</dd>
                <dt>Latest Receipt</dt><dd>%s</dd>
                <dt>Explanation Digest</dt><dd>%s</dd>
              </dl>
            </body>
            </html>
            """.formatted(
            escape(v.governanceState().name()),
            escape(v.workRequestId()),
            escape(v.workRequestId()),
            escape(v.title() != null ? v.title() : ""),
            escape(v.businessStatus() != null ? v.businessStatus() : "UNKNOWN"),
            escape(v.governanceState().name()),
            escape(v.plan().disclosureNote()),
            escape(String.join(", ", v.authorizedNextActions())),
            escape(String.join(", ", v.blockingEdgeIds())),
            escape(String.join(", ", v.nonProofReasons())),
            receiptHtml,
            escape(v.explanationDigest())
        );
    }

    private static String escape(String s) {
        if (s == null) return "";
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\"", "&quot;");
    }
}
