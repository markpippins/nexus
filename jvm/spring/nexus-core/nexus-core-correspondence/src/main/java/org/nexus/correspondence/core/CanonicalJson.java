package org.nexus.correspondence.core;

import com.fasterxml.jackson.core.JsonGenerator;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.MapperFeature;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HexFormat;
import java.util.Iterator;
import java.util.Map;

/** c14n-v1: compact UTF-8 JSON, recursively sorted object keys, ordered arrays. */
public final class CanonicalJson {
    public static final String VERSION = "c14n-v1";
    public static final ObjectMapper MAPPER = new ObjectMapper()
            .configure(JsonGenerator.Feature.WRITE_BIGDECIMAL_AS_PLAIN, true)
            .configure(MapperFeature.REQUIRE_HANDLERS_FOR_JAVA8_TIMES, false);
    private CanonicalJson() {}
    public static JsonNode tree(Object value) { return MAPPER.valueToTree(value); }
    public static String text(Object value) { return text(tree(value)); }
    public static String text(JsonNode node) {
        if (node == null || node.isNull()) return "null";
        if (node.isObject()) {
            var keys = new ArrayList<String>(); node.fieldNames().forEachRemaining(keys::add); Collections.sort(keys);
            var b = new StringBuilder("{"); boolean first = true;
            for (String k : keys) { if (!first) b.append(','); first = false; b.append(MAPPER.valueToTree(k).toString()).append(':').append(text(node.get(k))); }
            return b.append('}').toString();
        }
        if (node.isArray()) { var b = new StringBuilder("["); for (int i=0;i<node.size();i++) { if(i>0)b.append(','); b.append(text(node.get(i))); } return b.append(']').toString(); }
        if (node.isNumber() && node.isFloatingPointNumber() && !Double.isFinite(node.doubleValue())) throw new IllegalArgumentException("non-finite number");
        return node.toString();
    }
    public static String sha256(Object value) { return sha256(text(value)); }
    public static String sha256(String canonical) { try { return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(canonical.getBytes(StandardCharsets.UTF_8))); } catch (Exception e) { throw new IllegalStateException(e); } }
    public static String prefixed(Object value) { return "sha256:" + sha256(value); }
}
