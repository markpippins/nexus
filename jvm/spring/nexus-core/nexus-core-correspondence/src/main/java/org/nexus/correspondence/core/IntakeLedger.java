package org.nexus.correspondence.core;

import com.fasterxml.jackson.databind.JsonNode;
import org.nexus.correspondence.model.CorrespondenceModels.Envelope;
import java.sql.Connection;
import java.sql.SQLException;
import java.time.Instant;
import java.util.HashSet;
import java.util.UUID;

import static org.nexus.correspondence.core.CorrespondenceJournal.field;

/** Project the kernel's intake into immutable V250 rows in the journal transaction. */
final class IntakeLedger {
    private final Connection db;

    IntakeLedger(Connection db) { this.db = db; }

    void message(JsonNode item, JsonNode old) throws SQLException {
        JsonNode receipt = item.path("receipt");
        UUID id = UUID.fromString(field(receipt, "correspondenceId"));
        if (old == null) {
            original(item, receipt, id);
        } else if (!old.path("receipt").path("correspondenceId").equals(receipt.path("correspondenceId"))) {
            throw new IllegalStateException("message identity changed");
        }
        var seen = new HashSet<String>();
        if (!item.path("attempts").isArray()) throw new IllegalArgumentException("missing delivery history");
        for (var attempt : item.path("attempts")) {
            String adapter = attempt.textValue();
            if (adapter == null || !seen.add(adapter)) throw new IllegalArgumentException("invalid adapter");
            if (old != null && old.path("attempts").size() >= seen.size()) continue;
            write("""
                    INSERT INTO correspondence.delivery_attempts
                    (message_id,adapter,attempt_number,attempt_id,caller_origin,outcome)
                    VALUES (?,?,?,?,?,?)
                    """, id, adapter, seen.size(), id + ":" + adapter, field(receipt, "originId"),
                    seen.size() == 1 ? "accepted" : "replayed");
        }
        if (seen.isEmpty() || seen.size() != receipt.path("deliveryCount").asInt()) {
            throw new IllegalArgumentException("invalid delivery count");
        }
    }

    private void original(JsonNode item, JsonNode receipt, UUID id) throws SQLException {
        var envelope = CanonicalJson.MAPPER.convertValue(item.path("envelope"), Envelope.class);
        String digest = field(item,"digest");
        String raw = field(item,"rawDigest");
        if (!field(item,"key").equals(envelope.originId() + "/" + envelope.messageId())
                || !"titanium".equals(envelope.targetInstance())
                || !field(receipt,"originId").equals(envelope.originId())
                || !field(receipt,"messageId").equals(envelope.messageId())
                || !field(receipt,"contentDigest").equals(digest)
                || !field(receipt,"rawDigest").equals(raw)
                || !CanonicalJson.sha256(envelope).equals(raw)
                || !receipt.path("receiptOnly").asBoolean()) {
            throw new IllegalArgumentException("inconsistent receipt");
        }
        JsonNode timestamp = receipt.path("recordedAt");
        Instant at = timestamp.isObject()
                ? Instant.ofEpochSecond(timestamp.required("epochSecond").longValue(),timestamp.required("nano").intValue())
                : Instant.parse(timestamp.asText());
        write("""
                INSERT INTO correspondence.messages
                (id,origin_id,message_id,envelope_version,target_instance,sent_at,kind,classification,
                 canonicalization_version,canonical_digest,raw_digest,body,state,recorded_at)
                VALUES (?,?,?,?,?,?::timestamptz,?,?,?,?,?,?::jsonb,?,?::timestamptz)
                """, id, envelope.originId(), envelope.messageId(), envelope.envelopeVersion(),
                envelope.targetInstance(), envelope.sentAt(), envelope.kind().name(), envelope.classification(),
                CanonicalJson.VERSION, digest, raw, item.path("envelope").required("body").toString(),
                field(receipt,"state"), at.toString());
        write("""
                INSERT INTO correspondence.receipts
                (receipt_id,message_id,origin_id,external_message_id,canonical_digest,raw_digest,
                 state,replayed,delivery_count,lineage_chain,recorded_at)
                VALUES (?,?,?,?,?,?,?,?,?,?::jsonb,?::timestamptz)
                """, field(receipt,"receiptId"), id, envelope.originId(), envelope.messageId(), digest, raw,
                field(receipt,"state"), receipt.required("replayed").asBoolean(),
                receipt.required("deliveryCount").asInt(), receipt.required("lineageChain").toString(), at.toString());
    }

    void collision(JsonNode row, JsonNode original) throws SQLException {
        if (original == null) throw new IllegalArgumentException("missing original message");
        // Old files did not record the adapter. Retain these rows in the journal without inventing one.
        if (!row.hasNonNull("adapter")) return;
        var receipt = original.required("receipt");
        write("""
                INSERT INTO correspondence.collision_quarantine
                (origin_id,external_message_id,existing_message_id,existing_canonical_digest,existing_raw_digest,
                 incoming_canonical_digest,incoming_raw_digest,adapter,incoming_body)
                VALUES (?,?,?::uuid,?,?,?,?,?,?::jsonb)
                ON CONFLICT (origin_id,external_message_id,incoming_canonical_digest,incoming_raw_digest) DO NOTHING
                """, field(receipt,"originId"), field(receipt,"messageId"), field(receipt,"correspondenceId"),
                field(row,"existingDigest"), field(row,"existingRawDigest"), field(row,"incomingDigest"),
                field(row,"incomingRawDigest"), field(row,"adapter"), row.required("incomingBody").toString());
    }

    private void write(String sql, Object... args) throws SQLException {
        try (var stmt = db.prepareStatement(sql)) {
            for (int i = 0; i < args.length; i++) stmt.setObject(i + 1, args[i]);
            stmt.executeUpdate();
        }
    }
}
