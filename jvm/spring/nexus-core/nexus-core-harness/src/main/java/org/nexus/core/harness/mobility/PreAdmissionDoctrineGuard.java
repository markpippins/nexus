package org.nexus.core.harness.mobility;

import java.util.Objects;

/**
 * Stateless pre-admission doctrine gate (AM-03).
 *
 * <p>Verifies that an agent's {@link DoctrineAcknowledgment} matches the destination's
 * {@code requiredDoctrineDigest} and {@code targetInstanceId} before any appointment
 * binding or operation is permitted. Fails closed with explicit refusal codes and
 * performs zero mutation of local or remote doctrine.</p>
 */
public final class PreAdmissionDoctrineGuard {

    public static final String CODE_VERIFIED = "DOCTRINE_VERIFIED";
    public static final String CODE_UNACKNOWLEDGED = "DOCTRINE_UNACKNOWLEDGED";
    public static final String CODE_DIGEST_MISMATCH = "DOCTRINE_DIGEST_MISMATCH";
    public static final String CODE_TARGET_MISMATCH = "DOCTRINE_TARGET_MISMATCH";

    public DoctrineCheckResult verify(
            ActingAgentIdentity agent,
            DoctrineAcknowledgment acknowledgment,
            String localInstanceId,
            String requiredDoctrineDigest
    ) {
        Objects.requireNonNull(agent, "agent is required");
        if (localInstanceId == null || localInstanceId.isBlank()) {
            throw new IllegalArgumentException("localInstanceId must not be blank");
        }
        if (requiredDoctrineDigest == null || requiredDoctrineDigest.isBlank()) {
            throw new IllegalArgumentException("requiredDoctrineDigest must not be blank");
        }

        if (acknowledgment == null) {
            return DoctrineCheckResult.refused(
                    CODE_UNACKNOWLEDGED,
                    "Pre-admission doctrine acknowledgment is missing for agent " + agent.agentId()
            );
        }
        if (!acknowledgment.agentId().equals(agent.agentId())) {
            return DoctrineCheckResult.refused(
                    CODE_UNACKNOWLEDGED,
                    "Doctrine acknowledgment belongs to a different agent"
            );
        }
        if (!acknowledgment.targetInstanceId().equals(localInstanceId)) {
            return DoctrineCheckResult.refused(
                    CODE_TARGET_MISMATCH,
                    "Doctrine acknowledgment targets " + acknowledgment.targetInstanceId()
                            + " instead of " + localInstanceId
            );
        }
        if (!acknowledgment.doctrineDigest().equals(requiredDoctrineDigest)) {
            return DoctrineCheckResult.refused(
                    CODE_DIGEST_MISMATCH,
                    "Doctrine acknowledgment digest does not match destination required doctrine"
            );
        }
        return DoctrineCheckResult.verified(
                "Pre-admission doctrine verified for instance " + localInstanceId
        );
    }
}
