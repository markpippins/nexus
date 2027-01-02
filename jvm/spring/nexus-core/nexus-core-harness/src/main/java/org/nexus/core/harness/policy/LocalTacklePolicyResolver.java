package org.nexus.core.harness.policy;

import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.ProviderClass;
import org.springframework.stereotype.Service;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.Set;

/**
 * Resolves a verified (role, scope, issuer) model binding under installation-local Tackle policy (JH-02).
 *
 * <p>Pure/dry-run safe: performs zero inference calls and consumes zero lease/budget units.
 * Rejects wrong issuers ({@code ISSUER_MISMATCH}), forbidden caller-supplied endpoint/credential
 * overrides (preserving PR #388 dormancy and SSRF prevention), deprecated/inactive/unverified
 * candidates, mode mismatches, and ambiguous priority ties with no unauthorized fallback.
 */
@Service
public class LocalTacklePolicyResolver {

    public static final String CODE_UNSUPPORTED_VERSION = "UNSUPPORTED_CONTRACT_VERSION";
    public static final String CODE_ISSUER_MISMATCH = "ISSUER_MISMATCH";
    public static final String CODE_FORBIDDEN_OVERRIDE = "FORBIDDEN_OVERRIDE";
    public static final String CODE_ROLE_NOT_FOUND = "ROLE_NOT_FOUND";
    public static final String CODE_MODEL_DEPRECATED = "MODEL_DEPRECATED";
    public static final String CODE_MODE_UNSUPPORTED = "MODE_UNSUPPORTED";
    public static final String CODE_NO_VERIFIED_BINDING = "NO_VERIFIED_BINDING";
    public static final String CODE_AMBIGUOUS_TIE = "AMBIGUOUS_TIE";

    private static final Set<String> FORBIDDEN_OVERRIDE_KEYS = Set.of(
            "endpoint_url",
            "endpoint",
            "base_url",
            "baseurl",
            "provider_url",
            "proxy_url",
            "url",
            "api_key",
            "apikey",
            "authorization",
            "auth_header",
            "credential",
            "credentials",
            "bearer"
    );

    private static final List<String> FORBIDDEN_KEY_SUBSTRINGS = List.of(
            "endpoint",
            "api_key",
            "apikey",
            "auth",
            "cred",
            "url"
    );

    private final TacklePolicyPort policyPort;

    public LocalTacklePolicyResolver(TacklePolicyPort policyPort) {
        this.policyPort = Objects.requireNonNull(policyPort, "policyPort is required");
    }

    /**
     * Resolves a verified model binding for {@code request} without executing any model call
     * or consuming any budget.
     */
    public PolicyDecision resolve(HarnessJobRequest request) {
        Objects.requireNonNull(request, "request is required");
        String revision = policyPort.currentPolicyRevision();

        if (!ContractVersion.isSupported(request.contractVersion())) {
            return PolicyDecision.deny(
                    CODE_UNSUPPORTED_VERSION,
                    "Unsupported contract version: " + request.contractVersion(),
                    List.of(),
                    revision
            );
        }

        if (!policyPort.localInstanceId().equals(request.issuer())) {
            return PolicyDecision.deny(
                    CODE_ISSUER_MISMATCH,
                    "Issuer '" + request.issuer() + "' does not match local instance '"
                            + policyPort.localInstanceId() + "'",
                    List.of(),
                    revision
            );
        }

        String forbiddenOverrideKey = findForbiddenOverrideKey(request.overrides());
        if (forbiddenOverrideKey != null) {
            return PolicyDecision.deny(
                    CODE_FORBIDDEN_OVERRIDE,
                    "Caller-supplied override key '" + forbiddenOverrideKey
                            + "' is forbidden by local Tackle policy",
                    List.of(),
                    revision
            );
        }

        List<TackleModelBinding> candidates = policyPort.findBindings(request.role(), request.scope());
        if (candidates.isEmpty()) {
            return PolicyDecision.deny(
                    CODE_ROLE_NOT_FOUND,
                    "No Tackle binding registered for role '" + request.role()
                            + "' in scope '" + request.scope() + "'",
                    List.of(),
                    revision
            );
        }

        List<TackleModelBinding> eligible = new ArrayList<>();
        List<String> excludedReasons = new ArrayList<>();
        boolean sawDeprecated = false;
        boolean sawModeMismatch = false;

        for (TackleModelBinding candidate : candidates) {
            String exclusion = evaluateExclusion(candidate, request);
            if (exclusion != null) {
                excludedReasons.add(candidate.bindingId() + ":" + exclusion);
                if ("DEPRECATED".equals(exclusion)) {
                    sawDeprecated = true;
                } else if ("MODE_MISMATCH".equals(exclusion)) {
                    sawModeMismatch = true;
                }
            } else {
                eligible.add(candidate);
            }
        }

        if (eligible.isEmpty()) {
            String code = resolveDenialCode(sawDeprecated, sawModeMismatch);
            return PolicyDecision.deny(
                    code,
                    "No eligible verified binding for role '" + request.role()
                            + "' in scope '" + request.scope() + "' and mode " + request.mode(),
                    excludedReasons,
                    revision
            );
        }

        eligible.sort(Comparator.comparingInt(TackleModelBinding::priority));
        if (eligible.size() > 1 && eligible.get(0).priority() == eligible.get(1).priority()) {
            return PolicyDecision.deny(
                    CODE_AMBIGUOUS_TIE,
                    "Ambiguous priority tie at priority " + eligible.get(0).priority()
                            + " for role '" + request.role() + "'",
                    excludedReasons,
                    revision
            );
        }

        return PolicyDecision.allow(eligible.get(0), excludedReasons, revision);
    }

    private String evaluateExclusion(TackleModelBinding candidate, HarnessJobRequest request) {
        if (!candidate.active()) {
            return "INACTIVE";
        }
        if (candidate.deprecated()) {
            return "DEPRECATED";
        }
        if (!candidate.verified()) {
            return "UNVERIFIED";
        }
        if (candidate.supportedMode() != request.mode()) {
            return "MODE_MISMATCH";
        }
        if (candidate.providerClass() == ProviderClass.SYNTHETIC_STUB
                && !policyPort.isSyntheticAllowedForScope(request.scope())) {
            return "SYNTHETIC_NOT_ALLOWED";
        }
        if (candidate.costCeilingMicros() > request.budget().maxCostMicros()) {
            return "COST_CEILING_EXCEEDED";
        }
        return null;
    }

    private static String resolveDenialCode(boolean sawDeprecated, boolean sawModeMismatch) {
        if (sawDeprecated) {
            return CODE_MODEL_DEPRECATED;
        }
        if (sawModeMismatch) {
            return CODE_MODE_UNSUPPORTED;
        }
        return CODE_NO_VERIFIED_BINDING;
    }

    private static String findForbiddenOverrideKey(Map<String, String> overrides) {
        if (overrides == null || overrides.isEmpty()) {
            return null;
        }
        for (Map.Entry<String, String> entry : overrides.entrySet()) {
            String rawKey = entry.getKey();
            String key = rawKey == null ? "" : rawKey.trim().toLowerCase(Locale.ROOT);
            if (FORBIDDEN_OVERRIDE_KEYS.contains(key)) {
                return rawKey;
            }
            for (String sub : FORBIDDEN_KEY_SUBSTRINGS) {
                if (key.contains(sub)) {
                    return rawKey;
                }
            }
            String val = entry.getValue();
            if (val != null) {
                String lowerVal = val.trim().toLowerCase(Locale.ROOT);
                if (lowerVal.startsWith("http://")
                        || lowerVal.startsWith("https://")
                        || lowerVal.startsWith("file://")) {
                    return rawKey;
                }
            }
        }
        return null;
    }
}
