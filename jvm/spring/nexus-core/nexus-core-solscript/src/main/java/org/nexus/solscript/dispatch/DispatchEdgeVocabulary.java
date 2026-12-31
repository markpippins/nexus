package org.nexus.solscript.dispatch;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.Set;

/**
 * Closed V237 edge vocabulary and versioned policy metadata for GS-05
 * (Architect binding ruling 62478d1e-2d49-4a70-98d1-88409d477216).
 */
public final class DispatchEdgeVocabulary {

    public static final String RULE_ID = "126a6421-8fc8-4154-a38b-beff552b33b4";
    public static final String RULE_NAME = "work_request_dependencies_satisfied";
    public static final String RULE_VERSION = "2.0.0-gs05-62478d1e";
    public static final String POLICY_VERSION = "v237-directed-blocked-by-v1";
    public static final String RULING_REF = "62478d1e-2d49-4a70-98d1-88409d477216";

    public static final String BLOCKED_BY = "blocked_by";
    public static final String CAUSED_FOLLOWUP = "caused_followup";
    public static final String REFINES = "refines";
    public static final String VERIFIES = "verifies";
    public static final String SUPERSEDES = "supersedes";

    /** Exactly the five edge types admitted by V237 trg_work_request_edge_vocabulary. */
    public static final Set<String> KNOWN_EDGE_TYPES = Set.of(
        BLOCKED_BY,
        CAUSED_FOLLOWUP,
        REFINES,
        VERIFIES,
        SUPERSEDES
    );

    /** Non-veto lineage/provenance edge types (never impose APPROVED -> DISPATCHED dependency veto). */
    public static final Set<String> NON_VETO_EDGE_TYPES = Set.of(
        CAUSED_FOLLOWUP,
        REFINES,
        VERIFIES,
        SUPERSEDES
    );

    public static final String POLICY_CANONICAL =
        "policy=" + POLICY_VERSION
        + ";ruling=" + RULING_REF
        + ";veto=outgoing:blocked_by(parent=dependent,child=prerequisite)"
        + ";non_veto=caused_followup,refines,verifies,supersedes"
        + ";ordinary_clear=COMPLETED,CANCELLED"
        + ";v243_assistance_clear=COMPLETED+(reviewer:disposition=resolved|architect:decision=approved+authorized_receipt+matching_refinement)"
        + ";interval=valid_from<=valid_at<valid_until&recorded_on_dt<=recorded_cutoff"
        + ";unknown=NON_PROOF";

    public static final String RULE_DIGEST = sha256Hex(RULE_ID + ":" + RULE_NAME + ":" + RULE_VERSION);
    public static final String POLICY_DIGEST = sha256Hex(POLICY_CANONICAL);

    private DispatchEdgeVocabulary() {}

    public static String sha256Hex(String input) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] hash = md.digest(input.getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(hash);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
    }
}
