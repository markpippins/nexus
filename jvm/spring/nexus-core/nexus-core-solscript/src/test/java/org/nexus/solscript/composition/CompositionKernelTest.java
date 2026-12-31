package org.nexus.solscript.composition;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.solscript.composition.CompositionModels.CompositionSpec;
import org.nexus.solscript.composition.CompositionModels.CompositionStep;
import org.nexus.solscript.composition.CompositionModels.CompositionTrace;
import org.nexus.solscript.composition.CompositionModels.EffectClass;
import org.nexus.solscript.composition.CompositionModels.RealizationBinding;
import org.nexus.solscript.composition.CompositionModels.RuntimeKind;
import org.nexus.solscript.composition.CompositionModels.ValidationResult;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.Disposition;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;

import java.nio.file.Path;
import java.time.Instant;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

/**
 * GS-06 verification suite covering metadata-driven composition, capability reuse,
 * provider substitution, pre-invocation rejection of invalid graphs, restart
 * reconstruction, and Direct Spring vs Apache Camel 4.19+ bake-off parity.
 */
class CompositionKernelTest {

    private static final Instant T0 = Instant.parse("2026-12-31T12:00:00Z");
    private static final Instant T1 = Instant.parse("2026-12-31T13:00:00Z");

    private TrustedPrimitiveRegistry buildFixtureRegistry(Path storePath) {
        TrustedPrimitiveRegistry reg = new TrustedPrimitiveRegistry(null, storePath);
        // Register in-memory fixture snapshot provider (compatible with LoadWorkRequestSnapshot)
        reg.registerProvider(
            new RealizationBinding(
                "fixture-snapshot-v1", "LoadWorkRequestSnapshot", "1.0.0",
                "WorkRequestQuery", "SnapshotFrame", EffectClass.READ_ONLY, false
            ),
            this::fixtureSnapshot
        );
        // Register a second compatible provider to prove provider substitution
        reg.registerProvider(
            new RealizationBinding(
                "fixture-snapshot-alt-v2", "LoadWorkRequestSnapshot", "2.0.0",
                "WorkRequestQuery", "SnapshotFrame", EffectClass.READ_ONLY, false
            ),
            this::fixtureSnapshot
        );
        return reg;
    }

    private SnapshotFrame fixtureSnapshot(Map<String, Object> args) {
        String id = String.valueOf(args.get("workRequestId"));
        if ("WR-BLOCKED".equals(id)) {
            var subj = new WorkRequestSnapshot("WR-BLOCKED", "APPROVED", "r1", true, true, false, false, T0);
            var child = new WorkRequestSnapshot("WR-PREREQ", "DISPATCHED", "rb1", true, true, false, false, T0);
            var edge = new IncidentEdgeRecord("e1", "WR-BLOCKED", "WR-PREREQ", "blocked_by", T0, null, T0, false, child, null);
            return new SnapshotFrame("WR-BLOCKED", subj, T1, T1, "snap-fx", "REPEATABLE_READ", true, 1, List.of(edge), null);
        }
        var subj = new WorkRequestSnapshot(id, "APPROVED", "r1", true, true, false, false, T0);
        return new SnapshotFrame(id, subj, T1, T1, "snap-fx", "REPEATABLE_READ", true, 0, List.of(), null);
    }

    private static CompositionSpec explainWorkRequestSpec(String version, String snapshotProviderId, boolean includeThrottlerView) {
        List<CompositionStep> steps = new java.util.ArrayList<>();
        steps.add(new CompositionStep(
            "load-snapshot", "LoadWorkRequestSnapshot", snapshotProviderId,
            "WorkRequestQuery", "SnapshotFrame",
            Map.of("workRequestId", "workRequestId"), "snapshot", List.of(), null
        ));
        steps.add(new CompositionStep(
            "eval-eligibility", "EvaluateDispatchEligibility", "sol-dispatch-evaluator-v2",
            "SnapshotFrame", "DispatchEligibilityExplanation",
            Map.of("snapshot", "snapshot"), "explanation", List.of("load-snapshot"), null
        ));
        if (includeThrottlerView) {
            steps.add(new CompositionStep(
                "project-view", "ProjectThrottlerExplanation", "throttler-explanation-projector-v1",
                "DispatchEligibilityExplanation", "ThrottlerExplanationView",
                Map.of("explanation", "explanation"), "view", List.of("eval-eligibility"), null
            ));
        }
        return new CompositionSpec(
            "explain-work-request-eligibility", version, "ExplainWorkRequestEligibility",
            "WorkRequestQuery",
            includeThrottlerView ? "ThrottlerExplanationView" : "DispatchEligibilityExplanation",
            EffectClass.PROJECT_VIEW, "gs05-ruling-62478d1e", steps
        );
    }

    private static CompositionSpec explainCampaignReadinessSpec(String explainVersion) {
        return new CompositionSpec(
            "explain-campaign-readiness", "1.0.0", "ExplainCampaignReadiness",
            "CampaignQuery", "CampaignReadinessView", EffectClass.PROJECT_VIEW, "gs06-campaign-readiness",
            List.of(
                new CompositionStep(
                    "load-members", "LoadCampaignMembers", "input-campaign-members-v1",
                    "CampaignQuery", "WorkRequestIdList",
                    Map.of("memberWorkRequestIds", "memberWorkRequestIds"), "members", List.of(), null
                ),
                new CompositionStep(
                    "explain-each", "ExplainWorkRequestEligibility",
                    "composition:explain-work-request-eligibility@" + explainVersion,
                    "WorkRequestQuery", "DispatchEligibilityExplanation",
                    Map.of("workRequestId", "$item"), "memberExplanations", List.of("load-members"), "members"
                ),
                new CompositionStep(
                    "aggregate", "AggregateCampaignReadiness", "campaign-readiness-aggregator-v1",
                    "MemberExplanationList", "CampaignReadinessView",
                    Map.of("campaignId", "campaignId", "memberExplanations", "memberExplanations"),
                    "readiness", List.of("explain-each"), null
                )
            )
        );
    }

    @Test
    void composeReuseMetadataChangeProviderSwapAndCamelVsDirectSpringBakeOff(@TempDir Path tmp) {
        Path store = tmp.resolve("compositions.json");
        TrustedPrimitiveRegistry reg = buildFixtureRegistry(store);
        DirectSpringCompositionExecutor direct = new DirectSpringCompositionExecutor(reg);
        CamelCompositionExecutor camel = new CamelCompositionExecutor(reg);

        // 1. Register v1 ExplainWorkRequestEligibility and compose it into ExplainCampaignReadiness
        assertTrue(reg.registerComposition(explainWorkRequestSpec("1.0.0", "fixture-snapshot-v1", false)).valid());
        CompositionSpec campaignSpec = explainCampaignReadinessSpec("1.0.0");
        assertTrue(reg.registerComposition(campaignSpec).valid());

        Map<String, Object> campaignInput = Map.of(
            "campaignId", "gestalt",
            "memberWorkRequestIds", List.of("WR-READY", "WR-BLOCKED")
        );

        // 2. Run through BOTH Direct Spring and Apache Camel 4.19+ (comparedRuntimes=2)
        CompositionTrace directTrace = direct.execute(campaignSpec, campaignInput);
        CompositionTrace camelTrace = camel.execute(campaignSpec, campaignInput);

        assertEquals(RuntimeKind.DIRECT_SPRING, directTrace.runtimeKind());
        assertEquals(RuntimeKind.CAMEL_DIRECT, camelTrace.runtimeKind());
        assertEquals(directTrace.canonicalOutputDigest(), camelTrace.canonicalOutputDigest(),
            "Direct Spring and Apache Camel must produce identical canonical outputs");
        assertTrue(directTrace.reusedCapabilities().contains("ExplainWorkRequestEligibility@1.0.0"));
        assertTrue(camelTrace.reusedCapabilities().contains("ExplainWorkRequestEligibility@1.0.0"));

        @SuppressWarnings("unchecked")
        Map<String, Object> readiness = (Map<String, Object>) directTrace.output();
        assertEquals(false, readiness.get("ready"));
        assertEquals(1, readiness.get("eligibleCount"));
        assertEquals(1, readiness.get("vetoedCount"));
        assertEquals(List.of("WR-BLOCKED"), readiness.get("blockingWorkRequests"));

        // 3. Metadata-only graph change (add Throttler view projector in v2) on unchanged JVM binary
        CompositionSpec v2 = explainWorkRequestSpec("2.0.0", "fixture-snapshot-v1", true);
        assertTrue(reg.registerComposition(v2).valid());
        CompositionTrace v2Trace = direct.execute(v2, Map.of("workRequestId", "WR-BLOCKED"));
        assertEquals(3, v2Trace.stepCount());
        @SuppressWarnings("unchecked")
        Map<String, Object> view = (Map<String, Object>) v2Trace.output();
        assertEquals("ThrottlerWorkRequestEligibility", view.get("viewType"));
        assertEquals("VETOED", view.get("disposition"));

        // 4. Compatible provider swap reproduces identical canonical answer
        CompositionSpec swapped = explainWorkRequestSpec("1.1.0", "fixture-snapshot-alt-v2", false);
        assertTrue(reg.registerComposition(swapped).valid());
        CompositionTrace origSingle = direct.execute(
            reg.getComposition("explain-work-request-eligibility", "1.0.0"), Map.of("workRequestId", "WR-BLOCKED"));
        CompositionTrace swapSingle = direct.execute(swapped, Map.of("workRequestId", "WR-BLOCKED"));
        assertEquals(origSingle.canonicalOutputDigest(), swapSingle.canonicalOutputDigest());
        assertEquals(Disposition.VETOED, ((DispatchEligibilityExplanation) swapSingle.output()).disposition());

        // 5. Restart reconstruction from durable metadata store reproduces exact approved digest
        TrustedPrimitiveRegistry restarted = buildFixtureRegistry(store);
        restarted.reconstructFromStore();
        CompositionSpec reconstructed = restarted.getComposition("explain-campaign-readiness", "1.0.0");
        assertNotNull(reconstructed);
        assertEquals(campaignSpec.metadataDigest(), reconstructed.metadataDigest());
        CompositionTrace afterRestart = new DirectSpringCompositionExecutor(restarted).execute(reconstructed, campaignInput);
        assertEquals(directTrace.canonicalOutputDigest(), afterRestart.canonicalOutputDigest());
    }

    @Test
    void rejectsCycleTypeMismatchForbiddenEffectUndeclaredProviderAndRawDslBeforeInvocation() {
        TrustedPrimitiveRegistry reg = buildFixtureRegistry(null);
        // Register a MUTATE_STATE provider to test effect-class rejection inside READ_ONLY composition
        reg.registerProvider(
            new RealizationBinding(
                "mutating-provider-v1", "LoadWorkRequestSnapshot", "1.0.0",
                "WorkRequestQuery", "SnapshotFrame", EffectClass.MUTATE_STATE, false
            ),
            args -> {
                fail("Forbidden provider must never be invoked");
                return null;
            }
        );

        // 1. Cycle in step dependencies
        CompositionSpec cyclic = new CompositionSpec(
            "bad-cycle", "1.0.0", "ExplainWorkRequestEligibility", "WorkRequestQuery", "SnapshotFrame",
            EffectClass.READ_ONLY, "test",
            List.of(
                new CompositionStep("s1", "LoadWorkRequestSnapshot", "fixture-snapshot-v1",
                    "WorkRequestQuery", "SnapshotFrame", Map.of(), "a", List.of("s2"), null),
                new CompositionStep("s2", "LoadWorkRequestSnapshot", "fixture-snapshot-v1",
                    "WorkRequestQuery", "SnapshotFrame", Map.of(), "b", List.of("s1"), null)
            )
        );
        ValidationResult rCycle = reg.registerComposition(cyclic);
        assertFalse(rCycle.valid());
        assertTrue(rCycle.errors().stream().anyMatch(e -> e.startsWith("CYCLE_DETECTED")));

        // 2. Incompatible type
        CompositionSpec badType = new CompositionSpec(
            "bad-type", "1.0.0", "ExplainWorkRequestEligibility", "WorkRequestQuery", "SnapshotFrame",
            EffectClass.READ_ONLY, "test",
            List.of(new CompositionStep("s1", "LoadWorkRequestSnapshot", "fixture-snapshot-v1",
                "WrongInputType", "SnapshotFrame", Map.of(), "a", List.of(), null))
        );
        assertFalse(reg.registerComposition(badType).valid());

        // 3. Forbidden effect (MUTATE_STATE inside READ_ONLY)
        CompositionSpec badEffect = new CompositionSpec(
            "bad-effect", "1.0.0", "ExplainWorkRequestEligibility", "WorkRequestQuery", "SnapshotFrame",
            EffectClass.READ_ONLY, "test",
            List.of(new CompositionStep("s1", "LoadWorkRequestSnapshot", "mutating-provider-v1",
                "WorkRequestQuery", "SnapshotFrame", Map.of(), "a", List.of(), null))
        );
        ValidationResult rEffect = reg.registerComposition(badEffect);
        assertFalse(rEffect.valid());
        assertTrue(rEffect.errors().stream().anyMatch(e -> e.startsWith("FORBIDDEN_EFFECT")));

        // 4. Undeclared provider
        CompositionSpec undeclared = new CompositionSpec(
            "bad-provider", "1.0.0", "ExplainWorkRequestEligibility", "WorkRequestQuery", "SnapshotFrame",
            EffectClass.READ_ONLY, "test",
            List.of(new CompositionStep("s1", "LoadWorkRequestSnapshot", "nonexistent-provider",
                "WorkRequestQuery", "SnapshotFrame", Map.of(), "a", List.of(), null))
        );
        assertFalse(reg.registerComposition(undeclared).valid());

        // 5. Raw URI / Camel DSL injection rejected
        CompositionSpec rawUri = new CompositionSpec(
            "bad-uri", "1.0.0", "ExplainWorkRequestEligibility", "WorkRequestQuery", "SnapshotFrame",
            EffectClass.READ_ONLY, "test",
            List.of(new CompositionStep("s1", "LoadWorkRequestSnapshot", "http://192.168.1.252:3101/api",
                "WorkRequestQuery", "SnapshotFrame", Map.of(), "a", List.of(), null))
        );
        ValidationResult rUri = reg.registerComposition(rawUri);
        assertFalse(rUri.valid());
        assertTrue(rUri.errors().stream().anyMatch(e -> e.startsWith("FORBIDDEN_RAW_DSL_OR_URI")));

        // Direct & Camel executors must also refuse invalid specs before invocation
        DirectSpringCompositionExecutor direct = new DirectSpringCompositionExecutor(reg);
        CamelCompositionExecutor camel = new CamelCompositionExecutor(reg);
        assertThrows(IllegalArgumentException.class, () -> direct.execute(badEffect, Map.of()));
        assertThrows(IllegalArgumentException.class, () -> camel.execute(badEffect, Map.of()));
    }
}
