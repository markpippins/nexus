package org.nexus.solscript.composition;

import com.fasterxml.jackson.core.JsonGenerator;
import com.fasterxml.jackson.databind.JsonSerializer;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.SerializationFeature;
import com.fasterxml.jackson.databind.SerializerProvider;
import com.fasterxml.jackson.databind.module.SimpleModule;
import org.nexus.solscript.composition.CompositionModels.CapabilityContract;
import org.nexus.solscript.composition.CompositionModels.CompositionSpec;
import org.nexus.solscript.composition.CompositionModels.EffectClass;
import org.nexus.solscript.composition.CompositionModels.RealizationBinding;
import org.nexus.solscript.composition.CompositionModels.ValidationResult;
import org.nexus.solscript.dispatch.DispatchEdgeVocabulary;
import org.nexus.solscript.dispatch.DispatchEligibilityEvaluator;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.Disposition;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.PgDispatchEligibilityRepository;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.Function;

/**
 * Minimal Trusted Primitive Kernel + Approved Composition Registry for GS-06.
 *
 * Hosts 3 read-only primitive families (Snapshot Read, Pure Governance Evaluator,
 * Receipt/View Projector) plus durable metadata persistence for restart reconstruction.
 */
@Service
public class TrustedPrimitiveRegistry {

    private final Map<String, CapabilityContract> contracts = new ConcurrentHashMap<>();
    private final Map<String, RealizationBinding> bindings = new ConcurrentHashMap<>();
    private final Map<String, Function<Map<String, Object>, Object>> implementations = new ConcurrentHashMap<>();
    private final Map<String, CompositionSpec> compositions = new ConcurrentHashMap<>();

    private final CompositionValidator validator = new CompositionValidator();
    private final DispatchEligibilityEvaluator dispatchEvaluator = new DispatchEligibilityEvaluator();
    private final ObjectProvider<PgDispatchEligibilityRepository> pgRepoProvider;
    private final ObjectMapper canonicalMapper;
    private final Path persistencePath;

    @Autowired
    public TrustedPrimitiveRegistry(ObjectProvider<PgDispatchEligibilityRepository> pgRepoProvider) {
        this(pgRepoProvider, defaultPersistencePath());
    }

    public TrustedPrimitiveRegistry(
        ObjectProvider<PgDispatchEligibilityRepository> pgRepoProvider,
        Path persistencePath
    ) {
        this.pgRepoProvider = pgRepoProvider;
        this.persistencePath = persistencePath;
        this.canonicalMapper = new ObjectMapper();
        SimpleModule instantModule = new SimpleModule();
        instantModule.addSerializer(Instant.class, new JsonSerializer<>() {
            @Override
            public void serialize(Instant value, JsonGenerator gen, SerializerProvider serializers) throws java.io.IOException {
                gen.writeString(value.toString());
            }
        });
        this.canonicalMapper.registerModule(instantModule);
        this.canonicalMapper.configure(SerializationFeature.ORDER_MAP_ENTRIES_BY_KEYS, true);
        this.canonicalMapper.configure(SerializationFeature.WRITE_DATES_AS_TIMESTAMPS, false);
        registerBuiltInPrimitives();
        loadPersistedCompositions();
    }

    private static Path defaultPersistencePath() {
        String env = System.getenv("GESTALT_COMPOSITION_STORE");
        if (env != null && !env.isBlank()) {
            return Path.of(env);
        }
        return null;
    }

    private void registerBuiltInPrimitives() {
        // 1. Snapshot Read Primitives
        registerContract(new CapabilityContract(
            "LoadWorkRequestSnapshot", "1.0.0", "WorkRequestQuery", "SnapshotFrame",
            EffectClass.READ_ONLY, "gs05-ruling-62478d1e"
        ));
        registerProvider(
            new RealizationBinding(
                "pg-work-request-snapshot-v1", "LoadWorkRequestSnapshot", "1.0.0",
                "WorkRequestQuery", "SnapshotFrame", EffectClass.READ_ONLY, false
            ),
            args -> {
                String wrId = String.valueOf(args.get("workRequestId"));
                Instant validAt = parseInstant(args.get("validAt"), Instant.now());
                Instant cutoff = parseInstant(args.get("recordedCutoff"), Instant.now());
                PgDispatchEligibilityRepository repo = pgRepoProvider != null ? pgRepoProvider.getIfAvailable() : null;
                if (repo == null) {
                    return new SnapshotFrame(
                        wrId, null, validAt, cutoff, null, "NONE", false, -1, List.of(), "DATASOURCE_UNAVAILABLE"
                    );
                }
                return repo.readSnapshot(wrId, validAt, cutoff);
            }
        );

        registerContract(new CapabilityContract(
            "LoadCampaignMembers", "1.0.0", "CampaignQuery", "WorkRequestIdList",
            EffectClass.READ_ONLY, "gs06-campaign-read"
        ));
        registerProvider(
            new RealizationBinding(
                "input-campaign-members-v1", "LoadCampaignMembers", "1.0.0",
                "CampaignQuery", "WorkRequestIdList", EffectClass.READ_ONLY, false
            ),
            args -> {
                Object raw = args.get("memberWorkRequestIds");
                if (raw instanceof List<?> list) {
                    return list.stream().map(String::valueOf).toList();
                }
                return List.of();
            }
        );

        // 2. Pure Governance Evaluator Primitives
        registerContract(new CapabilityContract(
            "EvaluateDispatchEligibility", "2.0.0", "SnapshotFrame", "DispatchEligibilityExplanation",
            EffectClass.READ_ONLY, "gs05-ruling-62478d1e"
        ));
        registerProvider(
            new RealizationBinding(
                "sol-dispatch-evaluator-v2", "EvaluateDispatchEligibility", "2.0.0",
                "SnapshotFrame", "DispatchEligibilityExplanation", EffectClass.READ_ONLY, false
            ),
            args -> {
                Object snap = args.get("snapshot");
                if (snap instanceof SnapshotFrame frame) {
                    return dispatchEvaluator.evaluate(frame);
                }
                throw new IllegalArgumentException("Expected SnapshotFrame for key 'snapshot'");
            }
        );

        // 3. Receipt & View Projector Primitives
        registerContract(new CapabilityContract(
            "ProjectThrottlerExplanation", "1.0.0", "DispatchEligibilityExplanation", "ThrottlerExplanationView",
            EffectClass.PROJECT_VIEW, "gs06-throttler-view"
        ));
        registerProvider(
            new RealizationBinding(
                "throttler-explanation-projector-v1", "ProjectThrottlerExplanation", "1.0.0",
                "DispatchEligibilityExplanation", "ThrottlerExplanationView", EffectClass.PROJECT_VIEW, false
            ),
            args -> {
                DispatchEligibilityExplanation exp = (DispatchEligibilityExplanation) args.get("explanation");
                Map<String, Object> view = new LinkedHashMap<>();
                view.put("viewType", "ThrottlerWorkRequestEligibility");
                view.put("subjectId", exp.subjectId());
                view.put("disposition", exp.disposition().name());
                view.put("dependencySatisfied", exp.dependencySatisfied());
                view.put("grantsExecutionAuthority", exp.grantsExecutionAuthority());
                view.put("blockerCount", exp.blockingEdges().size());
                view.put("nonProofReasons", exp.nonProofReasons());
                view.put("ruleVersion", exp.ruleVersion());
                view.put("explanationDigest", exp.explanationDigest());
                return view;
            }
        );

        registerContract(new CapabilityContract(
            "AggregateCampaignReadiness", "1.0.0", "MemberExplanationList", "CampaignReadinessView",
            EffectClass.PROJECT_VIEW, "gs06-campaign-readiness"
        ));
        registerProvider(
            new RealizationBinding(
                "campaign-readiness-aggregator-v1", "AggregateCampaignReadiness", "1.0.0",
                "MemberExplanationList", "CampaignReadinessView", EffectClass.PROJECT_VIEW, false
            ),
            args -> {
                String campaignId = String.valueOf(args.getOrDefault("campaignId", "gestalt"));
                @SuppressWarnings("unchecked")
                List<Object> memberResults = (List<Object>) args.getOrDefault("memberExplanations", List.of());
                int eligible = 0;
                int vetoed = 0;
                int nonProof = 0;
                List<String> blockingWorkRequests = new ArrayList<>();
                List<Map<String, Object>> members = new ArrayList<>();
                for (Object obj : memberResults) {
                    if (obj instanceof DispatchEligibilityExplanation exp) {
                        if (exp.disposition() == Disposition.ELIGIBLE) {
                            eligible++;
                        } else if (exp.disposition() == Disposition.VETOED) {
                            vetoed++;
                            blockingWorkRequests.add(exp.subjectId());
                        } else {
                            nonProof++;
                            blockingWorkRequests.add(exp.subjectId());
                        }
                        Map<String, Object> m = new LinkedHashMap<>();
                        m.put("subjectId", exp.subjectId());
                        m.put("disposition", exp.disposition().name());
                        m.put("blockerCount", exp.blockingEdges().size());
                        m.put("explanationDigest", exp.explanationDigest());
                        members.add(m);
                    }
                }
                Map<String, Object> out = new LinkedHashMap<>();
                out.put("campaignId", campaignId);
                out.put("ready", vetoed == 0 && nonProof == 0 && !memberResults.isEmpty());
                out.put("totalMembers", memberResults.size());
                out.put("eligibleCount", eligible);
                out.put("vetoedCount", vetoed);
                out.put("nonProofCount", nonProof);
                out.put("blockingWorkRequests", blockingWorkRequests);
                out.put("members", members);
                return out;
            }
        );

        // High-level composed capability contracts
        registerContract(new CapabilityContract(
            "ExplainWorkRequestEligibility", "1.0.0", "WorkRequestQuery", "DispatchEligibilityExplanation",
            EffectClass.PROJECT_VIEW, "gs05-ruling-62478d1e"
        ));
        registerContract(new CapabilityContract(
            "ExplainCampaignReadiness", "1.0.0", "CampaignQuery", "CampaignReadinessView",
            EffectClass.PROJECT_VIEW, "gs06-campaign-readiness"
        ));
    }

    public void registerContract(CapabilityContract contract) {
        contracts.put(contract.capabilityId(), contract);
    }

    public void registerProvider(RealizationBinding binding, Function<Map<String, Object>, Object> fn) {
        bindings.put(binding.providerId(), binding);
        implementations.put(binding.providerId(), fn);
    }

    public ValidationResult registerComposition(CompositionSpec spec) {
        ValidationResult res = validator.validate(spec, contracts, bindings, compositions);
        if (!res.valid()) {
            return res;
        }
        String key = specKey(spec.compositionId(), spec.version());
        compositions.put(key, spec);
        compositions.put(spec.compositionId(), spec); // latest pointer

        // Register this approved composition itself as a reusable capability provider!
        String providerId = "composition:" + spec.compositionId() + "@" + spec.version();
        bindings.put(providerId, new RealizationBinding(
            providerId,
            spec.capabilityId(),
            spec.version(),
            spec.inputType(),
            spec.outputType(),
            spec.allowedEffectClass(),
            true
        ));
        persistCompositions();
        return res;
    }

    public ValidationResult validateOnly(CompositionSpec spec) {
        return validator.validate(spec, contracts, bindings, compositions);
    }

    public CompositionSpec getComposition(String compositionId, String version) {
        if (version != null && !version.isBlank()) {
            return compositions.get(specKey(compositionId, version));
        }
        return compositions.get(compositionId);
    }

    public RealizationBinding getBinding(String providerId) {
        return bindings.get(providerId);
    }

    public Function<Map<String, Object>, Object> getImplementation(String providerId) {
        return implementations.get(providerId);
    }

    public Map<String, CapabilityContract> contracts() {
        return Collections.unmodifiableMap(contracts);
    }

    public Map<String, RealizationBinding> bindings() {
        return Collections.unmodifiableMap(bindings);
    }

    public Map<String, CompositionSpec> compositions() {
        return Collections.unmodifiableMap(compositions);
    }

    public String canonicalDigest(Object obj) {
        try {
            String json = canonicalMapper.writeValueAsString(obj);
            return DispatchEdgeVocabulary.sha256Hex(json);
        } catch (Exception e) {
            throw new IllegalStateException("Failed to canonicalize output", e);
        }
    }

    private static String specKey(String id, String version) {
        return id + "@" + version;
    }

    private static Instant parseInstant(Object raw, Instant fallback) {
        if (raw == null || String.valueOf(raw).isBlank()) {
            return fallback;
        }
        return raw instanceof Instant inst ? inst : Instant.parse(String.valueOf(raw));
    }

    private void persistCompositions() {
        if (persistencePath == null) {
            return;
        }
        try {
            if (persistencePath.getParent() != null) {
                Files.createDirectories(persistencePath.getParent());
            }
            Map<String, CompositionSpec> uniqueByKey = new LinkedHashMap<>();
            for (Map.Entry<String, CompositionSpec> e : compositions.entrySet()) {
                if (e.getKey().contains("@")) {
                    uniqueByKey.put(e.getKey(), e.getValue());
                }
            }
            canonicalMapper.writerWithDefaultPrettyPrinter()
                .writeValue(persistencePath.toFile(), uniqueByKey.values());
        } catch (Exception e) {
            throw new IllegalStateException("Failed to persist compositions to " + persistencePath, e);
        }
    }

    public void reconstructFromStore() {
        loadPersistedCompositions();
    }

    private void loadPersistedCompositions() {
        if (persistencePath == null || !Files.exists(persistencePath)) {
            return;
        }
        try {
            CompositionSpec[] loaded = canonicalMapper.readValue(persistencePath.toFile(), CompositionSpec[].class);
            List<CompositionSpec> pending = new ArrayList<>(List.of(loaded));
            boolean progress = true;
            while (progress && !pending.isEmpty()) {
                progress = false;
                List<CompositionSpec> remaining = new ArrayList<>();
                for (CompositionSpec spec : pending) {
                    ValidationResult vr = validator.validate(spec, contracts, bindings, compositions);
                    if (vr.valid()) {
                        compositions.put(specKey(spec.compositionId(), spec.version()), spec);
                        compositions.put(spec.compositionId(), spec);
                        String providerId = "composition:" + spec.compositionId() + "@" + spec.version();
                        bindings.put(providerId, new RealizationBinding(
                            providerId, spec.capabilityId(), spec.version(),
                            spec.inputType(), spec.outputType(), spec.allowedEffectClass(), true
                        ));
                        progress = true;
                    } else {
                        remaining.add(spec);
                    }
                }
                pending = remaining;
            }
        } catch (Exception e) {
            throw new IllegalStateException("Failed to reconstruct compositions from " + persistencePath, e);
        }
    }
}
