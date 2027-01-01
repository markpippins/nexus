package org.nexus.correspondence;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.model.CorrespondenceModels.Envelope;
import org.nexus.correspondence.model.CorrespondenceModels.Kind;
import org.nexus.correspondence.model.CorrespondenceModels.Receipt;
import org.nexus.correspondence.model.CorrespondenceModels.State;

import java.nio.file.Path;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;

class CorrespondenceLineageParityTest {
    @TempDir Path temp;

    private Envelope env(String messageId, Kind kind, String quotes, String supersedes, String retracts) {
        return new Envelope("v1", "iridium", messageId, "titanium", "2026-12-31T00:00:00Z",
                kind, "internal", quotes, supersedes, retracts, Map.of("x", messageId));
    }

    @Test void quoteUsesReferencedCorrespondenceIdAndNestedChain() {
        CorrespondenceService s = new CorrespondenceService();
        Receipt r1 = s.intake(env("m1", Kind.observation_report, null, null, null), "iridium", "rest");
        Receipt r2 = s.intake(env("m2", Kind.observation_report, "m1", null, null), "iridium", "rest");
        assertEquals(State.stored, r2.state());
        assertEquals(List.of(r1.correspondenceId()), r2.lineageChain());
        assertFalse(r2.lineageChain().contains("m1"));

        Receipt r3 = s.intake(env("m3", Kind.observation_report, "m2", null, null), "iridium", "rest");
        assertEquals(List.of(r1.correspondenceId(), r2.correspondenceId()), r3.lineageChain());
    }

    @Test void missingQuoteUsesExternalPrefixAndStoredState() {
        CorrespondenceService s = new CorrespondenceService();
        Receipt r = s.intake(env("quote-missing", Kind.observation_report, "absent", null, null), "iridium", "rest");
        assertEquals(State.stored, r.state());
        assertEquals(List.of("external:absent"), r.lineageChain());
    }

    @Test void missingPredecessorUsesUnresolvedPrefix() {
        CorrespondenceService s = new CorrespondenceService();
        Receipt correction = s.intake(env("corr-missing", Kind.correction, null, "missing-supersedes", null), "iridium", "rest");
        assertEquals(State.unresolved_predecessor, correction.state());
        assertEquals(List.of("unresolved:missing-supersedes"), correction.lineageChain());

        Receipt retraction = s.intake(env("retr-missing", Kind.retraction, null, null, "missing-retracts"), "iridium", "rest");
        assertEquals(State.unresolved_predecessor, retraction.state());
        assertEquals(List.of("unresolved:missing-retracts"), retraction.lineageChain());

        Receipt r1 = s.intake(env("present-quote", Kind.observation_report, null, null, null), "iridium", "rest");
        Receipt both = s.intake(env("both", Kind.correction, "present-quote", "missing-after-quote", null), "iridium", "rest");
        assertEquals(State.unresolved_predecessor, both.state());
        assertEquals(List.of(r1.correspondenceId(), "unresolved:missing-after-quote"), both.lineageChain());
    }

    @Test void existingPredecessorUsesPredecessorChainAndCorrespondenceId() {
        CorrespondenceService s = new CorrespondenceService();
        Receipt r1 = s.intake(env("base", Kind.observation_report, null, null, null), "iridium", "rest");
        Receipt correction = s.intake(env("fix", Kind.correction, null, "base", null), "iridium", "rest");
        assertEquals(State.stored, correction.state());
        assertEquals(List.of(r1.correspondenceId()), correction.lineageChain());

        Receipt retraction = s.intake(env("retract", Kind.retraction, null, null, "fix"), "iridium", "rest");
        assertEquals(State.stored, retraction.state());
        assertEquals(List.of(r1.correspondenceId(), correction.correspondenceId()), retraction.lineageChain());
    }

    @Test void replayAndReloadKeepLineageStable() {
        Path path = temp.resolve("lineage.json");
        CorrespondenceService first = new CorrespondenceService("titanium", 256 * 1024, path);
        Receipt r1 = first.intake(env("persist-base", Kind.observation_report, null, null, null), "iridium", "rest");
        Envelope correction = env("persist-fix", Kind.correction, null, "persist-base", null);
        Receipt r2 = first.intake(correction, "iridium", "rest");
        assertEquals(List.of(r1.correspondenceId()), r2.lineageChain());

        CorrespondenceService reloaded = new CorrespondenceService("titanium", 256 * 1024, path);
        Receipt stored = reloaded.receipt(r2.receiptId(), "iridium");
        assertEquals(State.stored, stored.state());
        assertEquals(List.of(r1.correspondenceId()), stored.lineageChain());

        Receipt replay = reloaded.intake(correction, "iridium", "file");
        assertEquals(State.replayed, replay.state());
        assertEquals(r2.lineageChain(), replay.lineageChain());
    }
}
