package org.nexus.correspondence.core;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import java.util.*;
/** NC-03 evidence gate: claims, independent roots and the assessment frame remain separate. */
public final class EvidenceEvaluator {
  public Assessment assess(String id, String claimId, String proposition, List<Evidence> evidence) {
    return assess(id,claimId,proposition,evidence,null,null,null,null);
  }
  public Assessment assess(String id, String claimId, String proposition, List<Evidence> evidence, String subject, String vantage, String scope, String frame) {
    int support=0, contrary=0, echoes=0, outOfFrame=0, unreadable=0; Set<String> roots=new HashSet<>(); List<String> reasons=new ArrayList<>();
    for(Evidence item: evidence==null?List.<Evidence>of():evidence){
      if(!item.readable()){unreadable++;reasons.add("unreadable:"+item.rootOrigin());continue;}
      if((scope!=null&&!scope.equals(item.scope()))||(subject!=null&&!subject.equals(item.subject()))||(vantage!=null&&!vantage.equals(item.vantage()))||(frame!=null&&!frame.equals(item.frame()))){outOfFrame++;reasons.add("out_of_frame:"+item.rootOrigin());continue;}
      if(!roots.add(item.rootOrigin())){echoes++;reasons.add("echo:"+item.rootOrigin());continue;}
      int weight=(int)Math.max(1,Math.round(item.authorityWeight())); if(item.supports())support+=weight;else contrary+=weight;
    }
    Disposition d=support>0&&contrary>0?Disposition.CONFLICTING:support>0?Disposition.SUPPORTED:contrary>0?Disposition.REFUTED:Disposition.UNDETERMINED;
    return new Assessment(id,claimId,proposition,d,support,contrary,echoes,outOfFrame,unreadable,List.copyOf(reasons));
  }
}
