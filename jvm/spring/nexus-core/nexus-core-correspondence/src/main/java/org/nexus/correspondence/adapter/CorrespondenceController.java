package org.nexus.correspondence.adapter;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import org.springframework.web.bind.annotation.*;
@RestController @RequestMapping("/api/correspondence")
public class CorrespondenceController {
 private final CorrespondenceService service; public CorrespondenceController(CorrespondenceService service){this.service=service;}
 @PostMapping("/reports") public Receipt report(@RequestHeader("x-correspondence-origin") String origin,@RequestBody Envelope e){return service.intake(e,origin,"rest");}
 @GetMapping("/receipts/{id}") public Receipt receipt(@RequestHeader("x-correspondence-origin") String origin,@PathVariable String id){return service.receipt(id,origin);}
 @PostMapping("/packages") public PackageReceipt pkg(@RequestHeader("x-correspondence-origin") String origin,@RequestBody PackageRequest p){return service.ingest(p,origin);}
 @PostMapping("/compatibility/assess") public CompatibilityResult compatibility(@RequestBody CompatibilityRequest q){return service.compare(q);}
 @PostMapping("/referrals") public Finding referral(@RequestBody ReferralRequest r){return service.refer(r);}
}
