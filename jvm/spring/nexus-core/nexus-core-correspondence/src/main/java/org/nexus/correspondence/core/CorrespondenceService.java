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
    private final Map<String, EnvelopeEntry> messages = new ConcurrentHashMap<>();
    private final Map<String, Receipt> receipts = new ConcurrentHashMap<>();
    private final List<String> collisions = Collections.synchronizedList(new ArrayList<>());
    private final Map<String, PackageReceipt> packages = new ConcurrentHashMap<>();
    private final Map<String, Finding> findings = new ConcurrentHashMap<>();
    private record EnvelopeEntry(Envelope envelope, String digest, String rawDigest, Receipt receipt, Set<String> attempts) {}
    private record Persisted(String key, Envelope envelope, String digest, String rawDigest, Receipt receipt, List<String> attempts) {}

    public CorrespondenceService() { this("titanium", 256 * 1024, null); }
    public CorrespondenceService(String localInstance, int maxBodyBytes) { this(localInstance, maxBodyBytes, null); }
    public CorrespondenceService(String localInstance, int maxBodyBytes, Path persistPath) { this.localInstance = Objects.requireNonNull(localInstance); this.maxBodyBytes = maxBodyBytes; this.persistPath = persistPath; load(); }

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
            if (!old.digest().equals(canonical) || !old.rawDigest().equals(raw)) { collisions.add(key+":"+old.digest()+":"+canonical); throw new Rejected("COLLISION_QUARANTINED"); }
            Set<String> attempts = new LinkedHashSet<>(old.attempts()); attempts.add(adapter);
            Receipt r = new Receipt(old.receipt().correspondenceId(), old.receipt().receiptId(), e.originId(), e.messageId(), canonical, raw, State.replayed, true, true, attempts.size(), old.receipt().lineageChain(), old.receipt().recordedAt());
            messages.put(key, new EnvelopeEntry(e, canonical, raw, r, attempts)); receipts.put(r.receiptId(), r); persist(); return r;
        }
        List<String> lineage = lineage(e); State state = lineage == null ? State.unresolved_predecessor : State.stored;
        Receipt r = new Receipt(UUID.randomUUID().toString(), "rcpt-"+CanonicalJson.sha256(key+canonical).substring(0,16), e.originId(), e.messageId(), canonical, raw, state, true, false, 1, lineage == null ? List.of() : lineage, Instant.now());
        messages.put(key, new EnvelopeEntry(e, canonical, raw, r, new LinkedHashSet<>(Set.of(adapter)))); receipts.put(r.receiptId(), r); persist(); return r;
    }
    private List<String> lineage(Envelope e) { for (String p : List.of(e.quotesMessageId(),e.supersedesMessageId(),e.retractsMessageId())) if (p != null && !messages.containsKey(e.originId()+"/"+p)) return null; var out=new ArrayList<String>(); for(String p:List.of(e.quotesMessageId(),e.supersedesMessageId(),e.retractsMessageId())) if(p!=null) out.add(p); return out; }
    public Receipt receipt(String receiptId, String caller) { Receipt r=receipts.get(receiptId); if(r==null||!r.originId().equals(caller)) throw new Rejected("NOT_FOUND"); return r; }
    public int collisionCount() { return collisions.size(); }
    public Collection<Receipt> receipts() { return List.copyOf(receipts.values()); }
    private void persist() { if(persistPath==null)return; try { if(persistPath.getParent()!=null)Files.createDirectories(persistPath.getParent()); var rows=messages.entrySet().stream().map(x->new Persisted(x.getKey(),x.getValue().envelope(),x.getValue().digest(),x.getValue().rawDigest(),x.getValue().receipt(),List.copyOf(x.getValue().attempts()))).toList(); Path tmp=persistPath.resolveSibling(persistPath.getFileName()+".tmp"); Files.writeString(tmp,CanonicalJson.MAPPER.writeValueAsString(rows)); Files.move(tmp,persistPath,StandardCopyOption.REPLACE_EXISTING,StandardCopyOption.ATOMIC_MOVE); } catch(Exception ex){throw new IllegalStateException("correspondence durability failure",ex);} }
    private void load() { if(persistPath==null||!Files.exists(persistPath))return; try { var rows=CanonicalJson.MAPPER.readValue(Files.readString(persistPath),new TypeReference<List<Persisted>>(){}); for(var x:rows){var e=new EnvelopeEntry(x.envelope(),x.digest(),x.rawDigest(),x.receipt(),new LinkedHashSet<>(x.attempts()));messages.put(x.key(),e);receipts.put(x.receipt().receiptId(),x.receipt());} } catch(Exception ex){throw new IllegalStateException("correspondence durability unreadable",ex);} }

    public PackageReceipt ingest(PackageRequest p, String caller) {
        if (p==null || !Objects.equals(caller,p.sourceInstance()) || p.items()==null || p.items().isEmpty()) throw new Rejected("INVALID_PACKAGE");
        String digest = packageDigest(p); String key=p.sourceInstance()+"/"+p.packageId(); PackageReceipt old=packages.get(key); if(old!=null) { if(!old.packageDigest().equals(digest)) throw new Rejected("PACKAGE_CONFLICT_QUARANTINED"); return old; }
        int required=0, verified=0, unresolved=0; Set<String> present=new HashSet<>(); boolean ruling=false;
        for(ManifestItem i:p.items()) { if(!Boolean.TRUE.equals(i.withheld())) present.add(i.stableId()); if("governing_decision".equals(i.kind()) && !Boolean.TRUE.equals(i.withheld()) && GS05_RULING.equals(i.stableId())) ruling=true; }
        for(ManifestItem i:p.items()) { if(i.required()) { required++; boolean ok=!Boolean.TRUE.equals(i.withheld()) && (i.payload()==null || CanonicalJson.sha256(i.payload()).equals(strip(i.sha256()))) && (i.dependsOn()==null || i.dependsOn().stream().allMatch(present::contains)); if(ok) verified++; else unresolved++; } }
        String state=!digest.equals(p.sourceDigest())?"quarantined":(unresolved>0||!ruling?"incomplete":"understood"); PackageReceipt r=new PackageReceipt(p.packageId(),p.sourceInstance(),digest,p.sourceDigest(),required,verified,unresolved,ruling,state,"pending",0,0); packages.put(key,r); return r;
    }
    private String packageDigest(PackageRequest p) { var items=new ArrayList<Map<String,Object>>(); for(ManifestItem i:p.items()) { var deps=i.dependsOn()==null?null:i.dependsOn().stream().distinct().sorted().toList(); var m=new LinkedHashMap<String,Object>();m.put("sourceInstance",i.sourceInstance());m.put("stableId",i.stableId());m.put("kind",i.kind());m.put("revision",i.revision());m.put("canonicalizationVersion",i.canonicalizationVersion());m.put("sha256",i.sha256());m.put("required",i.required());m.put("dependsOn",deps);m.put("withheld",i.withheld());items.add(m); } items.sort(Comparator.comparing(x->(String)x.get("stableId"))); return CanonicalJson.sha256(Map.of("asOfCutoff",p.asOfCutoff(),"items",items)); }
    private static String strip(String s){return s!=null&&s.startsWith("sha256:")?s.substring(7):s;}
    public PackageReceipt adopt(String source, String id, boolean accepted) { PackageReceipt p=packages.get(source+"/"+id); if(p==null||accepted&&!"understood".equals(p.state())) throw new Rejected("ADOPTION_NOT_PERMITTED"); return new PackageReceipt(p.packageId(),p.sourceInstance(),p.packageDigest(),p.sourceDigest(),p.requiredItems(),p.verifiedItems(),p.unresolvedRequired(),p.rulingAccounted(),p.state(),accepted?"accepted":"declined",0,0); }

    public CompatibilityResult compare(CompatibilityRequest q) {
        if(q==null||q.peerA()==null||q.peerB()==null||q.expectedCaseIds()==null||new HashSet<>(q.expectedCaseIds()).size()!=q.expectedCaseIds().size()) throw new Rejected("INVALID_EXPECTED_CASES");
        List<String> cases=q.expectedCaseIds().stream().sorted().toList(); boolean content=q.peerA().artifactDigest().equals(q.peerB().artifactDigest()); boolean ruling=q.peerA().governingDecisionIds().contains(GS05_RULING)&&q.peerB().governingDecisionIds().contains(GS05_RULING); boolean direction="dependent_parent_to_prerequisite_child".equals(q.peerA().blockedByDirection())&&q.peerA().blockedByDirection().equals(q.peerB().blockedByDirection())&&q.peerA().temporalConvention().equals(q.peerB().temporalConvention()); boolean mapping=q.peerA().mappingAccepted()&&q.peerB().mappingAccepted()&&direction; int stores=Set.of(q.peerA().storeId(),q.peerB().storeId()).size(); boolean evidence=q.peerA().independentEvidence()&&q.peerB().independentEvidence(); Map<String,Observation> a=byCase(q.peerA().observations()), b=byCase(q.peerB().observations()); int compared=0, unresolved=0,diff=0; String first=null; for(String c:cases){Observation x=a.get(c),y=b.get(c); if(x==null||y==null){unresolved++;continue;} compared++; if(x.veto()!=y.veto()||!Objects.equals(x.reasonCode(),y.reasonCode())){diff++;if(first==null)first=c;}} String status=cases.isEmpty()?"INCOMPLETE_EVIDENCE":!content||!ruling||!mapping?"SEMANTIC_DISCREPANCY":stores<2||!evidence||unresolved>0?"INCOMPLETE_EVIDENCE":diff>0?"BEHAVIOR_MISMATCH":(q.peerA().providerTech()==null||q.peerB().providerTech()==null)?"IMPLEMENTATION_UNVERIFIED":"CONFORMING"; var peers=List.of(q.peerA(),q.peerB()).stream().sorted(Comparator.comparing(Peer::peerId)).toList(); String cmp="cmp-"+CanonicalJson.sha256(Map.of("peerA",peerMap(peers.get(0)),"peerB",peerMap(peers.get(1)),"expectedCaseIds",cases,"asOfCutoff",q.asOfCutoff())).substring(0,12); return new CompatibilityResult(cmp,content,ruling,mapping,status,first,stores,cases.size(),compared,unresolved,diff,evidence,q.asOfCutoff());
    }
    private static Map<String,Object> peerMap(Peer p){var m=new LinkedHashMap<String,Object>();m.put("peerId",p.peerId());m.put("storeId",p.storeId());m.put("artifactDigest",p.artifactDigest());m.put("governingDecisionIds",p.governingDecisionIds().stream().sorted().toList());m.put("blockedByDirection",p.blockedByDirection());m.put("temporalConvention",p.temporalConvention());m.put("mappingAccepted",p.mappingAccepted());m.put("providerTech",p.providerTech());m.put("independentEvidence",p.independentEvidence());m.put("evidenceCapturedAt",p.evidenceCapturedAt());m.put("observations",p.observations().stream().sorted(Comparator.comparing(Observation::caseId)).toList());return m;}
    private static Map<String,Observation> byCase(List<Observation> x){var r=new HashMap<String,Observation>();if(x!=null)x.forEach(o->r.put(o.caseId(),o));return r;}

    public Finding refer(ReferralRequest r) { String key=CanonicalJson.sha256(Map.of("normalizedObligation",r.normalizedObligation(),"affectedSubject",r.affectedSubject(),"comparisonFrame",r.comparisonFrame(),"policyVersion",r.policyVersion())); Finding f=findings.get(key); List<String> roots=new ArrayList<>(f==null?List.of():f.sourceLineage()); if(!roots.contains(r.sourceRootOriginId()))roots.add(r.sourceRootOriginId()); int n=f==null?1:f.occurrenceCount()+1; if(Boolean.TRUE.equals(r.retransmittedFromOrigin())&&f!=null)return f; f=new Finding(f==null?"gf-"+key.substring(0,12):f.findingId(),key,r.classification(),n,roots,true,0,0,0,0,0); findings.put(key,f); return f; }
    public Map<String,Finding> findings(){return Map.copyOf(findings);}
    private static String n(String x){return x;}
    private static boolean blank(String x){return x==null||x.isBlank();}
    public static final class Rejected extends RuntimeException { public Rejected(String code){super(code);} }
}
