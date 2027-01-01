package org.nexus.correspondence;
import org.junit.jupiter.api.Test;
import org.nexus.correspondence.core.CanonicalJson;
import java.util.*;
import static org.junit.jupiter.api.Assertions.*;
class CanonicalizationVectorTest {
 @Test void c14nV1SortsObjectsButPreservesArrays(){var v=new LinkedHashMap<String,Object>();v.put("z",1);v.put("a",Map.of("b",2,"a",1));v.put("array",List.of(2,1));assertEquals("{\"a\":{\"a\":1,\"b\":2},\"array\":[2,1],\"z\":1}",CanonicalJson.text(v));assertEquals("c14n-v1",CanonicalJson.VERSION);}
 @Test void nullLinksAreExplicit(){var m=new LinkedHashMap<String,Object>();m.put("a",null);assertEquals("{\"a\":null}",CanonicalJson.text(m));}
}
