package org.nexus.correspondence;

import com.fasterxml.jackson.databind.JsonNode;
import org.junit.jupiter.api.Test;
import org.nexus.correspondence.core.CanonicalJson;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.SlashInquiryCompiler;
import org.nexus.correspondence.core.SlashInquiryCompiler.CompileOptions;
import org.nexus.correspondence.model.CorrespondenceModels.Inquiry;

import java.io.InputStream;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

class SlashInquiryCompilerTest {

    @Test void compilesControlledSharedContractFixtures() throws Exception {
        JsonNode root;
        try (InputStream in = getClass().getResourceAsStream("/correspondence/nc05-inquiry-contract-fixture.json")) {
            assertNotNull(in);
            root = CanonicalJson.MAPPER.readTree(in);
        }
        assertEquals(3, root.path("cases").size());
        SlashInquiryCompiler compiler = new SlashInquiryCompiler();
        for (JsonNode c : root.path("cases")) {
            String name = c.path("name").asText();
            Inquiry q = compiler.compile(c.path("input").asText(), new CompileOptions(
                    textOrNull(c, "audience"), textOrNull(c, "policyVersion"), textOrNull(c, "nowIso"),
                    null, null, null, null, null, null));
            JsonNode e = c.path("expected");
            assertEquals(e.path("inquiryId").asText(), q.inquiryId(), name);
            assertEquals(e.path("expectedRespondent").asText(), q.expectedRespondent(), name);
            assertEquals(e.path("intendedAudience").asText(), q.intendedAudience(), name);
            assertEquals(e.path("contract").asText(), q.contract(), name);
            assertEquals(e.path("schemaVersion").asText(), q.schemaVersion(), name);
            assertEquals(CanonicalJson.text(e.path("args")), CanonicalJson.text(q.args()), name);
            assertEquals(CanonicalJson.text(e.path("projection")), CanonicalJson.text(q.projection()), name);
            assertEquals(CanonicalJson.text(e.path("timeFrame")), CanonicalJson.text(q.timeFrame()), name);
            assertEquals(e.path("policyVersion").asText(), q.policyVersion(), name);
            assertEquals(e.path("expiresAt").asText(), q.expiresAt(), name);
            assertEquals(e.path("maxBytes").asInt(), q.maxBytes(), name);
            assertEquals(e.path("maxPages").asInt(), q.maxPages(), name);
            assertEquals(e.path("maxHops").asInt(), q.maxHops(), name);
            assertEquals(e.path("requestDigest").asText(), q.requestDigest(), name);
            assertEquals(0, q.rawDispatches(), name);
            assertEquals(0, q.mutations(), name);
        }
    }

    private static String textOrNull(JsonNode node, String field) {
        return node.has(field) && !node.get(field).isNull() ? node.get(field).asText() : null;
    }

    @Test void aliasesAndFlagOrderNormalizeToSameDigest() {
        SlashInquiryCompiler compiler = new SlashInquiryCompiler();
        Inquiry a = compiler.compile("/nexus specification --peer titanium --key GS-05");
        Inquiry b = compiler.compile("/nexus spec -k GS-05 -p titanium");
        assertEquals(a.inquiryId(), b.inquiryId());
        assertEquals(a.requestDigest(), b.requestDigest());
        assertEquals(a.projection(), b.projection());

        Inquiry d1 = compiler.compile("/nexus decision --peer titanium --subject GS-05 --key R-1");
        Inquiry d2 = compiler.compile("/nexus decisions -p titanium --key R-1 --subject GS-05");
        assertEquals("decision.read", d1.contract());
        assertEquals(d1.inquiryId(), d2.inquiryId());
        assertEquals(List.of("id", "title"), d1.projection());
        assertEquals(Map.of("key", "R-1", "subject", "GS-05"), d1.args());

        Inquiry c1 = compiler.compile("/nexus capability --peer titanium --namespace gestalt");
        Inquiry c2 = compiler.compile("/nexus capabilities -p titanium --namespace gestalt");
        assertEquals("capability.read", c1.contract());
        assertEquals(c1.inquiryId(), c2.inquiryId());
        assertEquals(List.of("namespace"), c1.projection());
    }

    @Test void honorsOptionsLimitsAndExpiryFormatting() {
        SlashInquiryCompiler compiler = new SlashInquiryCompiler();
        Inquiry capped = compiler.compile("/nexus specification --peer titanium --key GS-05",
                new CompileOptions("audit", "policy-v2", "2027-01-01T18:00:00Z",
                        0, 999999, 20, 2, List.of("title", "key"), null));
        assertEquals(262144, capped.maxBytes());
        assertEquals(20, capped.maxPages());
        assertEquals(2, capped.maxHops());
        assertEquals("audit", capped.intendedAudience());
        assertEquals("policy-v2", capped.policyVersion());
        assertEquals("2027-01-01T18:00:00.000Z", capped.expiresAt());
        assertEquals(List.of("key", "title"), capped.projection());

        Inquiry differentAudience = compiler.compile("/nexus specification --peer titanium --key GS-05",
                new CompileOptions("other", null, "2027-01-01T18:00:00Z", null, null, null, null, null, null));
        assertNotEquals(capped.requestDigest(), differentAudience.requestDigest());

        assertRejected("INVALID_TIMESTAMP", () -> compiler.compile("/nexus specification --peer titanium --key GS-05",
                new CompileOptions(null, null, "not-a-timestamp", null, null, null, null, null, null)));
        assertRejected("BUDGET_EXCEEDED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05",
                new CompileOptions(null, null, null, null, null, 21, null, null, null)));
        assertRejected("HOP_LIMIT_EXCEEDED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05",
                new CompileOptions(null, null, null, null, null, null, 3, null, null)));
    }

    @Test void legacyPeerOverloadOnlyFallsBackWhenNoPeerFlag() {
        SlashInquiryCompiler compiler = new SlashInquiryCompiler();
        assertEquals("iridium", compiler.compile("/nexus specification --key GS-05", "iridium").expectedRespondent());
        assertEquals("titanium", compiler.compile("/nexus specification --peer titanium --key GS-05", "iridium").expectedRespondent());
    }

    @Test void rejectsUndeclaredMutatingMalformedAndDuplicateInputs() {
        SlashInquiryCompiler compiler = new SlashInquiryCompiler();
        assertRejected("INVALID_PREFIX", () -> compiler.compile("specification --peer titanium --key GS-05"));
        assertRejected("EMBEDDED_COMMAND_REJECTED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05; reboot"));
        assertRejected("EMBEDDED_COMMAND_REJECTED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 && true"));
        assertRejected("EMBEDDED_COMMAND_REJECTED", () -> compiler.compile("/nexus specification --peer titanium --key `id`"));
        assertRejected("MUTATION_OR_EXEC_FORBIDDEN", () -> compiler.compile("/nexus command_execute --peer titanium --key GS-05"));
        assertRejected("MUTATION_OR_EXEC_FORBIDDEN", () -> compiler.compile("/nexus delete --peer titanium --key GS-05"));
        assertRejected("UNDECLARED_OPERATION", () -> compiler.compile("/nexus frobnicate --peer titanium --key GS-05"));
        assertRejected("UNTYPED_ARGUMENT", () -> compiler.compile("/nexus specification titanium GS-05"));
        assertRejected("MISSING_FLAG_VALUE", () -> compiler.compile("/nexus specification --peer titanium --key"));
        assertRejected("MISSING_FLAG_VALUE", () -> compiler.compile("/nexus specification --peer titanium --key --revision 1.0"));
        assertRejected("UNDECLARED_ARGUMENT", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 --bogus x"));
        assertRejected("INVALID_ARGUMENT_VALUE", () -> compiler.compile("/nexus specification --peer titanium --key bad@key"));
        assertRejected("MISSING_PEER", () -> compiler.compile("/nexus specification --key GS-05"));
        assertRejected("MISSING_KEY", () -> compiler.compile("/nexus specification --peer titanium"));
        assertRejected("BUDGET_EXCEEDED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 --max-pages 99"));
        assertRejected("BUDGET_EXCEEDED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 --max-pages 0"));
        assertRejected("HOP_LIMIT_EXCEEDED", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 --max-hops 5"));
        assertRejected("DUPLICATE_ARGUMENT", () -> compiler.compile("/nexus specification --peer titanium --peer iridium --key GS-05"));
        assertRejected("DUPLICATE_ARGUMENT", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 -k GS-05"));
        assertRejected("DUPLICATE_ARGUMENT", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 --max-pages 2 --max-pages 3"));
        assertRejected("DUPLICATE_ARGUMENT", () -> compiler.compile("/nexus specification --peer titanium --key GS-05 --as-of 2026-12-31T00:00:00Z --as-of 2027-01-01T00:00:00Z"));
    }

    private static void assertRejected(String code, org.junit.jupiter.api.function.Executable call) {
        CorrespondenceService.Rejected ex = assertThrows(CorrespondenceService.Rejected.class, call);
        assertEquals(code, ex.getMessage());
    }
}
