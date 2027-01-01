package org.nexus.correspondence.core;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import java.util.*;
/** NC-03 evidence gate: claims, independent roots and the assessment frame remain separate. */
public final class EvidenceEvaluator {
  private final Map<String, List<Assessment>> history = new HashMap<>();
  public Assessment assess(String id, String claimId, String proposition, List<Evidence> evidence) {
    var now=java.time.Instant.now().minusSeconds(86400); return assessInternal(id,claimId,proposition,evidence,null,null,null,null,now,now,false);
  }
  public Assessment assess(String id, String claimId, String proposition, List<Evidence> evidence, String subject, String vantage, String scope, String frame) {
    var now=java.time.Instant.now().minusSeconds(86400); return assessInternal(id, claimId, proposition, evidence, subject, vantage, scope, frame, now, now, true);
  }
  public synchronized Assessment assess(String id, String claimId, String proposition, List<Evidence> evidence,
                                        String subject, String vantage, String scope, String frame,
                                        java.time.Instant validAt, java.time.Instant recordedCutoff) {
    return assessInternal(id, claimId, proposition, evidence, subject, vantage, scope, frame, validAt, recordedCutoff, true);
  }
  private synchronized Assessment assessInternal(String id, String claimId, String proposition, List<Evidence> evidence,
                                        String subject, String vantage, String scope, String frame,
                                        java.time.Instant validAt, java.time.Instant recordedCutoff, boolean validate) {
    if (validate && (subject == null || subject.isBlank() || vantage == null || vantage.isBlank()
        || scope == null || scope.isBlank() || frame == null || frame.isBlank())) {
      throw new CorrespondenceService.Rejected("REQUIRED_EVIDENCE_FRAME");
    }
    int support=0, contrary=0, echoes=0, outOfFrame=0, unreadable=0; Set<String> roots=new HashSet<>(); List<String> reasons=new ArrayList<>();
    for(Evidence item: evidence==null?List.<Evidence>of():evidence){
      if(!item.readable()){unreadable++;reasons.add("unreadable:"+item.rootOrigin());continue;}
      if((scope!=null&&!scope.equals(item.scope()))||(subject!=null&&!subject.equals(item.subject()))||(vantage!=null&&!vantage.equals(item.vantage()))||(frame!=null&&!frame.equals(item.frame()))){outOfFrame++;reasons.add("out_of_frame:"+item.rootOrigin());continue;}
      if(!roots.add(item.rootOrigin())){echoes++;reasons.add("echo:"+item.rootOrigin());continue;}
      int weight=(int)Math.max(1,Math.round(item.authorityWeight())); if(item.supports())support+=weight;else contrary+=weight;
    }
    Disposition d=support>0&&contrary>0?Disposition.CONFLICTING:support>0?Disposition.SUPPORTED:contrary>0?Disposition.REFUTED:Disposition.UNDETERMINED;
    var prior = history.getOrDefault(claimId, List.of());
    var result = new Assessment(id,claimId,proposition,d,support,contrary,echoes,outOfFrame,unreadable,
        List.copyOf(reasons), validAt, recordedCutoff, List.copyOf(prior));
    var updated = new ArrayList<>(prior); updated.add(result); history.put(claimId, List.copyOf(updated));
    return result;
  }
  public synchronized List<Assessment> history(String claimId) { return List.copyOf(history.getOrDefault(claimId, List.of())); }
  /** Replays only evidence whose validity is at or before the cutoff; later answers are never backdated. */
  public synchronized Assessment replayAsOf(String claimId, java.time.Instant cutoff) {
    var all = history.getOrDefault(claimId, List.of());
    return all.stream().filter(a -> !a.validAt().isAfter(cutoff) && !a.recordedCutoff().isAfter(cutoff)).reduce((a,b)->b)
        .orElseThrow(() -> new CorrespondenceService.Rejected("ASSESSMENT_NOT_FOUND_AS_OF"));
  }
}
