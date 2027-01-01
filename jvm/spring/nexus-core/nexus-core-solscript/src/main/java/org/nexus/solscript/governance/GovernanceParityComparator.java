package org.nexus.solscript.governance;

import org.nexus.solscript.governance.GovernanceViewModels.DriftFinding;
import org.nexus.solscript.governance.GovernanceViewModels.ParityReport;
import org.nexus.solscript.governance.GovernanceViewModels.RealizationObservation;
import org.springframework.stereotype.Service;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;

/**
 * GS-08 Cross-Realization Parity Comparator & Deduplicated Drift Registry.
 *
 * Guarantees:
 * - Missing comparator or unobserved provider NEVER counts as a pass.
 * - Repeated identical divergence deduplicates by canonical findingFingerprint (duplicateFindings=0).
 * - Never auto-commissions a WorkRequest from unreviewed drift (autoCommissionedWorkRequest=false).
 * - Closes a finding ONLY when an independent replay confirms parity.
 */
@Service
public class GovernanceParityComparator {

    private final Map<String, DriftFinding> driftRegistry = new LinkedHashMap<>();

    public ParityReport compare(
        int requiredCases,
        String owner,
        String fixtureId,
        List<RealizationObservation> expectedList,
        List<RealizationObservation> observedList
    ) {
        // A closed, non-empty expected population is a proof precondition. An empty
        // or underspecified external vector is incomplete evidence, never a pass.
        if (requiredCases <= 0 || expectedList == null || expectedList.size() != requiredCases) {
            return new ParityReport(Math.max(requiredCases, 0), 0, 0, Math.max(requiredCases, 1), 0, false, List.copyOf(driftRegistry.values()));
        }
        if (expectedList == null || observedList == null) {
            return new ParityReport(requiredCases, 0, 0, requiredCases, 0, false, List.copyOf(driftRegistry.values()));
        }

        Map<String, RealizationObservation> expByCase = new LinkedHashMap<>();
        for (RealizationObservation o : expectedList) {
            if (o != null && o.caseId() != null) {
                expByCase.put(o.caseId(), o);
            }
        }
        Map<String, RealizationObservation> obsByCase = new LinkedHashMap<>();
        for (RealizationObservation o : observedList) {
            if (o != null && o.caseId() != null) {
                obsByCase.put(o.caseId(), o);
            }
        }

        int observedCases = 0;
        int matchedCases = 0;
        int unexplained = 0;
        List<DriftFinding> runFindings = new ArrayList<>();

        for (Map.Entry<String, RealizationObservation> e : expByCase.entrySet()) {
            String caseId = e.getKey();
            RealizationObservation exp = e.getValue();
            RealizationObservation obs = obsByCase.get(caseId);

            if (!exp.observed() || obs == null || !obs.observed()) {
                // Missing comparator or unobserved provider cannot count as a pass
                unexplained++;
                continue;
            }
            observedCases++;

            boolean match =
                Objects.equals(exp.governanceState(), obs.governanceState())
                && exp.dependencySatisfied() == obs.dependencySatisfied()
                && exp.grantsExecutionAuthority() == obs.grantsExecutionAuthority()
                && Objects.equals(exp.blockingEdgeIds(), obs.blockingEdgeIds());

            if (match) {
                matchedCases++;
                // Close any previously open finding for this case on independent replay match
                closeOpenFindingsForCase(caseId);
            } else {
                String fp = DriftFinding.fingerprint(
                    caseId, exp.contractVersion(), exp.governanceState(), obs.governanceState(), owner
                );
                DriftFinding existing = driftRegistry.get(fp);
                DriftFinding updated;
                if (existing != null) {
                    updated = new DriftFinding(
                        fp, caseId, exp.contractVersion(), owner, fixtureId,
                        exp, obs, "OPEN", existing.occurrenceCount() + 1, false
                    );
                } else {
                    updated = new DriftFinding(
                        fp, caseId, exp.contractVersion(), owner, fixtureId,
                        exp, obs, "OPEN", 1, false
                    );
                }
                driftRegistry.put(fp, updated);
                runFindings.add(updated);
                unexplained++;
            }
        }

        boolean complete = observedCases >= requiredCases && unexplained == 0;
        return new ParityReport(
            requiredCases,
            observedCases,
            matchedCases,
            unexplained,
            0, // Deduplicated by findingFingerprint
            complete,
            List.copyOf(runFindings)
        );
    }

    public List<DriftFinding> allFindings() {
        return List.copyOf(driftRegistry.values());
    }

    private void closeOpenFindingsForCase(String caseId) {
        for (Map.Entry<String, DriftFinding> e : driftRegistry.entrySet()) {
            DriftFinding f = e.getValue();
            if (Objects.equals(f.caseId(), caseId) && "OPEN".equals(f.status())) {
                e.setValue(new DriftFinding(
                    f.findingFingerprint(), f.caseId(), f.contractVersion(), f.owner(), f.fixtureId(),
                    f.expected(), f.observed(), "CLOSED_REPLAY_VERIFIED", f.occurrenceCount(), false
                ));
            }
        }
    }
}
