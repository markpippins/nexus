package org.nexus.core.harness.config;

import org.nexus.core.harness.admission.HarnessAdmissionStore;
import org.nexus.core.harness.admission.InMemoryHarnessAdmissionStore;
import org.nexus.core.harness.admission.RunBudgetClock;
import org.nexus.core.harness.policy.InMemoryTacklePolicyStore;
import org.nexus.core.harness.policy.TacklePolicyPort;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * Default local wiring for {@code nexus-core-harness} (JH-01..JH-03).
 * Uses safe in-memory defaults unless an installation provides custom persistence beans.
 */
@Configuration
public class HarnessConfiguration {

    @Bean
    @ConditionalOnMissingBean
    public RunBudgetClock runBudgetClock() {
        return RunBudgetClock.systemUtc();
    }

    @Bean
    @ConditionalOnMissingBean
    public TacklePolicyPort tacklePolicyPort(
            @Value("${nexus.harness.instance-id:iridium}") String instanceId,
            @Value("${nexus.harness.policy-revision:policy-v1}") String policyRevision
    ) {
        return new InMemoryTacklePolicyStore(instanceId, policyRevision);
    }

    @Bean
    @ConditionalOnMissingBean
    public HarnessAdmissionStore harnessAdmissionStore() {
        return new InMemoryHarnessAdmissionStore();
    }
}
