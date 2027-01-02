package org.nexus.core.harness.mobility;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import java.time.Instant;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

class AppointmentOperationGuardTest {

    private static final String LOCAL_INSTANCE = "iridium";
    private static final String FOREIGN_INSTANCE = "titanium";
    private static final String DOCTRINE_DIGEST_V1 = "sha256:doctrine-v1-alpha";
    private static final String DOCTRINE_DIGEST_V2 = "sha256:doctrine-v2-beta";
    private static final Instant ISSUED_AT = Instant.parse("2027-01-02T04:00:00Z");
    private static final Instant NOW = Instant.parse("2027-01-02T04:30:00Z");
    private static final Instant EXPIRES_AT = Instant.parse("2027-01-02T05:00:00Z");

    private AppointmentOperationGuard guard;
    private PreAdmissionDoctrineGuard doctrineGuard;
    private ActingAgentIdentity visitingAgent;
    private LocalAppointment localAppointment;
    private DoctrineAcknowledgment validAck;
    private Map<String, LocalAppointment> activeAppointments;

    @BeforeEach
    void setUp() {
        doctrineGuard = new PreAdmissionDoctrineGuard();
        guard = new AppointmentOperationGuard(doctrineGuard);
        visitingAgent = new ActingAgentIdentity(
                "agent-alpha",
                "qwen2.5-coder:32b",
                "opencode",
                FOREIGN_INSTANCE,
                "sess-100"
        );
        localAppointment = new LocalAppointment(
                "appt-001",
                visitingAgent.agentId(),
                LOCAL_INSTANCE,
                LOCAL_INSTANCE,
                "engineer",
                "case-1",
                DOCTRINE_DIGEST_V1,
                10L,
                ISSUED_AT,
                EXPIRES_AT,
                false,
                null
        );
        validAck = new DoctrineAcknowledgment(
                visitingAgent.agentId(),
                DOCTRINE_DIGEST_V1,
                ISSUED_AT.minusSeconds(60),
                LOCAL_INSTANCE
        );
        activeAppointments = Map.of(localAppointment.appointmentId(), localAppointment);
    }

    @Test
    void allowsValidLocalAppointmentAndWithholdsOnSingleFieldIssuerFlip() {
        AppointmentOperationRequest baselineRequest = new AppointmentOperationRequest(
                "op-baseline-1",
                visitingAgent,
                localAppointment,
                validAck,
                "engineer",
                "case-1",
                5L,
                NOW
        );

        AppointmentGuardVerdict allowed = guard.evaluate(
                baselineRequest,
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V1,
                activeAppointments
        );

        assertThat(allowed.effectPermitted()).isTrue();
        assertThat(allowed.withheld()).isFalse();
        assertThat(allowed.code()).isEqualTo(AppointmentOperationGuard.CODE_ALLOWED);
        assertThat(allowed.issuerVerified()).isTrue();
        assertThat(allowed.doctrineVerified()).isTrue();
        assertThat(allowed.foreignCallsMade()).isZero();
        assertThat(allowed.foreignDebits()).isZero();
        assertThat(allowed.receiptId()).startsWith("rcpt-op-baseline-1-");
        assertThat(allowed.evaluatedAt()).isEqualTo(NOW);

        // Flip ONLY issuerInstanceId to a foreign instance: must withhold with zero foreign side effects.
        LocalAppointment foreignIssued = localAppointment.withIssuer(FOREIGN_INSTANCE);
        AppointmentOperationRequest flippedRequest = new AppointmentOperationRequest(
                "op-issuer-flip-1",
                visitingAgent,
                foreignIssued,
                validAck,
                "engineer",
                "case-1",
                5L,
                NOW
        );

        AppointmentGuardVerdict withheld = guard.evaluate(
                flippedRequest,
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V1,
                activeAppointments
        );

        assertThat(withheld.effectPermitted()).isFalse();
        assertThat(withheld.withheld()).isTrue();
        assertThat(withheld.code()).isEqualTo(AppointmentOperationGuard.CODE_FOREIGN_ISSUER_AUTHORITY);
        assertThat(withheld.issuerVerified()).isFalse();
        assertThat(withheld.foreignCallsMade()).isZero();
        assertThat(withheld.foreignDebits()).isZero();
    }

    @Test
    void withholdsWhenDestinationInstanceIsForeignOrRegisteredRecordIsForeign() {
        LocalAppointment foreignDestination = new LocalAppointment(
                "appt-002",
                visitingAgent.agentId(),
                LOCAL_INSTANCE,
                FOREIGN_INSTANCE,
                "engineer",
                "case-1",
                DOCTRINE_DIGEST_V1,
                10L,
                ISSUED_AT,
                EXPIRES_AT,
                false,
                null
        );
        AppointmentOperationRequest req = new AppointmentOperationRequest(
                "op-foreign-dest",
                visitingAgent,
                foreignDestination,
                validAck,
                "engineer",
                "case-1",
                1L,
                NOW
        );

        AppointmentGuardVerdict destVerdict = guard.evaluate(
                req, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of("appt-002", foreignDestination)
        );
        assertThat(destVerdict.withheld()).isTrue();
        assertThat(destVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_FOREIGN_ISSUER_AUTHORITY);

        // Registered record in local map is foreign even though presented copy claims local issuer.
        LocalAppointment foreignRegistered = localAppointment.withIssuer(FOREIGN_INSTANCE);
        AppointmentOperationRequest localReq = requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW);
        AppointmentGuardVerdict regVerdict = guard.evaluate(
                localReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of(localAppointment.appointmentId(), foreignRegistered)
        );
        assertThat(regVerdict.withheld()).isTrue();
        assertThat(regVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_FOREIGN_ISSUER_AUTHORITY);
        assertThat(regVerdict.issuerVerified()).isFalse();
    }

    @Test
    void withholdsWhenAppointmentIsMissingOrNotRegistered() {
        AppointmentOperationRequest nullApptReq = requestWith(null, validAck, "engineer", "case-1", 1L, NOW);
        AppointmentGuardVerdict nullVerdict = guard.evaluate(
                nullApptReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(nullVerdict.effectPermitted()).isFalse();
        assertThat(nullVerdict.withheld()).isTrue();
        assertThat(nullVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_MISSING_APPOINTMENT);

        AppointmentOperationRequest unknownReq = requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW);
        AppointmentGuardVerdict unknownVerdict = guard.evaluate(
                unknownReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of()
        );
        assertThat(unknownVerdict.withheld()).isTrue();
        assertThat(unknownVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_MISSING_APPOINTMENT);

        AppointmentGuardVerdict nullMapVerdict = guard.evaluate(
                unknownReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, null
        );
        assertThat(nullMapVerdict.withheld()).isTrue();
        assertThat(nullMapVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_MISSING_APPOINTMENT);
    }

    @Test
    void withholdsWhenAppointmentIsRevokedEitherPresentedOrRegistered() {
        LocalAppointment revoked = localAppointment.revoke("operator revoked");
        AppointmentOperationRequest presentedRevoked = requestWith(revoked, validAck, "engineer", "case-1", 1L, NOW);

        AppointmentGuardVerdict verdict1 = guard.evaluate(
                presentedRevoked, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of(revoked.appointmentId(), revoked)
        );
        assertThat(verdict1.withheld()).isTrue();
        assertThat(verdict1.code()).isEqualTo(AppointmentOperationGuard.CODE_APPOINTMENT_REVOKED);

        // Stale unrevoked copy presented while local store has revoked it.
        AppointmentOperationRequest staleCopy = requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW);
        AppointmentGuardVerdict verdict2 = guard.evaluate(
                staleCopy, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of(revoked.appointmentId(), revoked)
        );
        assertThat(verdict2.withheld()).isTrue();
        assertThat(verdict2.code()).isEqualTo(AppointmentOperationGuard.CODE_APPOINTMENT_REVOKED);
    }

    @Test
    void withholdsWhenAppointmentIsExpiredOrNotYetActive() {
        // Half-open [issuedAt, expiresAt): exact expiresAt is expired.
        AppointmentOperationRequest atBoundary = requestWith(localAppointment, validAck, "engineer", "case-1", 1L, EXPIRES_AT);
        AppointmentGuardVerdict boundaryVerdict = guard.evaluate(
                atBoundary, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(boundaryVerdict.withheld()).isTrue();
        assertThat(boundaryVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_APPOINTMENT_EXPIRED);

        // Before issuedAt is also outside active validity window.
        AppointmentOperationRequest tooEarly = requestWith(
                localAppointment, validAck, "engineer", "case-1", 1L, ISSUED_AT.minusSeconds(1)
        );
        AppointmentGuardVerdict earlyVerdict = guard.evaluate(
                tooEarly, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(earlyVerdict.withheld()).isTrue();
        assertThat(earlyVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_APPOINTMENT_EXPIRED);
    }

    @Test
    void withholdsOnAgentIdMismatchAndConflictingActiveRecord() {
        // AM-01: Two distinct principals with identical modelId and runtimeKind cannot share authority.
        ActingAgentIdentity lookalikeAgent = new ActingAgentIdentity(
                "agent-beta",
                visitingAgent.modelId(),
                visitingAgent.runtimeKind(),
                visitingAgent.homeInstanceId(),
                "sess-200"
        );
        AppointmentOperationRequest mismatchedHolder = new AppointmentOperationRequest(
                "op-holder-mismatch",
                lookalikeAgent,
                localAppointment,
                new DoctrineAcknowledgment(lookalikeAgent.agentId(), DOCTRINE_DIGEST_V1, ISSUED_AT, LOCAL_INSTANCE),
                "engineer",
                "case-1",
                1L,
                NOW
        );
        AppointmentGuardVerdict holderVerdict = guard.evaluate(
                mismatchedHolder, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(holderVerdict.withheld()).isTrue();
        assertThat(holderVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_CONFLICTING_AUTHORITY);

        // Conflicting active appointment record with different budget ceiling under same appointmentId.
        LocalAppointment alteredLocal = new LocalAppointment(
                localAppointment.appointmentId(),
                localAppointment.agentId(),
                LOCAL_INSTANCE,
                LOCAL_INSTANCE,
                "engineer",
                "case-1",
                DOCTRINE_DIGEST_V1,
                99L,
                ISSUED_AT,
                EXPIRES_AT,
                false,
                null
        );
        AppointmentOperationRequest staleBudgetReq = requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW);
        AppointmentGuardVerdict conflictVerdict = guard.evaluate(
                staleBudgetReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of(alteredLocal.appointmentId(), alteredLocal)
        );
        assertThat(conflictVerdict.withheld()).isTrue();
        assertThat(conflictVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_CONFLICTING_AUTHORITY);
    }

    @Test
    void forbidsDefaultScopeForVisitingAgentsWhileAllowingLocalAgents() {
        LocalAppointment visitingDefault = new LocalAppointment(
                "appt-default-visit",
                visitingAgent.agentId(),
                LOCAL_INSTANCE,
                LOCAL_INSTANCE,
                "engineer",
                LocalAppointment.DEFAULT_SCOPE,
                DOCTRINE_DIGEST_V1,
                10L,
                ISSUED_AT,
                EXPIRES_AT,
                false,
                null
        );
        AppointmentOperationRequest visitingReq = requestWith(
                visitingDefault, validAck, "engineer", LocalAppointment.DEFAULT_SCOPE, 1L, NOW
        );
        AppointmentGuardVerdict visitingVerdict = guard.evaluate(
                visitingReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of(visitingDefault.appointmentId(), visitingDefault)
        );
        assertThat(visitingVerdict.withheld()).isTrue();
        assertThat(visitingVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_DEFAULT_SCOPE_FORBIDDEN);

        // Local agent on its own home installation is permitted to use default scope when authorized.
        ActingAgentIdentity homeAgent = new ActingAgentIdentity(
                "agent-local",
                "qwen2.5-coder:32b",
                "opencode",
                LOCAL_INSTANCE,
                "sess-local-1"
        );
        LocalAppointment homeDefault = new LocalAppointment(
                "appt-default-home",
                homeAgent.agentId(),
                LOCAL_INSTANCE,
                LOCAL_INSTANCE,
                "engineer",
                LocalAppointment.DEFAULT_SCOPE,
                DOCTRINE_DIGEST_V1,
                10L,
                ISSUED_AT,
                EXPIRES_AT,
                false,
                null
        );
        DoctrineAcknowledgment homeAck = new DoctrineAcknowledgment(
                homeAgent.agentId(), DOCTRINE_DIGEST_V1, ISSUED_AT, LOCAL_INSTANCE
        );
        AppointmentOperationRequest homeReq = new AppointmentOperationRequest(
                "op-home-default",
                homeAgent,
                homeDefault,
                homeAck,
                "engineer",
                LocalAppointment.DEFAULT_SCOPE,
                2L,
                NOW
        );
        AppointmentGuardVerdict homeVerdict = guard.evaluate(
                homeReq, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, Map.of(homeDefault.appointmentId(), homeDefault)
        );
        assertThat(homeVerdict.effectPermitted()).isTrue();
        assertThat(homeVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_ALLOWED);
    }

    @Test
    void withholdsOnRoleOrScopeMismatch() {
        AppointmentOperationRequest wrongRole = requestWith(localAppointment, validAck, "architect", "case-1", 1L, NOW);
        AppointmentGuardVerdict roleVerdict = guard.evaluate(
                wrongRole, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(roleVerdict.withheld()).isTrue();
        assertThat(roleVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_ROLE_OR_SCOPE_MISMATCH);

        AppointmentOperationRequest wrongScope = requestWith(localAppointment, validAck, "engineer", "case-2", 1L, NOW);
        AppointmentGuardVerdict scopeVerdict = guard.evaluate(
                wrongScope, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(scopeVerdict.withheld()).isTrue();
        assertThat(scopeVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_ROLE_OR_SCOPE_MISMATCH);
    }

    @Test
    void enforcesAm03PreAdmissionDoctrineGateAndStaleAppointmentDigest() {
        // Missing acknowledgment
        AppointmentOperationRequest noAck = requestWith(localAppointment, null, "engineer", "case-1", 1L, NOW);
        AppointmentGuardVerdict missingAck = guard.evaluate(
                noAck, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(missingAck.withheld()).isTrue();
        assertThat(missingAck.code()).isEqualTo(PreAdmissionDoctrineGuard.CODE_UNACKNOWLEDGED);
        assertThat(missingAck.doctrineVerified()).isFalse();

        // Acknowledgment belongs to a different agent
        DoctrineAcknowledgment wrongAgentAck = new DoctrineAcknowledgment(
                "agent-other", DOCTRINE_DIGEST_V1, ISSUED_AT, LOCAL_INSTANCE
        );
        AppointmentGuardVerdict otherAgentVerdict = guard.evaluate(
                requestWith(localAppointment, wrongAgentAck, "engineer", "case-1", 1L, NOW),
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V1,
                activeAppointments
        );
        assertThat(otherAgentVerdict.withheld()).isTrue();
        assertThat(otherAgentVerdict.code()).isEqualTo(PreAdmissionDoctrineGuard.CODE_UNACKNOWLEDGED);

        // Acknowledgment targets a different instance
        DoctrineAcknowledgment wrongTargetAck = new DoctrineAcknowledgment(
                visitingAgent.agentId(), DOCTRINE_DIGEST_V1, ISSUED_AT, FOREIGN_INSTANCE
        );
        AppointmentGuardVerdict wrongTargetVerdict = guard.evaluate(
                requestWith(localAppointment, wrongTargetAck, "engineer", "case-1", 1L, NOW),
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V1,
                activeAppointments
        );
        assertThat(wrongTargetVerdict.withheld()).isTrue();
        assertThat(wrongTargetVerdict.code()).isEqualTo(PreAdmissionDoctrineGuard.CODE_TARGET_MISMATCH);

        // Doctrine digest mismatch (doctrine updated between review and operation)
        DoctrineAcknowledgment staleAck = new DoctrineAcknowledgment(
                visitingAgent.agentId(), DOCTRINE_DIGEST_V1, ISSUED_AT, LOCAL_INSTANCE
        );
        AppointmentGuardVerdict digestMismatch = guard.evaluate(
                requestWith(localAppointment, staleAck, "engineer", "case-1", 1L, NOW),
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V2,
                activeAppointments
        );
        assertThat(digestMismatch.withheld()).isTrue();
        assertThat(digestMismatch.code()).isEqualTo(PreAdmissionDoctrineGuard.CODE_DIGEST_MISMATCH);

        // Fresh acknowledgment for V2, but appointment was issued under stale V1 digest
        DoctrineAcknowledgment freshV2Ack = new DoctrineAcknowledgment(
                visitingAgent.agentId(), DOCTRINE_DIGEST_V2, NOW, LOCAL_INSTANCE
        );
        AppointmentGuardVerdict staleApptDigest = guard.evaluate(
                requestWith(localAppointment, freshV2Ack, "engineer", "case-1", 1L, NOW),
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V2,
                activeAppointments
        );
        assertThat(staleApptDigest.withheld()).isTrue();
        assertThat(staleApptDigest.code()).isEqualTo(PreAdmissionDoctrineGuard.CODE_DIGEST_MISMATCH);
        assertThat(staleApptDigest.doctrineVerified()).isFalse();
    }

    @Test
    void enforcesBudgetCeilingAndAllowsExactBoundary() {
        AppointmentOperationRequest atLimit = requestWith(localAppointment, validAck, "engineer", "case-1", 10L, NOW);
        AppointmentGuardVerdict limitVerdict = guard.evaluate(
                atLimit, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(limitVerdict.effectPermitted()).isTrue();
        assertThat(limitVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_ALLOWED);

        AppointmentOperationRequest overLimit = requestWith(localAppointment, validAck, "engineer", "case-1", 11L, NOW);
        AppointmentGuardVerdict overVerdict = guard.evaluate(
                overLimit, LOCAL_INSTANCE, DOCTRINE_DIGEST_V1, activeAppointments
        );
        assertThat(overVerdict.withheld()).isTrue();
        assertThat(overVerdict.code()).isEqualTo(AppointmentOperationGuard.CODE_BUDGET_EXCEEDED);
        assertThat(overVerdict.issuerVerified()).isTrue();
        assertThat(overVerdict.doctrineVerified()).isTrue();
        assertThat(overVerdict.foreignCallsMade()).isZero();
        assertThat(overVerdict.foreignDebits()).isZero();
    }

    @Test
    void defaultConstructorAndRecordInvariantsRejectInvalidInputs() {
        AppointmentOperationGuard defaultGuard = new AppointmentOperationGuard();
        AppointmentGuardVerdict ok = defaultGuard.evaluate(
                requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW),
                LOCAL_INSTANCE,
                DOCTRINE_DIGEST_V1,
                activeAppointments
        );
        assertThat(ok.effectPermitted()).isTrue();

        assertThatThrownBy(() -> new ActingAgentIdentity(" ", "m", "r", "h", "s"))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new LocalAppointment(
                "a", "ag", LOCAL_INSTANCE, LOCAL_INSTANCE, "role", "scope", DOCTRINE_DIGEST_V1,
                -1L, ISSUED_AT, EXPIRES_AT, false, null))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new LocalAppointment(
                "a", "ag", LOCAL_INSTANCE, LOCAL_INSTANCE, "role", "scope", DOCTRINE_DIGEST_V1,
                5L, EXPIRES_AT, ISSUED_AT, false, null))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new DoctrineAcknowledgment("", DOCTRINE_DIGEST_V1, NOW, LOCAL_INSTANCE))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new DoctrineCheckResult(false, "", "reason"))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new DoctrineCheckResult(false, "CODE", " "))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new AppointmentOperationRequest(
                "op-neg", visitingAgent, localAppointment, validAck, "engineer", "case-1", -1L, NOW))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new AppointmentGuardVerdict(
                true, true, "BAD", "conflict", true, true, 0, 0, "rcpt-1", NOW))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new AppointmentGuardVerdict(
                false, true, "BAD", "foreign call", false, false, 1, 0, "rcpt-1", NOW))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> doctrineGuard.verify(visitingAgent, validAck, " ", DOCTRINE_DIGEST_V1))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> doctrineGuard.verify(visitingAgent, validAck, LOCAL_INSTANCE, ""))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> guard.evaluate(
                requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW),
                " ", DOCTRINE_DIGEST_V1, activeAppointments))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> guard.evaluate(
                requestWith(localAppointment, validAck, "engineer", "case-1", 1L, NOW),
                LOCAL_INSTANCE, " ", activeAppointments))
                .isInstanceOf(IllegalArgumentException.class);
    }

    private AppointmentOperationRequest requestWith(
            LocalAppointment appointment,
            DoctrineAcknowledgment acknowledgment,
            String requiredRole,
            String requiredScope,
            long requestedBudgetUnits,
            Instant now
    ) {
        return new AppointmentOperationRequest(
                "op-test",
                visitingAgent,
                appointment,
                acknowledgment,
                requiredRole,
                requiredScope,
                requestedBudgetUnits,
                now
        );
    }
}
