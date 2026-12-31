package org.nexus.solscript.composition;

import org.nexus.solscript.composition.CompositionModels.CapabilityContract;
import org.nexus.solscript.composition.CompositionModels.CompositionSpec;
import org.nexus.solscript.composition.CompositionModels.CompositionStep;
import org.nexus.solscript.composition.CompositionModels.RealizationBinding;
import org.nexus.solscript.composition.CompositionModels.ValidationResult;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Deque;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.Set;

/**
 * Trusted GS-06 validator / projector boundary.
 * Rejects cycles, type mismatches, forbidden effects, undeclared providers,
 * and raw URI/DSL/class injection BEFORE any execution occurs.
 */
public final class CompositionValidator {

    private static final java.util.regex.Pattern SAFE_ID = java.util.regex.Pattern.compile("^[a-zA-Z0-9._-]+$");

    private static final List<String> FORBIDDEN_PREFIXES = List.of(
        "http://", "https://", "jdbc:", "file:", "bean:", "class:", "exec:", "script:", "direct:", "nats:", "sql:"
    );

    public ValidationResult validate(
        CompositionSpec spec,
        Map<String, CapabilityContract> contracts,
        Map<String, RealizationBinding> providers,
        Map<String, CompositionSpec> existingCompositions
    ) {
        List<String> errors = new ArrayList<>();
        if (spec == null) {
            return new ValidationResult(false, List.of("NULL_SPEC"), List.of());
        }
        if (spec.compositionId() == null || spec.compositionId().isBlank()) {
            errors.add("MISSING_COMPOSITION_ID");
        } else if (!SAFE_ID.matcher(spec.compositionId()).matches()) {
            errors.add("FORBIDDEN_RAW_DSL_OR_URI:compositionId");
        }
        if (spec.steps() == null || spec.steps().isEmpty()) {
            errors.add("EMPTY_STEPS");
            return new ValidationResult(false, List.copyOf(errors), List.of());
        }

        Map<String, CompositionStep> byId = new LinkedHashMap<>();
        for (CompositionStep step : spec.steps()) {
            if (step.stepId() == null || step.stepId().isBlank()) {
                errors.add("MISSING_STEP_ID");
                continue;
            }
            if (!SAFE_ID.matcher(step.stepId()).matches()) {
                errors.add("FORBIDDEN_RAW_DSL_OR_URI:stepId:" + step.stepId());
                continue;
            }
            if (byId.put(step.stepId(), step) != null) {
                errors.add("DUPLICATE_STEP_ID:" + step.stepId());
                continue;
            }

            if (looksForbidden(step.capabilityId()) || looksForbidden(step.providerId())) {
                errors.add("FORBIDDEN_RAW_DSL_OR_URI:" + step.stepId());
                continue;
            }

            CapabilityContract contract = contracts.get(step.capabilityId());
            if (contract == null) {
                errors.add("UNDECLARED_CAPABILITY:" + step.stepId() + ":" + step.capabilityId());
                continue;
            }

            RealizationBinding binding = providers.get(step.providerId());
            if (binding == null) {
                errors.add("UNDECLARED_PROVIDER:" + step.stepId() + ":" + step.providerId());
                continue;
            }

            if (!Objects.equals(binding.capabilityId(), step.capabilityId())) {
                errors.add("PROVIDER_CAPABILITY_MISMATCH:" + step.stepId() + ":" + step.providerId());
            }

            // Type compatibility check against contract and provider binding
            if (step.inputType() != null && !Objects.equals(step.inputType(), binding.inputType())) {
                errors.add("TYPE_MISMATCH:input:" + step.stepId()
                    + ":expected=" + binding.inputType() + ",actual=" + step.inputType());
            }
            if (step.outputType() != null && !Objects.equals(step.outputType(), binding.outputType())) {
                errors.add("TYPE_MISMATCH:output:" + step.stepId()
                    + ":expected=" + binding.outputType() + ",actual=" + step.outputType());
            }

            // Effect class enforcement (no MUTATE_STATE inside READ_ONLY composition)
            if (binding.effectClass().exceeds(spec.allowedEffectClass())) {
                errors.add("FORBIDDEN_EFFECT:" + step.stepId()
                    + ":provider=" + binding.effectClass() + ",allowed=" + spec.allowedEffectClass());
            }
            if (binding.effectClass().exceeds(contract.maxEffectClass())) {
                errors.add("FORBIDDEN_EFFECT_CONTRACT:" + step.stepId()
                    + ":provider=" + binding.effectClass() + ",contractMax=" + contract.maxEffectClass());
            }

            // Recursive capability cycle check (A -> B -> A)
            if (Objects.equals(step.capabilityId(), spec.capabilityId())
                || createsCapabilityCycle(spec.capabilityId(), step.capabilityId(), existingCompositions, new LinkedHashSet<>())) {
                errors.add("CYCLE_DETECTED:capability:" + spec.capabilityId() + "->" + step.capabilityId());
            }
        }

        // Step-level DAG topological sort (Kahn's algorithm)
        Map<String, Integer> inDegree = new LinkedHashMap<>();
        Map<String, List<String>> adj = new LinkedHashMap<>();
        for (String id : byId.keySet()) {
            inDegree.put(id, 0);
            adj.put(id, new ArrayList<>());
        }
        for (CompositionStep step : byId.values()) {
            List<String> deps = step.dependsOnSteps() != null ? step.dependsOnSteps() : List.of();
            for (String dep : deps) {
                if (!byId.containsKey(dep)) {
                    errors.add("UNKNOWN_DEPENDENCY:" + step.stepId() + "->" + dep);
                } else {
                    adj.get(dep).add(step.stepId());
                    inDegree.put(step.stepId(), inDegree.get(step.stepId()) + 1);
                }
            }
        }

        Deque<String> queue = new ArrayDeque<>();
        for (Map.Entry<String, Integer> e : inDegree.entrySet()) {
            if (e.getValue() == 0) {
                queue.add(e.getKey());
            }
        }

        List<String> topo = new ArrayList<>();
        while (!queue.isEmpty()) {
            String cur = queue.removeFirst();
            topo.add(cur);
            for (String nxt : adj.get(cur)) {
                int d = inDegree.get(nxt) - 1;
                inDegree.put(nxt, d);
                if (d == 0) {
                    queue.addLast(nxt);
                }
            }
        }

        if (topo.size() != byId.size()) {
            errors.add("CYCLE_DETECTED:step_graph");
        }

        return new ValidationResult(errors.isEmpty(), List.copyOf(errors), List.copyOf(topo));
    }

    private static boolean createsCapabilityCycle(
        String rootCapability,
        String targetCapability,
        Map<String, CompositionSpec> existing,
        Set<String> visited
    ) {
        if (existing == null || targetCapability == null || !visited.add(targetCapability)) {
            return false;
        }
        for (CompositionSpec comp : existing.values()) {
            if (Objects.equals(comp.capabilityId(), targetCapability) && comp.steps() != null) {
                for (CompositionStep s : comp.steps()) {
                    if (Objects.equals(s.capabilityId(), rootCapability)) {
                        return true;
                    }
                    if (createsCapabilityCycle(rootCapability, s.capabilityId(), existing, visited)) {
                        return true;
                    }
                }
            }
        }
        return false;
    }

    private static boolean looksForbidden(String value) {
        if (value == null) {
            return true;
        }
        String lower = value.toLowerCase(Locale.ROOT).trim();
        for (String prefix : FORBIDDEN_PREFIXES) {
            if (lower.contains(prefix)) {
                return true;
            }
        }
        return lower.contains("${") || lower.contains("<route") || lower.contains("from(");
    }
}
