package org.nexus.solscript.composition;

import org.nexus.solscript.dispatch.DispatchEdgeVocabulary;

import java.util.List;
import java.util.Map;
import java.util.stream.Collectors;

/**
 * Typed metadata models for GS-06 capability composition and realization bake-off
 * (Direct Spring vs Apache Camel 4.19+ direct: routes).
 */
public final class CompositionModels {

    private CompositionModels() {}

    public enum EffectClass {
        READ_ONLY(0),
        PROJECT_VIEW(1),
        MUTATE_STATE(2);

        private final int rank;

        EffectClass(int rank) {
            this.rank = rank;
        }

        public boolean exceeds(EffectClass limit) {
            return this.rank > limit.rank;
        }
    }

    public enum RuntimeKind {
        DIRECT_SPRING,
        CAMEL_DIRECT
    }

    public record CapabilityContract(
        String capabilityId,
        String version,
        String inputType,
        String outputType,
        EffectClass maxEffectClass,
        String policyRef
    ) {}

    public record RealizationBinding(
        String providerId,
        String capabilityId,
        String version,
        String inputType,
        String outputType,
        EffectClass effectClass,
        boolean compositionBacked
    ) {}

    /**
     * One typed step in a composition DAG. Never carries raw Camel DSL, URIs,
     * scripts, credentials, or Java class names.
     */
    public record CompositionStep(
        String stepId,
        String capabilityId,
        String providerId,
        String inputType,
        String outputType,
        Map<String, String> inputBindings,
        String outputKey,
        List<String> dependsOnSteps,
        String forEachInputKey
    ) {}

    public record CompositionSpec(
        String compositionId,
        String version,
        String capabilityId,
        String inputType,
        String outputType,
        EffectClass allowedEffectClass,
        String policyRef,
        List<CompositionStep> steps
    ) {
        public String metadataDigest() {
            String canonical = compositionId + "|" + version + "|" + capabilityId + "|"
                + inputType + "|" + outputType + "|" + allowedEffectClass + "|" + policyRef + "|"
                + (steps == null ? "" : steps.stream()
                    .map(s -> s.stepId() + ":" + s.capabilityId() + ":" + s.providerId()
                        + ":" + s.inputType() + "->" + s.outputType()
                        + ":" + (s.dependsOnSteps() == null ? "" : String.join(",", s.dependsOnSteps()))
                        + ":" + (s.forEachInputKey() == null ? "" : s.forEachInputKey()))
                    .collect(Collectors.joining(";")));
            return DispatchEdgeVocabulary.sha256Hex(canonical);
        }
    }

    public record ValidationResult(
        boolean valid,
        List<String> errors,
        List<String> topologicalOrder
    ) {}

    public record CompositionTrace(
        String compositionId,
        String compositionVersion,
        String compositionDigest,
        RuntimeKind runtimeKind,
        Map<String, String> providerVersions,
        List<String> reusedCapabilities,
        int stepCount,
        long latencyMicros,
        Object output,
        String canonicalOutputDigest
    ) {}

    public record RuntimeComparison(
        String compositionId,
        String compositionVersion,
        String compositionDigest,
        boolean outputsIdentical,
        CompositionTrace directSpring,
        CompositionTrace camelDirect
    ) {}
}
