package org.nexus.solscript.composition;

import org.nexus.solscript.composition.CompositionModels.CompositionSpec;
import org.nexus.solscript.composition.CompositionModels.CompositionTrace;
import org.nexus.solscript.composition.CompositionModels.RuntimeComparison;
import org.nexus.solscript.composition.CompositionModels.RuntimeKind;
import org.nexus.solscript.composition.CompositionModels.ValidationResult;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;

/**
 * GS-06 REST facade for metadata-driven capability composition & Direct-Spring vs Camel bake-off.
 */
@RestController
@RequestMapping("/api/solscript/compositions")
public class CompositionController {

    private final TrustedPrimitiveRegistry registry;
    private final DirectSpringCompositionExecutor directExecutor;
    private final CamelCompositionExecutor camelExecutor;

    public CompositionController(
        TrustedPrimitiveRegistry registry,
        DirectSpringCompositionExecutor directExecutor,
        CamelCompositionExecutor camelExecutor
    ) {
        this.registry = registry;
        this.directExecutor = directExecutor;
        this.camelExecutor = camelExecutor;
    }

    @GetMapping
    public Map<String, Object> list() {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("contracts", registry.contracts().keySet().stream().sorted().toList());
        out.put("providers", registry.bindings().keySet().stream().sorted().toList());
        out.put("compositions", registry.compositions().entrySet().stream()
            .filter(e -> e.getKey().contains("@"))
            .map(e -> Map.of(
                "compositionId", e.getValue().compositionId(),
                "version", e.getValue().version(),
                "capabilityId", e.getValue().capabilityId(),
                "metadataDigest", e.getValue().metadataDigest()
            ))
            .toList());
        return out;
    }

    @PostMapping("/register")
    public Map<String, Object> register(@RequestBody CompositionSpec spec) {
        ValidationResult vr = registry.registerComposition(spec);
        if (!vr.valid()) {
            throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "Validation failed: " + vr.errors());
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("registered", true);
        out.put("compositionId", spec.compositionId());
        out.put("version", spec.version());
        out.put("metadataDigest", spec.metadataDigest());
        out.put("topologicalOrder", vr.topologicalOrder());
        return out;
    }

    @PostMapping("/execute")
    public CompositionTrace execute(@RequestBody Map<String, Object> body) {
        String compositionId = requireStr(body, "compositionId");
        String version = body.get("version") != null ? String.valueOf(body.get("version")) : null;
        String runtimeRaw = body.get("runtime") != null ? String.valueOf(body.get("runtime")) : "DIRECT_SPRING";
        @SuppressWarnings("unchecked")
        Map<String, Object> input = (Map<String, Object>) body.getOrDefault("input", Map.of());

        CompositionSpec spec = registry.getComposition(compositionId, version);
        if (spec == null) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Composition not found: " + compositionId);
        }
        RuntimeKind kind = RuntimeKind.valueOf(runtimeRaw.toUpperCase());
        return kind == RuntimeKind.CAMEL_DIRECT
            ? camelExecutor.execute(spec, input)
            : directExecutor.execute(spec, input);
    }

    @PostMapping("/compare")
    public RuntimeComparison compare(@RequestBody Map<String, Object> body) {
        String compositionId = requireStr(body, "compositionId");
        String version = body.get("version") != null ? String.valueOf(body.get("version")) : null;
        @SuppressWarnings("unchecked")
        Map<String, Object> input = (Map<String, Object>) body.getOrDefault("input", Map.of());

        CompositionSpec spec = registry.getComposition(compositionId, version);
        if (spec == null) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Composition not found: " + compositionId);
        }
        CompositionTrace direct = directExecutor.execute(spec, input);
        CompositionTrace camel = camelExecutor.execute(spec, input);
        return new RuntimeComparison(
            spec.compositionId(),
            spec.version(),
            spec.metadataDigest(),
            Objects.equals(direct.canonicalOutputDigest(), camel.canonicalOutputDigest()),
            direct,
            camel
        );
    }

    private static String requireStr(Map<String, Object> body, String key) {
        Object val = body.get(key);
        if (val == null || String.valueOf(val).isBlank()) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, key + " is required");
        }
        return String.valueOf(val).trim();
    }
}
