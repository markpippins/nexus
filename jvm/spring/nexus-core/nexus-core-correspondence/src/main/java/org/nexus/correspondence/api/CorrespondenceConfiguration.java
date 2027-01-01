package org.nexus.correspondence.api;
import org.nexus.correspondence.core.CorrespondenceService;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.beans.factory.annotation.Value;
import java.nio.file.Path;
@Configuration public class CorrespondenceConfiguration {
 @Bean public CorrespondenceService correspondenceService(@Value("${nexus.correspondence.store-path:${user.home}/.nexus/correspondence/state.json}") String storePath){return new CorrespondenceService("titanium",256*1024,Path.of(storePath));}
}
