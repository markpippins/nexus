package org.nexus.correspondence.core;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import java.util.*;
/** NC-03 evidence gate: claims, independent roots and the assessment frame remain separate. */
public final class EvidenceEvaluator {
  public Assessment assess(String id, String claimId, String proposition, List<Evidence> evidence) {
    int support=0, contrary=0, echoes=0, unreadable=0; Set<String> roots=new HashSet<>();
    for(Evidence e: evidence==null?List.<Evidence>of():e){ if(!e.readable()){unreadable++;continue;} if(!roots.add(e.rootOrigin())){echoes++;continue;} if(e.supports())support++;else contrary++; }
    Disposition d=support>0&&contrary>0?Disposition.CONFLICTING:support>0?Disposition.SUPPORTED:contrary>0?Disposition.REFUTED:Disposition.UNDETERMINED;
    return new Assessment(id,claimId,proposition,d,support,contrary,echoes,0,unreadable,List.of());
  }
}
