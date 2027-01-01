package org.nexus.correspondence.adapter;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.model.CorrespondenceModels.Envelope;
import java.nio.file.*;
/** NC-02 second adapter: a bounded offline file, sharing the exact REST intake. */
public final class FileCorrespondenceAdapter {
 private final CorrespondenceService service; private final ObjectMapper mapper=new ObjectMapper();
 public FileCorrespondenceAdapter(CorrespondenceService s){service=s;}
 public org.nexus.correspondence.model.CorrespondenceModels.Receipt submit(Path file,String origin) throws Exception { if(Files.size(file)>256*1024)throw new CorrespondenceService.Rejected("PAYLOAD_TOO_LARGE"); return service.intake(mapper.readValue(Files.readAllBytes(file),Envelope.class),origin,"file"); }
}
