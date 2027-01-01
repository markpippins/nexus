package org.nexus.correspondence.adapter;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.SlashInquiryCompiler;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import org.springframework.web.bind.annotation.*;
import org.springframework.http.*;
import java.util.*;
@RestController @RequestMapping("/api/correspondence")
public class CorrespondenceController {
 private final CorrespondenceService service; private final CapabilityRegistry capabilities; private final SlashInquiryCompiler compiler=new SlashInquiryCompiler();
 public CorrespondenceController(CorrespondenceService service){this(service,new CapabilityRegistry());}
 public CorrespondenceController(CorrespondenceService service, CapabilityRegistry capabilities){this.service=service;this.capabilities=capabilities;}
 @PostMapping("/reports") public Receipt report(@RequestHeader("x-correspondence-origin") String origin,@RequestBody Envelope e){return service.intake(e,origin,"rest");}
 @GetMapping("/receipts/{id}") public Receipt receipt(@RequestHeader("x-correspondence-origin") String origin,@PathVariable String id){return service.receipt(id,origin);}
 @PostMapping("/packages") public PackageReceipt pkg(@RequestHeader("x-correspondence-origin") String origin,@RequestBody PackageRequest p){return service.ingest(p,origin);}
 @PostMapping("/compatibility/assess") public CompatibilityResult compatibility(@RequestBody CompatibilityRequest q){return service.compare(q);}
 @PostMapping("/referrals") public Finding referral(@RequestBody ReferralRequest r){return service.refer(r);}
 @GetMapping("/discovery") public List<CapabilityRegistry.Capability> discovery(@RequestHeader("x-correspondence-origin") String origin,@RequestParam String audience,@RequestParam(required=false) String revisions){
   return capabilities.discover(origin,audience,revisions==null?"v1":revisions);
 }
 @PostMapping("/inquiries/compile") public Inquiry compile(@RequestBody Map<String,Object> body){
   return compiler.compile(Objects.toString(body.get("input"),""),Objects.toString(body.getOrDefault("peer",""),""));
 }
 @ExceptionHandler(CorrespondenceService.Rejected.class)
 public ResponseEntity<Map<String,String>> rejected(CorrespondenceService.Rejected ex){
   String code=ex.getMessage(); int status=switch(code){case "INVALID_ORIGIN_OR_TARGET","MALFORMED_ENVELOPE","INVALID_PACKAGE","INVALID_EXPECTED_CASES","UNDECLARED_OR_MUTATING_INQUIRY","UNTYPED_INQUIRY","INVALID_TYPED_ARGUMENT"->400;case "NOT_FOUND"->404;case "INVALID_ORIGIN"->401;case "DISCLOSURE_REFUSED","FORBIDDEN_ROUTING_FIELD","ADOPTION_NOT_PERMITTED"->403;case "COLLISION_QUARANTINED","PACKAGE_CONFLICT_QUARANTINED"->409;case "PAYLOAD_TOO_LARGE"->413;default->400;};
   return ResponseEntity.status(status).body(Map.of("error","request rejected","code",code));
 }
}
