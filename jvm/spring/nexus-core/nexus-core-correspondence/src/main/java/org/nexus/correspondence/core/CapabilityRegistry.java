package org.nexus.correspondence.core;
import java.time.Instant;
import java.util.*;
/** NC-04 local disclosure authority. Refusal intentionally does not reveal whether a capability exists. */
public final class CapabilityRegistry {
 public record Capability(String name,String version,List<String> fields,int maxPage,boolean verified,String audience,boolean disclosable){
  public Capability(String name,String version,List<String> fields,int maxPage,boolean verified,String audience){this(name,version,fields,maxPage,verified,audience,true);}
 }
 public record Binding(String peer,String audience,Set<String> allowed,Set<String> revisions,boolean revoked,Instant validFrom,Instant validUntil,Instant evidenceAt,long freshnessMs,int classificationCeiling,Map<String,List<String>> approvedFields){
  public Binding(String peer,String audience,Set<String> allowed,Set<String> revisions,boolean revoked){this(peer,audience,allowed,revisions,revoked,Instant.MIN,Instant.MAX,Instant.now(),Long.MAX_VALUE,3,Map.of());}
 }
 private final Map<String,Capability> caps=new HashMap<>(); private final Map<String,Binding> bindings=new HashMap<>();
 public void publish(Capability c){caps.put(c.name()+"/"+c.version(),c);} public void bind(Binding b){bindings.put(b.peer(),b);} public void revoke(String p){var b=bindings.get(p);if(b!=null)bindings.put(p,new Binding(b.peer(),b.audience(),b.allowed(),b.revisions(),true,b.validFrom(),b.validUntil(),b.evidenceAt(),b.freshnessMs(),b.classificationCeiling(),b.approvedFields()));}
 public List<Capability> discover(String peer,String audience,String revision){
  var b=bindings.get(peer);var now=Instant.now();
  if(b==null||b.revoked()||!Objects.equals(b.audience(),audience)||!b.revisions().contains(revision)||now.isBefore(b.validFrom())||!now.isBefore(b.validUntil())||now.isAfter(b.evidenceAt().plusMillis(b.freshnessMs())))throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
  return caps.values().stream().filter(c->c.disclosable()&&c.version().equals(revision)&&b.allowed().contains(c.name())&&c.verified()&&classification(c.audience())<=b.classificationCeiling()).map(c->{
    var approved=b.approvedFields().getOrDefault(c.name(),b.approvedFields().isEmpty()?c.fields():List.of());
    return new Capability(c.name(),c.version(),c.fields().stream().filter(approved::contains).toList(),c.maxPage(),c.verified(),c.audience(),c.disclosable());
  }).filter(c->!c.fields().isEmpty()).toList();
 }
 private static int classification(String a){return switch(a){case "public"->0;case "internal"->1;case "restricted"->2;default->3;};}
}
