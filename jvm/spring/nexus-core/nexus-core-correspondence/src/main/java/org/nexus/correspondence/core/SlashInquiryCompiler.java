package org.nexus.correspondence.core;

import org.nexus.correspondence.model.CorrespondenceModels.Inquiry;
import java.math.BigDecimal;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.*;

/** NC-05 parser/compiler. Only the declared, typed read grammar can be emitted. */
public final class SlashInquiryCompiler {
    private static final Set<String> MUTATING_OR_FORBIDDEN_VERBS = Set.of(
            "delete", "drop", "update", "mutate", "exec", "execute", "command_execute",
            "restart", "dispatch", "commission", "grant", "shell", "sql");

    private static final Map<String, String> OPERATION_ALIASES = Map.of(
            "specification", "specification.read",
            "spec", "specification.read",
            "decision", "decision.read",
            "decisions", "decision.read",
            "capability", "capability.read",
            "capabilities", "capability.read");

    private static final Map<String, Set<String>> ALLOWED_ARGS_BY_CONTRACT = Map.of(
            "specification.read", Set.of("key", "revision"),
            "decision.read", Set.of("key", "subject"),
            "capability.read", Set.of("namespace"));

    private static final String POLICY_VERSION = "policy-v1";
    private static final String SCHEMA_VERSION = "1.0";
    private static final int DEFAULT_MAX_BYTES = 65536;
    private static final int MAX_BYTES_CAP = 262144;
    private static final int DEFAULT_MAX_PAGES = 5;
    private static final int DEFAULT_MAX_HOPS = 1;
    private static final int DEFAULT_TTL_SECONDS = 300;
    private static final DateTimeFormatter ISO_MILLIS = DateTimeFormatter
            .ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'")
            .withZone(ZoneOffset.UTC);

    private final Map<String, Set<Integer>> acceptedPages = new HashMap<>();

    /** Optional compiler inputs matching the peer 1.0 HTTP contract. */
    public record CompileOptions(String audience, String policyVersion, String nowIso,
                                 Integer ttlSeconds, Integer maxBytes, Integer maxPages, Integer maxHops,
                                 List<String> projection, String legacyPeer) {}

    public Inquiry compile(String input) {
        return compile(input, new CompileOptions(null, null, null, null, null, null, null, null, null));
    }

    /** Legacy Java overload: the peer fallback is used only when the input has no --peer/-p flag. */
    public Inquiry compile(String input, String legacyPeer) {
        return compile(input, new CompileOptions(null, null, null, null, null, null, null, null, legacyPeer));
    }

    public Inquiry compile(String input, String audience, String policyVersion, String nowIso) {
        return compile(input, new CompileOptions(audience, policyVersion, nowIso, null, null, null, null, null, null));
    }

    public Inquiry compile(String input, CompileOptions options) {
        CompileOptions opts = options == null
                ? new CompileOptions(null, null, null, null, null, null, null, null, null)
                : options;
        String raw = input == null ? "" : input.trim();
        if (!raw.startsWith("/nexus ")) {
            throw new CorrespondenceService.Rejected("INVALID_PREFIX");
        }
        if (hasForbiddenShellSyntax(raw)) {
            throw new CorrespondenceService.Rejected("EMBEDDED_COMMAND_REJECTED");
        }

        String[] tokens = raw.split("\\s+");
        String verb = tokens.length > 1 ? tokens[1].toLowerCase(Locale.ROOT) : "";
        if (MUTATING_OR_FORBIDDEN_VERBS.contains(verb)) {
            throw new CorrespondenceService.Rejected("MUTATION_OR_EXEC_FORBIDDEN");
        }
        String contract = OPERATION_ALIASES.get(verb);
        if (contract == null) {
            throw new CorrespondenceService.Rejected("UNDECLARED_OPERATION");
        }

        String peer = "";
        String asOf = null;
        int maxPages = resolveBoundedInt(opts.maxPages(), DEFAULT_MAX_PAGES, 1, 20, "BUDGET_EXCEEDED");
        int maxHops = resolveBoundedInt(opts.maxHops(), DEFAULT_MAX_HOPS, 1, 2, "HOP_LIMIT_EXCEEDED");
        Map<String, Object> args = new LinkedHashMap<>();
        Set<String> allowedArgs = ALLOWED_ARGS_BY_CONTRACT.get(contract);
        Set<String> seen = new HashSet<>();

        for (int i = 2; i < tokens.length; i++) {
            String flag = tokens[i];
            String val = i + 1 < tokens.length ? tokens[i + 1] : null;
            if (!flag.startsWith("-")) {
                throw new CorrespondenceService.Rejected("UNTYPED_ARGUMENT");
            }
            if (val == null || val.startsWith("-")) {
                throw new CorrespondenceService.Rejected("MISSING_FLAG_VALUE");
            }
            i++;

            if (flag.equals("--peer") || flag.equals("-p")) {
                requireUnique(seen, "peer");
                peer = val;
            } else if (flag.equals("--as-of")) {
                requireUnique(seen, "as-of");
                asOf = val;
            } else if (flag.equals("--max-pages")) {
                requireUnique(seen, "max-pages");
                maxPages = parseBoundedInt(val, "BUDGET_EXCEEDED");
            } else if (flag.equals("--max-hops")) {
                requireUnique(seen, "max-hops");
                maxHops = parseBoundedInt(val, "HOP_LIMIT_EXCEEDED");
            } else {
                String argName = flag.equals("-k") ? "key"
                        : (flag.startsWith("--") ? flag.substring(2) : flag);
                if (!allowedArgs.contains(argName)) {
                    throw new CorrespondenceService.Rejected("UNDECLARED_ARGUMENT");
                }
                requireUnique(seen, "arg:" + argName);
                if (!val.matches("[A-Za-z0-9._:-]{1,128}")) {
                    throw new CorrespondenceService.Rejected("INVALID_ARGUMENT_VALUE");
                }
                args.put(argName, val);
            }
        }

        if (peer.isEmpty() && opts.legacyPeer() != null && !opts.legacyPeer().isEmpty()) {
            peer = opts.legacyPeer();
        }
        if (peer.isEmpty()) {
            throw new CorrespondenceService.Rejected("MISSING_PEER");
        }
        if (contract.equals("specification.read") && !args.containsKey("key")) {
            throw new CorrespondenceService.Rejected("MISSING_KEY");
        }

        Instant now = resolveNow(opts.nowIso());
        int ttlSeconds = opts.ttlSeconds() == null ? DEFAULT_TTL_SECONDS : opts.ttlSeconds();
        String expiresAt = ISO_MILLIS.format(now.plusSeconds(ttlSeconds));
        String policyVersion = opts.policyVersion() == null ? POLICY_VERSION : opts.policyVersion();
        String audience = opts.audience() == null ? peer : opts.audience();
        int maxBytes = Math.min(opts.maxBytes() == null ? DEFAULT_MAX_BYTES : opts.maxBytes(), MAX_BYTES_CAP);

        List<String> projection = new ArrayList<>();
        if (opts.projection() == null) {
            projection.addAll(defaultProjection(contract));
        } else {
            projection.addAll(opts.projection());
        }
        Collections.sort(projection);

        Map<String, Object> digestTimeFrame = new LinkedHashMap<>();
        digestTimeFrame.put("asOf", asOf);
        Map<String, Object> digestPayload = new LinkedHashMap<>();
        digestPayload.put("expectedRespondent", peer);
        digestPayload.put("intendedAudience", audience);
        digestPayload.put("contract", contract);
        digestPayload.put("schemaVersion", SCHEMA_VERSION);
        digestPayload.put("args", args);
        digestPayload.put("projection", projection);
        digestPayload.put("timeFrame", digestTimeFrame);
        digestPayload.put("policyVersion", policyVersion);
        digestPayload.put("maxBytes", maxBytes);
        digestPayload.put("maxPages", maxPages);
        digestPayload.put("maxHops", maxHops);
        String digest = CanonicalJson.sha256(digestPayload);
        String inquiryId = "inq-" + digest.substring(0, 16);

        Map<String, Object> timeFrame = asOf == null ? Map.of() : Map.of("asOf", asOf);
        return new Inquiry(inquiryId, peer, audience, contract, SCHEMA_VERSION, args, projection,
                timeFrame, policyVersion, expiresAt, maxBytes, maxPages, maxHops, digest, 0, 0);
    }

    private static List<String> defaultProjection(String contract) {
        return switch (contract) {
            case "specification.read" -> List.of("key", "revision", "sha256", "title");
            case "decision.read" -> List.of("id", "title");
            case "capability.read" -> List.of("namespace");
            default -> List.of();
        };
    }

    private static boolean hasForbiddenShellSyntax(String raw) {
        for (int i = 0; i < raw.length(); i++) {
            char ch = raw.charAt(i);
            if (ch == ';' || ch == '&' || ch == '|' || ch == '`' || ch == '$'
                    || ch == '<' || ch == '>' || ch == '\\' || ch == '\n' || ch == '\r') {
                return true;
            }
        }
        return false;
    }

    private static void requireUnique(Set<String> seen, String key) {
        if (!seen.add(key)) {
            throw new CorrespondenceService.Rejected("DUPLICATE_ARGUMENT");
        }
    }

    private static int resolveBoundedInt(Integer value, int fallback, int min, int max, String code) {
        if (value == null) {
            return fallback;
        }
        if (value < min || value > max) {
            throw new CorrespondenceService.Rejected(code);
        }
        return value;
    }

    private static int parseBoundedInt(String val, String code) {
        final int n;
        try {
            n = new BigDecimal(val).intValueExact();
        } catch (NumberFormatException | ArithmeticException ex) {
            throw new CorrespondenceService.Rejected(code);
        }
        if (code.equals("BUDGET_EXCEEDED") && (n < 1 || n > 20)) {
            throw new CorrespondenceService.Rejected(code);
        }
        if (code.equals("HOP_LIMIT_EXCEEDED") && (n < 1 || n > 2)) {
            throw new CorrespondenceService.Rejected(code);
        }
        return n;
    }

    private static Instant resolveNow(String nowIso) {
        if (nowIso == null) {
            return Instant.now();
        }
        try {
            return Instant.parse(nowIso);
        } catch (Exception ex) {
            try {
                return OffsetDateTime.parse(nowIso).toInstant();
            } catch (Exception ex2) {
                throw new CorrespondenceService.Rejected("INVALID_TIMESTAMP");
            }
        }
    }

    public Map<String, Object> validateReply(Inquiry inquiry, Map<String, Object> reply, String principal, Instant now) {
        if (inquiry == null || reply == null
                || !Objects.equals(principal, inquiry.expectedRespondent())
                || !Objects.equals(reply.get("inquiryId"), inquiry.inquiryId())
                || !Objects.equals(reply.get("requestDigest"), inquiry.requestDigest())) {
            throw new CorrespondenceService.Rejected("INQUIRY_REPLY_REJECTED");
        }
        if (inquiry.expiresAt() != null && !inquiry.expiresAt().isEmpty()) {
            Instant expiresAt;
            try {
                expiresAt = Instant.parse(inquiry.expiresAt());
            } catch (Exception ex) {
                throw new CorrespondenceService.Rejected("INQUIRY_REPLY_REJECTED");
            }
            if ((now == null ? Instant.now() : now).isAfter(expiresAt)) {
                throw new CorrespondenceService.Rejected("INQUIRY_EXPIRED");
            }
        }
        if (inquiry.maxBytes() > 0
                && CanonicalJson.text(reply).getBytes(java.nio.charset.StandardCharsets.UTF_8).length > inquiry.maxBytes()) {
            throw new CorrespondenceService.Rejected("INQUIRY_REPLY_TOO_LARGE");
        }
        if (!reply.containsKey("contract") || !Objects.equals(reply.get("contract"), inquiry.contract())
                || !reply.containsKey("schemaVersion") || !Objects.equals(reply.get("schemaVersion"), inquiry.schemaVersion())
                || !reply.containsKey("page") || !(reply.get("page") instanceof Number)
                || !reply.containsKey("totalPages") || !(reply.get("totalPages") instanceof Number)
                || !reply.containsKey("items") || !(reply.get("items") instanceof List<?>)) {
            throw new CorrespondenceService.Rejected("INQUIRY_REPLY_SCHEMA_INVALID");
        }
        int page = ((Number) reply.get("page")).intValue();
        int total = ((Number) reply.get("totalPages")).intValue();
        if (page < 1 || total < 1 || page > total || page > inquiry.maxPages() || total > inquiry.maxPages()) {
            throw new CorrespondenceService.Rejected("INQUIRY_PAGE_LIMIT_EXCEEDED");
        }
        Object hops = reply.get("hopsUsed");
        if (hops instanceof Number n && n.intValue() > inquiry.maxHops()) {
            throw new CorrespondenceService.Rejected("INQUIRY_HOP_LIMIT_EXCEEDED");
        }
        Object incomplete = reply.get("incomplete");
        if (Boolean.TRUE.equals(incomplete) && !reply.containsKey("unaccountedPages")) {
            throw new CorrespondenceService.Rejected("INQUIRY_INCOMPLETE_PAGES");
        }
        if (Boolean.TRUE.equals(incomplete)
                && ((Number) reply.getOrDefault("unaccountedPages", 0)).intValue() <= 0) {
            throw new CorrespondenceService.Rejected("INQUIRY_INCOMPLETE_PAGES");
        }
        Object mutations = reply.get("mutations");
        if (mutations instanceof Number n && n.intValue() != 0) {
            throw new CorrespondenceService.Rejected("INQUIRY_MUTATION_REJECTED");
        }
        String pageKey = inquiry.inquiryId();
        synchronized (acceptedPages) {
            var pages = acceptedPages.computeIfAbsent(pageKey, k -> new HashSet<>());
            if (!pages.add(page)) {
                throw new CorrespondenceService.Rejected("INQUIRY_DUPLICATE_PAGE");
            }
        }
        return Map.copyOf(reply);
    }
}
