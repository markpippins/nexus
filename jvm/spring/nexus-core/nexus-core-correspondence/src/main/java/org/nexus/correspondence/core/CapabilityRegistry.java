package org.nexus.correspondence.core;
import java.util.*;
/** NC-04 local disclosure authority. Refusal intentionally does not reveal whether a capability exists. */
public final class CapabilityRegistry {
 public record Capability(String name,String version,List<String> fields,int maxPage,boolean verified,String audience){}
 public record Binding(String peer,String audience,Set<String> allowed,Set<String> revisions,boolean revoked){}
 private final Map<String,Capability> caps=new HashMap<>(); private final Map<String,Binding> bindings=new HashMap<>();
 public void publish(Capability c){caps.put(c.name()+"/"+c.version(),c);} public void bind(Binding b){bindings.put(b.peer(),b);} public void revoke(String p){var b=bindings.get(p);if(b!=null)bindings.put(p,new Binding(b.peer(),b.audience(),b.allowed(),b.revisions(),true));}
 public List<Capability> discover(String peer,String audience,String revision){var b=bindings.get(peer);if(b==null||b.revoked()||!b.audience().equals(audience)||!b.revisions().contains(revision))throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");return caps.values().stream().filter(c->b.allowed().contains(c.name())&&c.audience().equals(audience)).map(c->new Capability(c.name(),c.version(),c.fields(),c.maxPage(),c.verified(),c.audience())).toList();}
}
