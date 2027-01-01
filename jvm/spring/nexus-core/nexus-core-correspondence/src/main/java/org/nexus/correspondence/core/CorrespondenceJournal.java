package org.nexus.correspondence.core;

import com.fasterxml.jackson.core.JsonParser;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectReader;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.SQLException;
import java.util.*;

import static org.nexus.correspondence.core.CanonicalJson.MAPPER;

/** A single transaction's state. Append only changed items, never a copy of the entire installation. */
final class CorrespondenceJournal {
    private static final List<String> BUCKETS = List.of("messages", "packages", "packageRequests",
            "packageConflicts", "collisions", "findings");
    private static final ObjectReader READER = MAPPER.reader()
            .with(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
            .with(JsonParser.Feature.STRICT_DUPLICATE_DETECTION);
    private record Item(String bucket, String key) {}
    private final Connection db;
    private final Map<Item, JsonNode> prior = new LinkedHashMap<>();
    private String bootstrap;
    private String pending;

    CorrespondenceJournal(Connection db) throws SQLException, IOException {
        this.db = db;
        try (var query = db.prepareStatement("""
                SELECT DISTINCT ON (bucket,item_key) bucket,item_key,payload
                FROM correspondence.jvm_state ORDER BY bucket,item_key,id DESC
                """); var rows = query.executeQuery()) {
            while (rows.next()) {
                String bucket = rows.getString(1);
                JsonNode payload = READER.readTree(rows.getString(3));
                if ("bootstrap".equals(bucket)) {
                    bootstrap = field(payload, "source");
                } else {
                    prior.put(new Item(bucket, rows.getString(2)), payload);
                }
            }
        }
    }

    void initialize(Path legacyFile, Path importFile, boolean empty) throws Exception {
        if (importFile != null && empty) throw new IllegalArgumentException("conflicting bootstrap options");
        if (bootstrap != null) {
            if (importFile != null && !bootstrap.equals(CanonicalJson.sha256(Files.readString(importFile)))) {
                throw new IllegalStateException("refusing a different import into an initialized journal");
            }
            return;
        }
        if (!prior.isEmpty() || (importFile == null && !empty)) {
            throw new IllegalStateException("require explicit correspondence initialization");
        }
        try (var query = db.prepareStatement("SELECT 1 FROM correspondence.messages LIMIT 1");
             var rows = query.executeQuery()) {
            if (rows.next()) throw new IllegalStateException("unmanaged correspondence messages present");
        }
        if (!Files.notExists(legacyFile) && (empty || !Files.isSameFile(legacyFile, importFile))) {
            throw new IllegalStateException("legacy file present, import it before cutover");
        }
        bootstrap = "empty";
        if (importFile != null) {
            String raw = Files.readString(importFile);
            var imported = READER.readTree(raw);
            ObjectNode state = emptyState();
            if (imported.isArray()) state.set("messages", imported);
            else {
                if (!imported.isObject() || imported.size() != BUCKETS.size()) {
                    throw new IllegalArgumentException("incomplete correspondence file");
                }
                state = (ObjectNode) imported;
            }
            // Fail before committing on invalid envelope, receipt, or non-message state.
            new CorrespondenceService().restore(state);
            append(index(state));
            bootstrap = CanonicalJson.sha256(raw);
        }
        insert(new Item("bootstrap", "v1"), MAPPER.createObjectNode().put("source", bootstrap));
    }

    CorrespondenceService kernel() {
        if (bootstrap == null) throw new IllegalStateException("missing correspondence bootstrap marker");
        ObjectNode state = emptyState();
        prior.forEach((item, value) -> state.withArray(item.bucket()).add(value));
        var kernel = new CorrespondenceService("titanium", 256 * 1024, value -> pending = value);
        kernel.restore(state);
        return kernel;
    }

    private static ObjectNode emptyState() {
        ObjectNode state = MAPPER.createObjectNode();
        BUCKETS.forEach(state::putArray);
        return state;
    }

    static String field(JsonNode object, String name) {
        String value = object.path(name).textValue();
        if (value == null || value.isBlank()) throw new IllegalArgumentException("missing " + name);
        return value;
    }

    private static Map<Item, JsonNode> index(JsonNode state) {
        Map<Item, JsonNode> items = new LinkedHashMap<>();
        for (String bucket : BUCKETS) {
            JsonNode entries = state.path(bucket);
            if (!entries.isArray()) throw new IllegalArgumentException("missing " + bucket);
            int position = 0;
            for (var entry : entries) {
                String key = switch (bucket) {
                    case "messages" -> field(entry, "key");
                    case "packages", "packageRequests" -> field(entry,"sourceInstance") + "/" + field(entry,"packageId");
                    case "findings" -> field(entry, "findingKey");
                    default -> String.format(Locale.ROOT, "%010d", position++);
                };
                if (!entry.isObject() || items.put(new Item(bucket, key), entry) != null) {
                    throw new IllegalArgumentException("invalid or duplicate " + bucket + " item");
                }
            }
        }
        return items;
    }

    void flush() throws SQLException, IOException {
        if (pending != null) append(index(READER.readTree(pending)));
    }

    private void append(Map<Item, JsonNode> next) throws SQLException {
        if (!next.keySet().containsAll(prior.keySet())) throw new IllegalStateException("mutation dropped state");
        var ledger = new IntakeLedger(db);
        for (var row : next.entrySet()) {
            Item item = row.getKey();
            JsonNode value = row.getValue();
            JsonNode old = prior.get(item);
            if (value.equals(old)) continue;
            if ("messages".equals(item.bucket())) ledger.message(value, old);
            if ("collisions".equals(item.bucket())) {
                ledger.collision(value, next.get(new Item("messages", field(value, "key"))));
            }
            insert(item, value);
        }
        prior.putAll(next);
    }

    private void insert(Item item, JsonNode value) throws SQLException {
        try (var stmt = db.prepareStatement(
                "INSERT INTO correspondence.jvm_state (bucket,item_key,payload) VALUES (?,?,?::json)")) {
            stmt.setString(1, item.bucket());
            stmt.setString(2, item.key());
            stmt.setString(3, value.toString());
            stmt.executeUpdate();
        }
    }
}
