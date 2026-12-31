package org.nexus.solscript.composition;

import org.nexus.solscript.composition.CompositionModels.CompositionSpec;
import org.nexus.solscript.composition.CompositionModels.CompositionStep;
import org.nexus.solscript.composition.CompositionModels.CompositionTrace;
import org.nexus.solscript.composition.CompositionModels.RealizationBinding;
import org.nexus.solscript.composition.CompositionModels.RuntimeKind;
import org.nexus.solscript.composition.CompositionModels.ValidationResult;
import org.springframework.stereotype.Service;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Function;

/**
 * Direct Spring in-process composition executor (GS-06 baseline runtime).
 */
@Service
public class DirectSpringCompositionExecutor {

    private final TrustedPrimitiveRegistry registry;

    public DirectSpringCompositionExecutor(TrustedPrimitiveRegistry registry) {
        this.registry = registry;
    }

    public CompositionTrace execute(CompositionSpec spec, Map<String, Object> input) {
        ValidationResult validation = registry.validateOnly(spec);
        if (!validation.valid()) {
            throw new IllegalArgumentException("Invalid composition rejected before invocation: " + validation.errors());
        }

        long startNanos = System.nanoTime();
        Map<String, Object> state = new LinkedHashMap<>();
        if (input != null) {
            state.putAll(input);
        }
        Map<String, String> providerVersions = new LinkedHashMap<>();
        Set<String> reusedCapabilities = new LinkedHashSet<>();

        Map<String, CompositionStep> byId = new LinkedHashMap<>();
        for (CompositionStep s : spec.steps()) {
            byId.put(s.stepId(), s);
        }

        Object lastOutput = null;
        for (String stepId : validation.topologicalOrder()) {
            CompositionStep step = byId.get(stepId);
            RealizationBinding binding = registry.getBinding(step.providerId());
            providerVersions.put(step.providerId(), binding.version());

            if (step.forEachInputKey() != null && !step.forEachInputKey().isBlank()) {
                Object rawList = state.get(step.forEachInputKey());
                List<?> items = rawList instanceof List<?> l ? l : List.of();
                List<Object> results = new ArrayList<>();
                for (Object item : items) {
                    Map<String, Object> stepArgs = resolveBindings(step, state, item);
                    results.add(invokeStep(step, binding, stepArgs, providerVersions, reusedCapabilities));
                }
                lastOutput = results;
            } else {
                Map<String, Object> stepArgs = resolveBindings(step, state, null);
                lastOutput = invokeStep(step, binding, stepArgs, providerVersions, reusedCapabilities);
            }
            state.put(step.outputKey(), lastOutput);
        }

        long elapsedMicros = (System.nanoTime() - startNanos) / 1_000L;
        return new CompositionTrace(
            spec.compositionId(),
            spec.version(),
            spec.metadataDigest(),
            RuntimeKind.DIRECT_SPRING,
            providerVersions,
            List.copyOf(reusedCapabilities),
            validation.topologicalOrder().size(),
            elapsedMicros,
            lastOutput,
            registry.canonicalDigest(lastOutput)
        );
    }

    private Object invokeStep(
        CompositionStep step,
        RealizationBinding binding,
        Map<String, Object> args,
        Map<String, String> providerVersions,
        Set<String> reusedCapabilities
    ) {
        if (binding.compositionBacked()) {
            reusedCapabilities.add(binding.capabilityId() + "@" + binding.version());
            String ref = step.providerId().substring("composition:".length());
            String[] parts = ref.split("@", 2);
            CompositionSpec nested = registry.getComposition(parts[0], parts.length > 1 ? parts[1] : null);
            CompositionTrace sub = execute(nested, args);
            providerVersions.putAll(sub.providerVersions());
            reusedCapabilities.addAll(sub.reusedCapabilities());
            return sub.output();
        }
        Function<Map<String, Object>, Object> fn = registry.getImplementation(step.providerId());
        if (fn == null) {
            throw new IllegalStateException("Missing implementation for provider: " + step.providerId());
        }
        return fn.apply(args);
    }

    static Map<String, Object> resolveBindings(CompositionStep step, Map<String, Object> state, Object item) {
        Map<String, Object> args = new LinkedHashMap<>();
        if (step.inputBindings() != null) {
            for (Map.Entry<String, String> e : step.inputBindings().entrySet()) {
                String src = e.getValue();
                if ("$item".equals(src)) {
                    args.put(e.getKey(), item);
                } else if (state.containsKey(src)) {
                    args.put(e.getKey(), state.get(src));
                } else {
                    args.put(e.getKey(), src);
                }
            }
        }
        return args;
    }
}
