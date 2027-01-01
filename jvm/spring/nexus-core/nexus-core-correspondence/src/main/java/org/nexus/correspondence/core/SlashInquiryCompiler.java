package org.nexus.correspondence.core;
import org.nexus.correspondence.model.CorrespondenceModels.Inquiry;
import java.util.*;
/** NC-05 parser/compiler. Only the declared, typed read grammar can be emitted. */
public final class SlashInquiryCompiler {
 public Inquiry compile(String input,String peer){
  if(input==null||!input.startsWith("/nexus ")||input.contains(";")||input.contains("&&")||input.contains("command_execute")||input.contains(" restart")||input.contains(" write")) throw new CorrespondenceService.Rejected("UNDECLARED_OR_MUTATING_INQUIRY");
  String[] p=input.trim().split("\\s+"); if(p.length<6||!p[1].equals("specification"))throw new CorrespondenceService.Rejected("UNTYPED_INQUIRY");
  String key=null; for(int i=2;i<p.length-1;i++)if(p[i].equals("--key"))key=p[++i]; if(key==null||!key.matches("[A-Za-z0-9_.-]+"))throw new CorrespondenceService.Rejected("INVALID_TYPED_ARGUMENT");
  var args=Map.<String,Object>of("key",key); var projection=List.of("id","title","revision");
  String policyVersion="v1"; int maxBytes=256*1024, maxPages=10, maxHops=2;
  var expiresAt=java.time.Instant.now().plusSeconds(300);
  String digest=CanonicalJson.sha256(Map.of("contract","specification.read","schemaVersion","v1","expectedRespondent",peer,"args",args,"projection",projection,"expiresAt",expiresAt.toString(),"maxBytes",maxBytes,"maxPages",maxPages,"maxHops",maxHops,"policyVersion",policyVersion));
  return new Inquiry("inq-"+digest.substring(0,16),peer,"specification.read","v1",args,projection,digest,expiresAt,maxBytes,maxPages,maxHops,policyVersion,0,0);
 }
}
