package org.nexus.solscript.composition;

import org.apache.camel.CamelContext;
import org.apache.camel.ProducerTemplate;
import org.apache.camel.builder.RouteBuilder;
import org.apache.camel.impl.DefaultCamelContext;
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
 * Apache Camel 4.19+ realization boundary prototype for GS-06 bake-off.
 *
 * Security boundary: metadata NEVER supplies raw Camel DSL, URIs, or class names.
 * Only this trusted projector emits bounded in-process `direct:` routes invoking
 * pre-validated providers from TrustedPrimitiveRegistry.
 */
@Service
public class CamelCompositionExecutor {

    private final TrustedPrimitiveRegistry registry;

    public CamelCompositionExecutor(TrustedPrimitiveRegistry registry) {
        this.registry = registry;
    }

    public CompositionTrace execute(CompositionSpec spec, Map<String, Object> input) {
        ValidationResult validation = registry.validateOnly(spec);
        if (!validation.valid()) {
            throw new IllegalArgumentException("Invalid composition rejected before invocation: " + validation.errors());
        }

        long startNanos = System.nanoTime();
        Map<String, String> providerVersions = new LinkedHashMap<>();
        Set<String> reusedCapabilities = new LinkedHashSet<>();

        try (CamelContext camel = new DefaultCamelContext()) {
            Map<String, CompositionStep> byId = new LinkedHashMap<>();
            for (CompositionStep s : spec.steps()) {
                byId.put(s.stepId(), s);
            }

            // Trusted projector emits one bounded direct: route per validated step
            camel.addRoutes(new RouteBuilder() {
                @Override
                public void configure() {
                    for (String stepId : validation.topologicalOrder()) {
                        CompositionStep step = byId.get(stepId);
                        RealizationBinding binding = registry.getBinding(step.providerId());
                        from("direct:step-" + stepId)
                            .routeId("gestalt-step-" + stepId)
                            .process(exchange -> {
                                @SuppressWarnings("unchecked")
                                Map<String, Object> state = exchange.getMessage().getBody(Map.class);
                                providerVersions.put(step.providerId(), binding.version());
                                Object result;
                                if (step.forEachInputKey() != null && !step.forEachInputKey().isBlank()) {
                                    Object rawList = state.get(step.forEachInputKey());
                                    List<?> items = rawList instanceof List<?> l ? l : List.of();
                                    List<Object> results = new ArrayList<>();
                                    for (Object item : items) {
                                        Map<String, Object> args = DirectSpringCompositionExecutor.resolveBindings(step, state, item);
                                        results.add(invokeStep(step, binding, args, providerVersions, reusedCapabilities));
                                    }
                                    result = results;
                                } else {
                                    Map<String, Object> args = DirectSpringCompositionExecutor.resolveBindings(step, state, null);
                                    result = invokeStep(step, binding, args, providerVersions, reusedCapabilities);
                                }
                                state.put(step.outputKey(), result);
                                exchange.getMessage().setHeader("gestalt.lastOutput", result);
                                exchange.getMessage().setBody(state);
                            });
                    }

                    // Orchestrating entry route chaining direct:step-* in topological order
                    var entry = from("direct:entry-" + spec.compositionId()).routeId("gestalt-entry-" + spec.compositionId());
                    for (String stepId : validation.topologicalOrder()) {
                        entry.to("direct:step-" + stepId);
                    }
                }
            });

            camel.start();
            Map<String, Object> initialState = new LinkedHashMap<>();
            if (input != null) {
                initialState.putAll(input);
            }
            Object lastOutput;
            try (ProducerTemplate template = camel.createProducerTemplate()) {
                @SuppressWarnings("unchecked")
                Map<String, Object> finalState = template.requestBody(
                    "direct:entry-" + spec.compositionId(), initialState, Map.class
                );
                String lastStepId = validation.topologicalOrder().get(validation.topologicalOrder().size() - 1);
                lastOutput = finalState.get(byId.get(lastStepId).outputKey());
            }

            long elapsedMicros = (System.nanoTime() - startNanos) / 1_000L;
            return new CompositionTrace(
                spec.compositionId(),
                spec.version(),
                spec.metadataDigest(),
                RuntimeKind.CAMEL_DIRECT,
                providerVersions,
                List.copyOf(reusedCapabilities),
                validation.topologicalOrder().size(),
                elapsedMicros,
                lastOutput,
                registry.canonicalDigest(lastOutput)
            );
        } catch (IllegalArgumentException e) {
            throw e;
        } catch (Exception e) {
            throw new IllegalStateException("Camel realization execution failed: " + e.getMessage(), e);
        }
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
}
