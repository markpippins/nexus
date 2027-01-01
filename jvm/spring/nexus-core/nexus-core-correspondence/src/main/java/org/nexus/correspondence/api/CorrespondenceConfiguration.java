package org.nexus.correspondence.api;
import org.nexus.correspondence.core.CorrespondenceService;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
@Configuration public class CorrespondenceConfiguration { @Bean public CorrespondenceService correspondenceService(){return new CorrespondenceService();} }
