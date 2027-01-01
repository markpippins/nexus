package org.nexus.correspondence.core;

import org.nexus.correspondence.model.CorrespondenceModels.*;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import com.fasterxml.jackson.core.type.TypeReference;
import java.time.Instant;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;

/** Pure local correspondence kernel. It stores receipts only; it never dispatches work or grants authority. */
public class CorrespondenceService {
    public static final String GS05_RULING = "62478d1e-2d49-4a70-98d1-88409d477216";
    private final String localInstance;
    private final int maxBodyBytes;
    private final Path persistPath;
    private final StoragePort storage;
    private final Map<String, EnvelopeEntry> messages = new ConcurrentHashMap<>();
    private final Map<String, Receipt> receipts = new ConcurrentHashMap<>();
    private final List<Collision> collisions = Collections.synchronizedList(new ArrayList<>());
    private final Map<String, PackageReceipt> packages = new ConcurrentHashMap<>();
    private final Map<String, PackageRequest> packageRequests = new ConcurrentHashMap<>();
    private final List<PackageConflict> packageConflicts = Collections.synchronizedList(new ArrayList<>());
    private final Map<String, Finding> findings = new ConcurrentHashMap<>();
    private record EnvelopeEntry(Envelope envelope, String digest, String rawDigest, Receipt receipt, Set<String> attempts) {}
    private record Persisted(String key, Envelope envelope, String digest, String rawDigest, Receipt receipt, List<String> attempts) {}
    private record Collision(String key, String existingDigest, String existingRawDigest, String incomingDigest, String incomingRawDigest, Map<String,Object> incomingBody, String adapter) {}
    public record PackageConflict(String key, String existingDigest, String incomingDigest, PackageRequest incoming, PackageReceipt priorReceipt) {}
    @FunctionalInterface public interface StoragePort { void persist(String serialized); }

    public CorrespondenceService() { this("titanium", 256 * 1024, (Path)null); }
    public CorrespondenceService(String localInstance, int maxBodyBytes) { this(localInstance, maxBodyBytes, (Path)null); }
    public CorrespondenceService(String localInstance, int maxBodyBytes, Path persistPath) {
        this(localInstance, maxBodyBytes, persistPath, persistPath == null ? null : serialized -> {
            try {
                if (persistPath.getParent()!=null) Files.createDirectories(persistPath.getParent());
                Path tmp=persistPath.resolveSibling(persistPath.getFileName()+".tmp");
                Files.writeString(tmp, serialized);
                Files.move(tmp,persistPath,StandardCopyOption.REPLACE_EXISTING,StandardCopyOption.ATOMIC_MOVE);
            } catch(Exception ex) { throw new IllegalStateException("correspondence durability failure",ex); }
        });
    }
    public CorrespondenceService(String localInstance, int maxBodyBytes, StoragePort storage) {
        this(localInstance, maxBodyBytes, null, storage);
    }
    private CorrespondenceService(String localInstance, int maxBodyBytes, Path persistPath, StoragePort storage) {
        this.localInstance=Objects.requireNonNull(localInstance); this.maxBodyBytes=maxBodyBytes; this.persistPath=persistPath; this.storage=storage; load();
    }

    public synchronized Receipt intake(Envelope e, String caller, String adapter) {
        if (e == null || caller == null || !caller.equals(e.originId()) || !localInstance.equals(e.targetInstance())) throw new Rejected("INVALID_ORIGIN_OR_TARGET");
        if (blank(e.envelopeVersion()) || blank(e.messageId()) || blank(e.originId()) || e.body() == null || e.kind() == null || e.sentAt() == null) throw new Rejected("MALFORMED_ENVELOPE");
        try { Instant.parse(e.sentAt()); } catch (Exception ex) { throw new Rejected("MALFORMED_ENVELOPE"); }
        if (e.messageId().contains("nats") || e.targetInstance().contains("workflow") || e.body().containsKey("natsSubject") || e.body().containsKey("workflowTarget")) throw new Rejected("FORBIDDEN_ROUTING_FIELD");
        String raw = CanonicalJson.sha256(e); if (CanonicalJson.text(e).getBytes(java.nio.charset.StandardCharsets.UTF_8).length > maxBodyBytes) throw new Rejected("PAYLOAD_TOO_LARGE");
        var semantic = new LinkedHashMap<String,Object>(); semantic.put("envelopeVersion",e.envelopeVersion()); semantic.put("originId",e.originId().trim()); semantic.put("messageId",e.messageId().trim()); semantic.put("targetInstance",e.targetInstance()); semantic.put("sentAt",e.sentAt()); semantic.put("kind",e.kind()); semantic.put("quotesMessageId",e.quotesMessageId()); semantic.put("supersedesMessageId",e.supersedesMessageId()); semantic.put("retractsMessageId",e.retractsMessageId()); semantic.put("body",e.body());
        String canonical = CanonicalJson.sha256(semantic);
        String key = e.originId()+"/"+e.messageId(); EnvelopeEntry old = messages.get(key);
            if (old != null) {
            if (!old.digest().equals(canonical) || !old.rawDigest().equals(raw)) { collisions.add(new Collision(key,old.digest(),old.rawDigest(),canonical,raw,e.body(),adapter)); persistAll(); throw new Rejected("COLLISION_QUARANTINED"); }
            Set<String> attempts = new LinkedHashSet<>(old.attempts()); attempts.add(adapter);
            Receipt r = new Receipt(old.receipt().correspondenceId(), old.receipt().receiptId(), e.originId(), e.messageId(), canonical, raw, State.replayed, true, true, attempts.size(), old.receipt().lineageChain(), old.receipt().recordedAt());
            persistCandidate(key, new EnvelopeEntry(e, canonical, raw, r, attempts)); messages.put(key, new EnvelopeEntry(e, canonical, raw, r, attempts)); receipts.put(r.receiptId(), r); persistAll(); return r;
        }
        Lineage lineage = lineage(e);
        Receipt r = new Receipt(UUID.randomUUID().toString(), "rcpt-"+CanonicalJson.sha256(key+canonical).substring(0,16), e.originId(), e.messageId(), canonical, raw, lineage.state(), true, false, 1, lineage.chain(), Instant.now());
        var candidate=new EnvelopeEntry(e, canonical, raw, r, new LinkedHashSet<>(Set.of(adapter)));
        persistCandidate(key,candidate); messages.put(key,candidate); receipts.put(r.receiptId(), r); persistAll(); return r;
    }
    private record Lineage(State state, List<String> chain) {}
    private Lineage lineage(Envelope e) {
        List<String> chain = new ArrayList<>();
        State state = State.stored;
        String quotesId = e.quotesMessageId();
        if (quotesId != null && !quotesId.isEmpty()) {
            EnvelopeEntry quoted = messages.get(e.originId() + "/" + quotesId);
            if (quoted == null) {
                quoted = messages.entrySet().stream()
                        .filter(x -> Objects.equals(x.getValue().envelope().messageId(), quotesId))
                        .min(Comparator.comparing(Map.Entry::getKey))
                        .map(Map.Entry::getValue)
                        .orElse(null);
            }
            if (quoted != null) {
                chain.addAll(quoted.receipt().lineageChain());
                chain.add(quoted.receipt().correspondenceId());
            } else {
                chain.add("external:" + quotesId);
            }
        }
        String predecessorId = e.supersedesMessageId() != null ? e.supersedesMessageId() : e.retractsMessageId();
        if (predecessorId != null && !predecessorId.isEmpty()) {
            EnvelopeEntry pred = messages.get(e.originId() + "/" + predecessorId);
            if (pred == null) {
                state = State.unresolved_predecessor;
                chain.add("unresolved:" + predecessorId);
            } else {
                chain.addAll(pred.receipt().lineageChain());
                chain.add(pred.receipt().correspondenceId());
            }
        }
        return new Lineage(state, List.copyOf(chain));
    }
    public Receipt receipt(String receiptId, String caller) { Receipt r=receipts.get(receiptId); if(r==null||!r.originId().equals(caller)) throw new Rejected("NOT_FOUND"); return r; }
    public int collisionCount() { return collisions.size(); }
    public Collection<Receipt> receipts() { return List.copyOf(receipts.values()); }
    private void persistCandidate(String key, EnvelopeEntry candidate) {
        if(storage==null)return;
        try {
            var rows=new ArrayList<Persisted>();
            for(var x:messages.entrySet()) if(!x.getKey().equals(key)) rows.add(new Persisted(x.getKey(),x.getValue().envelope(),x.getValue().digest(),x.getValue().rawDigest(),x.getValue().receipt(),List.copyOf(x.getValue().attempts())));
            rows.add(new Persisted(key,candidate.envelope(),candidate.digest(),candidate.rawDigest(),candidate.receipt(),List.copyOf(candidate.attempts())));
            var state = new LinkedHashMap<String,Object>();
            state.put("messages", rows); state.put("packages", packages.values()); state.put("packageRequests", packageRequests.values()); state.put("packageConflicts", packageConflicts); state.put("collisions", collisions); state.put("findings", findings.values());
            storage.persist(CanonicalJson.MAPPER.writeValueAsString(state));
        } catch(IllegalStateException ex) { throw ex; } catch(Exception ex) { throw new IllegalStateException("correspondence durability failure",ex); }
    }
    private void persistAll() {
        if (storage == null) return;
        try {
            var rows = new ArrayList<Persisted>();
            for (var x : messages.entrySet()) rows.add(new Persisted(x.getKey(), x.getValue().envelope(), x.getValue().digest(), x.getValue().rawDigest(), x.getValue().receipt(), List.copyOf(x.getValue().attempts())));
            var state = new LinkedHashMap<String,Object>();
            state.put("messages", rows); state.put("packages", packages.values()); state.put("packageRequests", packageRequests.values()); state.put("packageConflicts", packageConflicts); state.put("collisions", collisions); state.put("findings", findings.values());
            storage.persist(CanonicalJson.MAPPER.writeValueAsString(state));
        } catch (IllegalStateException ex) { throw ex; } catch (Exception ex) { throw new IllegalStateException("correspondence durability failure", ex); }
    }
    private void load() {
        if (persistPath == null || !Files.exists(persistPath)) return;
        try {
            restore(CanonicalJson.MAPPER.readTree(Files.readString(persistPath)));
        } catch (java.io.IOException ex) {
            throw new IllegalStateException("correspondence durability unreadable", ex);
        }
    }
    final void restore(com.fasterxml.jackson.databind.JsonNode root) {
        try { var rows=root.isArray()?root:root.path("messages"); for(var n:rows){var receiptNode=n.path("receipt"); var recorded=receiptNode.path("recordedAt"); Instant at=recorded.isObject()?Instant.ofEpochSecond(recorded.path("epochSecond").asLong(),recorded.path("nano").asInt()):Instant.parse(recorded.asText()); var r=new Receipt(receiptNode.path("correspondenceId").asText(),receiptNode.path("receiptId").asText(),receiptNode.path("originId").asText(),receiptNode.path("messageId").asText(),receiptNode.path("contentDigest").asText(),receiptNode.path("rawDigest").asText(),State.valueOf(receiptNode.path("state").asText()),receiptNode.path("receiptOnly").asBoolean(),receiptNode.path("replayed").asBoolean(),receiptNode.path("deliveryCount").asInt(),CanonicalJson.MAPPER.convertValue(receiptNode.path("lineageChain"),new TypeReference<List<String>>(){}),at); var env=CanonicalJson.MAPPER.treeToValue(n.path("envelope"),Envelope.class); var x=new Persisted(n.path("key").asText(),env,n.path("digest").asText(),n.path("rawDigest").asText(),r,CanonicalJson.MAPPER.convertValue(n.path("attempts"),new TypeReference<List<String>>(){})); var e=new EnvelopeEntry(x.envelope(),x.digest(),x.rawDigest(),x.receipt(),new LinkedHashSet<>(x.attempts()));messages.put(x.key(),e);receipts.put(x.receipt().receiptId(),x.receipt());} if(!root.isArray()){for(var n:root.path("packages")){var p=CanonicalJson.MAPPER.treeToValue(n,PackageReceipt.class);packages.put(p.sourceInstance()+"/"+p.packageId(),p);} for(var n:root.path("packageRequests")){var p=CanonicalJson.MAPPER.treeToValue(n,PackageRequest.class);packageRequests.put(p.sourceInstance()+"/"+p.packageId(),p);} for(var n:root.path("packageConflicts"))packageConflicts.add(CanonicalJson.MAPPER.treeToValue(n,PackageConflict.class)); for(var n:root.path("collisions"))collisions.add(CanonicalJson.MAPPER.treeToValue(n,Collision.class)); for(var n:root.path("findings")){var f=CanonicalJson.MAPPER.treeToValue(n,Finding.class);findings.put(f.findingKey(),f);}} } catch(Exception ex){throw new IllegalStateException("correspondence durability unreadable",ex);} }

    public PackageReceipt ingest(PackageRequest p, String caller) {
        if (p==null || !Objects.equals(caller,p.sourceInstance()) || p.items()==null || p.items().isEmpty()) throw new Rejected("INVALID_PACKAGE");
        String digest = packageDigest(p); String key=p.sourceInstance()+"/"+p.packageId(); PackageReceipt old=packages.get(key); if(old!=null) { if(!old.packageDigest().equals(digest)) { packageConflicts.add(new PackageConflict(key,old.packageDigest(),digest,p,old)); persistAll(); throw new Rejected("PACKAGE_CONFLICT_QUARANTINED"); } return old; }
        int required=0, verified=0, unresolved=0; Set<String> present=new HashSet<>(); boolean ruling=false;
        for(ManifestItem i:p.items()) { if(!Boolean.TRUE.equals(i.withheld())) present.add(i.stableId()); if("governing_decision".equals(i.kind()) && !Boolean.TRUE.equals(i.withheld()) && i.payload()!=null && digestMatches(i.payload(),i.sha256())) ruling=true; }
        for(ManifestItem i:p.items()) { if(i.required()) { required++; boolean ok=!Boolean.TRUE.equals(i.withheld()) && i.payload()!=null && digestMatches(i.payload(),i.sha256()) && (i.dependsOn()==null || i.dependsOn().stream().allMatch(present::contains)); if(ok) verified++; else unresolved++; } }
        String state=!digest.equals(p.sourceDigest())?"quarantined":(unresolved>0||!ruling?"incomplete":"understood"); PackageReceipt r=new PackageReceipt(p.packageId(),p.sourceInstance(),digest,p.sourceDigest(),required,verified,unresolved,ruling,state,"pending",0,0); packages.put(key,r); packageRequests.put(key,p); persistAll(); return r;
    }
    private String packageDigest(PackageRequest p) { var items=new ArrayList<Map<String,Object>>(); for(ManifestItem i:p.items()) { var deps=i.dependsOn()==null?null:i.dependsOn().stream().distinct().sorted().toList(); var m=new LinkedHashMap<String,Object>();m.put("sourceInstance",i.sourceInstance());m.put("stableId",i.stableId());m.put("kind",i.kind());m.put("revision",i.revision());m.put("canonicalizationVersion",i.canonicalizationVersion());m.put("sha256",strip(i.sha256()));m.put("required",i.required());m.put("dependsOn",deps);m.put("withheld",i.withheld());items.add(m); } items.sort(Comparator.comparing(x->(String)x.get("stableId"))); return CanonicalJson.sha256(Map.of("asOfCutoff",p.asOfCutoff(),"items",items)); }
    private static boolean digestMatches(Object payload,String expected){return payload!=null&&expected!=null&&CanonicalJson.sha256(payload).equals(strip(expected));}
    private static String strip(String s){return s!=null&&s.startsWith("sha256:")?s.substring(7):s;}
    public PackageReceipt adopt(String source, String id, boolean accepted) { PackageReceipt p=packages.get(source+"/"+id); if(p==null||accepted&&(!"understood".equals(p.state())||!p.rulingAccounted())) throw new Rejected("ADOPTION_NOT_PERMITTED"); PackageReceipt updated=new PackageReceipt(p.packageId(),p.sourceInstance(),p.packageDigest(),p.sourceDigest(),p.requiredItems(),p.verifiedItems(),p.unresolvedRequired(),p.rulingAccounted(),p.state(),accepted?"accepted":"declined",0,0); packages.put(source+"/"+id,updated); persistAll(); return updated; }
    public PackageReceipt supplement(String source, String id) { return supplement(source,id,null); }
    public synchronized PackageReceipt supplement(String source, String id, PackageRequest supplement) {
        String key=source+"/"+id; PackageReceipt prior=packages.get(key); PackageRequest base=packageRequests.get(key);
        if(prior==null||base==null) throw new Rejected("NOT_FOUND");
        if(supplement==null||!Objects.equals(source,supplement.sourceInstance())||!Objects.equals(id,supplement.packageId())) throw new Rejected("INVALID_SUPPLEMENT");
        var merged=new LinkedHashMap<String,ManifestItem>(); for(var i:base.items())merged.put(i.stableId(),i);
        for(var i:supplement.items()) { if(i.payload()==null||!digestMatches(i.payload(),i.sha256())) throw new Rejected("INVALID_SUPPLEMENT"); merged.put(i.stableId(),i); }
        int required=(int)merged.values().stream().filter(ManifestItem::required).count(); int verified=0, unresolved=0; boolean ruling=false;
        var present=merged.values().stream().filter(i->!Boolean.TRUE.equals(i.withheld())).map(ManifestItem::stableId).collect(java.util.stream.Collectors.toSet());
        for(var i:merged.values()){if("governing_decision".equals(i.kind())&&!Boolean.TRUE.equals(i.withheld())&&i.payload()!=null&&digestMatches(i.payload(),i.sha256()))ruling=true; if(i.required()){boolean ok=!Boolean.TRUE.equals(i.withheld())&&i.payload()!=null&&digestMatches(i.payload(),i.sha256())&&(i.dependsOn()==null||i.dependsOn().stream().allMatch(present::contains));if(ok)verified++;else unresolved++;}}
        var updated=new PackageReceipt(prior.packageId(),prior.sourceInstance(),prior.packageDigest(),prior.sourceDigest(),required,verified,unresolved,ruling,unresolved==0&&ruling?"understood":"incomplete", "pending",prior.automaticAdoptions(),prior.executionEffects()); packages.put(key,updated); packageRequests.put(key,new PackageRequest(base.packageId(),base.sourceInstance(),base.asOfCutoff(),base.canonicalizationVersion(),base.sourceDigest(),List.copyOf(merged.values()))); persistAll(); return updated;
    }
    public int packageConflictCount(){return packageConflicts.size();}

    public CompatibilityResult compare(CompatibilityRequest q) {
        if(q==null||q.peerA()==null||q.peerB()==null||q.expectedCaseIds()==null||new HashSet<>(q.expectedCaseIds()).size()!=q.expectedCaseIds().size()) throw new Rejected("INVALID_EXPECTED_CASES");
        List<String> cases=q.expectedCaseIds().stream().sorted().toList(); boolean content=q.peerA().artifactDigest().equals(q.peerB().artifactDigest()); boolean ruling=q.peerA().governingDecisionIds().contains(GS05_RULING)&&q.peerB().governingDecisionIds().contains(GS05_RULING); boolean direction="dependent_parent_to_prerequisite_child".equals(q.peerA().blockedByDirection())&&q.peerA().blockedByDirection().equals(q.peerB().blockedByDirection())&&q.peerA().temporalConvention().equals(q.peerB().temporalConvention()); boolean mapping=q.peerA().mappingAccepted()&&q.peerB().mappingAccepted()&&direction; int stores=Set.of(q.peerA().storeId(),q.peerB().storeId()).size(); boolean evidence=q.peerA().independentEvidence()&&q.peerB().independentEvidence(); boolean binding=q.peerA().bindingComplete()&&q.peerB().bindingComplete(); Map<String,Observation> a=byCase(q.peerA().observations()), b=byCase(q.peerB().observations()), expected=byCase(q.expectedObservations()); int compared=0, unresolved=0,diff=0; String first=null; boolean expectationMismatch=q.expectedObservations()==null||q.expectedObservations().isEmpty(); for(String c:cases){Observation x=a.get(c),y=b.get(c),z=expected.get(c); if(x==null||y==null||z==null){unresolved++;continue;} compared++; if(x.veto()!=z.veto()||!Objects.equals(x.reasonCode(),z.reasonCode())||y.veto()!=z.veto()||!Objects.equals(y.reasonCode(),z.reasonCode())){diff++;if(first==null)first=c;}} String status=cases.isEmpty()||expectationMismatch?"INCOMPLETE_EVIDENCE":!content||!ruling||!mapping?"SEMANTIC_DISCREPANCY":!binding||stores<2||!evidence||unresolved>0?"INCOMPLETE_EVIDENCE":diff>0?"BEHAVIOR_MISMATCH":(q.peerA().providerTech()==null||q.peerB().providerTech()==null)?"IMPLEMENTATION_UNVERIFIED":"CONFORMING"; var peers=List.of(q.peerA(),q.peerB()).stream().sorted(Comparator.comparing(Peer::peerId)).toList(); String cmp="cmp-"+CanonicalJson.sha256(Map.of("peerA",peerMap(peers.get(0)),"peerB",peerMap(peers.get(1)),"expectedCaseIds",cases,"expectedObservations",q.expectedObservations(),"asOfCutoff",q.asOfCutoff())).substring(0,12); return new CompatibilityResult(cmp,content,ruling,mapping,status,first,stores,cases.size(),compared,unresolved,diff,evidence,q.asOfCutoff());
    }
    private static Map<String,Object> peerMap(Peer p){var m=new LinkedHashMap<String,Object>();m.put("peerId",p.peerId());m.put("storeId",p.storeId());m.put("artifactDigest",p.artifactDigest());m.put("governingDecisionIds",p.governingDecisionIds().stream().sorted().toList());m.put("blockedByDirection",p.blockedByDirection());m.put("temporalConvention",p.temporalConvention());m.put("mappingAccepted",p.mappingAccepted());m.put("providerTech",p.providerTech());m.put("independentEvidence",p.independentEvidence());m.put("evidenceCapturedAt",p.evidenceCapturedAt());m.put("bindingComplete",p.bindingComplete());m.put("observations",p.observations().stream().sorted(Comparator.comparing(Observation::caseId)).toList());return m;}
    private static Map<String,Observation> byCase(List<Observation> x){var r=new HashMap<String,Observation>();if(x!=null)x.forEach(o->r.put(o.caseId(),o));return r;}

    public Finding refer(ReferralRequest r) { String key=CanonicalJson.sha256(Map.of("normalizedObligation",r.normalizedObligation(),"affectedSubject",r.affectedSubject(),"comparisonFrame",r.comparisonFrame(),"policyVersion",r.policyVersion())); Finding f=findings.get(key); List<String> roots=new ArrayList<>(f==null?List.of():f.sourceLineage()); if(!roots.contains(r.sourceRootOriginId()))roots.add(r.sourceRootOriginId()); int n=f==null?1:f.occurrenceCount()+1; if(Boolean.TRUE.equals(r.retransmittedFromOrigin())&&f!=null)return f; List<String> occurrences=new ArrayList<>(f==null?List.of():f.occurrences()); occurrences.add(r.sourceMessageId()+"|"+r.sourcePeerPath()+"|"+r.sourceRootOriginId()); f=new Finding(f==null?"gf-"+key.substring(0,12):f.findingId(),key,r.classification(),n,roots,true,0,0,0,0,0,occurrences,f==null?List.of():f.reassessments(),f!=null&&f.closed(),f==null?null:f.closedBy(),f==null?null:f.closureEvidence()); findings.put(key,f); persistAll(); return f; }
    public synchronized Finding reassess(String findingKey, String reviewer, String evidence) { if(blank(reviewer)||blank(evidence)) throw new Rejected("REASSESSMENT_EVIDENCE_REQUIRED"); Finding f=findings.get(findingKey); if(f==null)throw new Rejected("NOT_FOUND"); var xs=new ArrayList<>(f.reassessments());xs.add(reviewer+":"+evidence); var u=new Finding(f.findingId(),f.findingKey(),f.classification(),f.occurrenceCount(),f.sourceLineage(),f.sourceLineageKept(),f.automaticJobs(),f.automaticWork(),f.grantChanges(),f.echoAmplification(),f.unsupportedClosures(),f.occurrences(),xs,f.closed(),f.closedBy(),f.closureEvidence());findings.put(findingKey,u);persistAll();return u; }
    public synchronized Finding close(String findingKey, String reviewer, String evidence) { if(blank(reviewer)||blank(evidence)) throw new Rejected("UNSUPPORTED_CLOSURE"); Finding f=findings.get(findingKey); if(f==null)throw new Rejected("NOT_FOUND"); if(f.reassessments().stream().noneMatch(x->x.startsWith(reviewer+":")))throw new Rejected("UNSUPPORTED_CLOSURE"); var u=new Finding(f.findingId(),f.findingKey(),f.classification(),f.occurrenceCount(),f.sourceLineage(),f.sourceLineageKept(),f.automaticJobs(),f.automaticWork(),f.grantChanges(),f.echoAmplification(),f.unsupportedClosures(),f.occurrences(),f.reassessments(),true,reviewer,evidence);findings.put(findingKey,u);persistAll();return u; }
    public Map<String,Finding> findings(){return Map.copyOf(findings);}
    private static String n(String x){return x;}
    private static boolean blank(String x){return x==null||x.isBlank();}
    public static final class Rejected extends IllegalStateException { public Rejected(String code){super(code);} }
}
