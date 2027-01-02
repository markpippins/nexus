package org.nexus.core.harness.mobility;

import java.time.Instant;
import java.util.Map;
import java.util.Objects;
import java.util.UUID;

/**
 * Isolated operation guard enforcing AM-01, AM-03, and AM-05 authority boundaries
 * without database migrations, foreign network calls, or external coupling.
 *
 * <p>Every evaluation checks local issuance, local active-appointment authority,
 * holder binding, non-default visiting scope, role/scope match, pre-admission
 * doctrine acknowledgment, and budget ceilings. Any missing, foreign, stale,
 * revoked, expired, or conflicting evidence immediately withholds effect.</p>
 */
public final class AppointmentOperationGuard {

    public static final String CODE_ALLOWED = "ALLOWED";
    public static final String CODE_FOREIGN_ISSUER_AUTHORITY = "FOREIGN_ISSUER_AUTHORITY";
    public static final String CODE_MISSING_APPOINTMENT = "MISSING_APPOINTMENT";
    public static final String CODE_APPOINTMENT_REVOKED = "APPOINTMENT_REVOKED";
    public static final String CODE_APPOINTMENT_EXPIRED = "APPOINTMENT_EXPIRED";
    public static final String CODE_CONFLICTING_AUTHORITY = "CONFLICTING_AUTHORITY";
    public static final String CODE_DEFAULT_SCOPE_FORBIDDEN = "DEFAULT_SCOPE_FORBIDDEN";
    public static final String CODE_ROLE_OR_SCOPE_MISMATCH = "ROLE_OR_SCOPE_MISMATCH";
    public static final String CODE_BUDGET_EXCEEDED = "BUDGET_EXCEEDED";

    private final PreAdmissionDoctrineGuard doctrineGuard;

    public AppointmentOperationGuard() {
        this(new PreAdmissionDoctrineGuard());
    }

    public AppointmentOperationGuard(PreAdmissionDoctrineGuard doctrineGuard) {
        this.doctrineGuard = Objects.requireNonNull(doctrineGuard, "doctrineGuard is required");
    }

    /**
     * Evaluates an operation request strictly against local authority state.
     * Performs zero foreign network calls and zero foreign debits.
     */
    public AppointmentGuardVerdict evaluate(
            AppointmentOperationRequest request,
            String localInstanceId,
            String requiredDoctrineDigest,
            Map<String, LocalAppointment> activeAppointmentsById
    ) {
        Objects.requireNonNull(request, "request is required");
        if (localInstanceId == null || localInstanceId.isBlank()) {
            throw new IllegalArgumentException("localInstanceId must not be blank");
        }
        if (requiredDoctrineDigest == null || requiredDoctrineDigest.isBlank()) {
            throw new IllegalArgumentException("requiredDoctrineDigest must not be blank");
        }

        Instant evaluatedAt = request.now();
        String receiptId = "rcpt-" + request.operationId() + "-" + UUID.randomUUID().toString().substring(0, 8);
        LocalAppointment presented = request.appointment();

        if (presented == null) {
            return AppointmentGuardVerdict.withheld(
                    CODE_MISSING_APPOINTMENT,
                    "No local appointment was presented for operation " + request.operationId(),
                    false,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        // AM-05 issuer-flip invariant: destination must be the sole issuer of its appointments.
        if (!presented.issuerInstanceId().equals(localInstanceId)
                || !presented.destinationInstanceId().equals(localInstanceId)) {
            return AppointmentGuardVerdict.withheld(
                    CODE_FOREIGN_ISSUER_AUTHORITY,
                    "Appointment " + presented.appointmentId() + " was issued by "
                            + presented.issuerInstanceId() + " for destination "
                            + presented.destinationInstanceId() + " rather than local instance "
                            + localInstanceId,
                    false,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        LocalAppointment registered = activeAppointmentsById == null
                ? null
                : activeAppointmentsById.get(presented.appointmentId());
        if (registered == null) {
            return AppointmentGuardVerdict.withheld(
                    CODE_MISSING_APPOINTMENT,
                    "Appointment " + presented.appointmentId() + " is not registered on " + localInstanceId,
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (!registered.issuerInstanceId().equals(localInstanceId)
                || !registered.destinationInstanceId().equals(localInstanceId)) {
            return AppointmentGuardVerdict.withheld(
                    CODE_FOREIGN_ISSUER_AUTHORITY,
                    "Registered appointment " + registered.appointmentId()
                            + " does not belong to local instance " + localInstanceId,
                    false,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (presented.revoked() || registered.revoked()) {
            return AppointmentGuardVerdict.withheld(
                    CODE_APPOINTMENT_REVOKED,
                    "Appointment " + presented.appointmentId() + " has been revoked",
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (!registered.equals(presented)) {
            return AppointmentGuardVerdict.withheld(
                    CODE_CONFLICTING_AUTHORITY,
                    "Presented appointment " + presented.appointmentId()
                            + " conflicts with active local appointment record",
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (!presented.agentId().equals(request.agent().agentId())) {
            return AppointmentGuardVerdict.withheld(
                    CODE_CONFLICTING_AUTHORITY,
                    "Appointment " + presented.appointmentId() + " is bound to agent "
                            + presented.agentId() + ", not acting agent " + request.agent().agentId(),
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (!presented.isActiveAt(evaluatedAt)) {
            return AppointmentGuardVerdict.withheld(
                    CODE_APPOINTMENT_EXPIRED,
                    "Appointment " + presented.appointmentId() + " is outside its active validity window",
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (presented.isForbiddenDefaultScopeFor(request.agent())) {
            return AppointmentGuardVerdict.withheld(
                    CODE_DEFAULT_SCOPE_FORBIDDEN,
                    "Visiting agent " + request.agent().agentId()
                            + " cannot hold ambient default scope on " + localInstanceId,
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (!presented.role().equals(request.requiredRole())
                || !presented.scope().equals(request.requiredScope())) {
            return AppointmentGuardVerdict.withheld(
                    CODE_ROLE_OR_SCOPE_MISMATCH,
                    "Appointment role/scope (" + presented.role() + "/" + presented.scope()
                            + ") does not satisfy required (" + request.requiredRole()
                            + "/" + request.requiredScope() + ")",
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        DoctrineCheckResult doctrineCheck = doctrineGuard.verify(
                request.agent(),
                request.acknowledgment(),
                localInstanceId,
                requiredDoctrineDigest
        );
        if (!doctrineCheck.verified()) {
            return AppointmentGuardVerdict.withheld(
                    doctrineCheck.code(),
                    doctrineCheck.reason(),
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (!presented.doctrineDigest().equals(requiredDoctrineDigest)) {
            return AppointmentGuardVerdict.withheld(
                    PreAdmissionDoctrineGuard.CODE_DIGEST_MISMATCH,
                    "Appointment doctrine digest is stale relative to destination required doctrine",
                    true,
                    false,
                    receiptId,
                    evaluatedAt
            );
        }

        if (request.requestedBudgetUnits() > presented.maxBudgetUnits()) {
            return AppointmentGuardVerdict.withheld(
                    CODE_BUDGET_EXCEEDED,
                    "Requested budget " + request.requestedBudgetUnits()
                            + " exceeds appointment ceiling " + presented.maxBudgetUnits(),
                    true,
                    true,
                    receiptId,
                    evaluatedAt
            );
        }

        return AppointmentGuardVerdict.allowed(
                "Local appointment " + presented.appointmentId() + " authorized operation "
                        + request.operationId() + " on " + localInstanceId,
                receiptId,
                evaluatedAt
        );
    }
}
