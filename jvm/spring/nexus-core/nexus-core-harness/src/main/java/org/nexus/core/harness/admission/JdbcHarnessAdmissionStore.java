package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.ExecutionMode;
import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobState;
import org.nexus.core.harness.contract.HarnessStreamEvent;
import org.nexus.core.harness.contract.JobBudget;
import org.nexus.core.harness.contract.ProviderClass;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.sql.Timestamp;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Objects;
import java.util.Optional;

/**
 * Pure-JDBC implementation of {@link HarnessAdmissionStore} using portable ANSI SQL
 * over {@link DataSource} (compatible with PostgreSQL and H2, zero extra Spring JDBC dependency).
 */
public class JdbcHarnessAdmissionStore implements HarnessAdmissionStore {

    private final DataSource dataSource;

    public JdbcHarnessAdmissionStore(DataSource dataSource) {
        this.dataSource = Objects.requireNonNull(dataSource, "dataSource is required");
    }

    /** Creates the portable schema tables if they do not yet exist. */
    public void initializeSchema() {
        try (Connection conn = dataSource.getConnection(); Statement st = conn.createStatement()) {
            st.execute("""
                    CREATE TABLE IF NOT EXISTS harness_leases (
                        issuer VARCHAR(128) NOT NULL,
                        lease_id VARCHAR(128) NOT NULL,
                        role VARCHAR(128) NOT NULL,
                        scope VARCHAR(128) NOT NULL,
                        holder VARCHAR(128) NOT NULL,
                        remaining_units INT NOT NULL,
                        max_concurrent INT NOT NULL,
                        expires_at TIMESTAMP NOT NULL,
                        revoked BOOLEAN NOT NULL,
                        PRIMARY KEY (issuer, lease_id)
                    )
                    """);
            st.execute("""
                    CREATE TABLE IF NOT EXISTS harness_jobs (
                        issuer VARCHAR(128) NOT NULL,
                        job_id VARCHAR(128) NOT NULL,
                        idempotency_key VARCHAR(256) NOT NULL,
                        contract_version VARCHAR(32) NOT NULL,
                        acting_instance VARCHAR(128) NOT NULL,
                        role VARCHAR(128) NOT NULL,
                        scope VARCHAR(128) NOT NULL,
                        lease_id VARCHAR(128) NOT NULL,
                        mode VARCHAR(64) NOT NULL,
                        state VARCHAR(32) NOT NULL,
                        resolved_model_id VARCHAR(256),
                        resolved_provider_id VARCHAR(256),
                        provider_class VARCHAR(64),
                        policy_revision VARCHAR(128),
                        input_digest VARCHAR(128) NOT NULL,
                        max_duration_ms BIGINT NOT NULL,
                        max_tokens INT NOT NULL,
                        max_cost_micros BIGINT NOT NULL,
                        max_lease_units INT NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        updated_at TIMESTAMP NOT NULL,
                        deadline_at TIMESTAMP NOT NULL,
                        attempt_count INT NOT NULL,
                        terminal_reason VARCHAR(512),
                        PRIMARY KEY (issuer, job_id),
                        UNIQUE (issuer, idempotency_key)
                    )
                    """);
            st.execute("""
                    CREATE TABLE IF NOT EXISTS harness_events (
                        issuer VARCHAR(128) NOT NULL,
                        job_id VARCHAR(128) NOT NULL,
                        sequence_num BIGINT NOT NULL,
                        contract_version VARCHAR(32) NOT NULL,
                        event_type VARCHAR(64) NOT NULL,
                        state VARCHAR(32) NOT NULL,
                        detail VARCHAR(512) NOT NULL,
                        occurred_at TIMESTAMP NOT NULL,
                        PRIMARY KEY (issuer, job_id, sequence_num)
                    )
                    """);
            st.execute("""
                    CREATE TABLE IF NOT EXISTS harness_receipts (
                        receipt_id VARCHAR(128) PRIMARY KEY,
                        contract_version VARCHAR(32) NOT NULL,
                        issuer VARCHAR(128) NOT NULL,
                        job_id VARCHAR(128) NOT NULL,
                        idempotency_key VARCHAR(256) NOT NULL,
                        acting_instance VARCHAR(128) NOT NULL,
                        role VARCHAR(128) NOT NULL,
                        scope VARCHAR(128) NOT NULL,
                        outcome_state VARCHAR(32) NOT NULL,
                        reason_code VARCHAR(64) NOT NULL,
                        reason_detail VARCHAR(512) NOT NULL,
                        provider_class VARCHAR(64),
                        resolved_model_id VARCHAR(256),
                        policy_revision VARCHAR(128),
                        input_digest VARCHAR(128) NOT NULL,
                        lease_units_debited INT NOT NULL,
                        elapsed_ms BIGINT NOT NULL,
                        recorded_at TIMESTAMP NOT NULL
                    )
                    """);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to initialize harness JDBC schema", e);
        }
    }

    @Override
    public synchronized void registerLease(RoleLease lease) {
        Objects.requireNonNull(lease, "lease is required");
        try (Connection conn = dataSource.getConnection()) {
            int updated;
            try (PreparedStatement ps = conn.prepareStatement("""
                    UPDATE harness_leases
                    SET role = ?, scope = ?, holder = ?, remaining_units = ?,
                        max_concurrent = ?, expires_at = ?, revoked = ?
                    WHERE issuer = ? AND lease_id = ?
                    """)) {
                ps.setString(1, lease.role());
                ps.setString(2, lease.scope());
                ps.setString(3, lease.holder());
                ps.setInt(4, lease.remainingUnits());
                ps.setInt(5, lease.maxConcurrent());
                ps.setTimestamp(6, Timestamp.from(lease.expiresAt()));
                ps.setBoolean(7, lease.revoked());
                ps.setString(8, lease.issuer());
                ps.setString(9, lease.leaseId());
                updated = ps.executeUpdate();
            }
            if (updated == 0) {
                try (PreparedStatement ps = conn.prepareStatement("""
                        INSERT INTO harness_leases
                            (issuer, lease_id, role, scope, holder, remaining_units, max_concurrent, expires_at, revoked)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """)) {
                    ps.setString(1, lease.issuer());
                    ps.setString(2, lease.leaseId());
                    ps.setString(3, lease.role());
                    ps.setString(4, lease.scope());
                    ps.setString(5, lease.holder());
                    ps.setInt(6, lease.remainingUnits());
                    ps.setInt(7, lease.maxConcurrent());
                    ps.setTimestamp(8, Timestamp.from(lease.expiresAt()));
                    ps.setBoolean(9, lease.revoked());
                    ps.executeUpdate();
                }
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to register lease", e);
        }
    }

    @Override
    public Optional<RoleLease> findLease(String issuer, String leaseId) {
        try (Connection conn = dataSource.getConnection()) {
            return findLeaseInternal(conn, issuer, leaseId, false);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to query lease", e);
        }
    }

    @Override
    public Optional<HarnessJobEnvelope> findByJobId(String issuer, String jobId) {
        try (Connection conn = dataSource.getConnection()) {
            return findByJobIdInternal(conn, issuer, jobId);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to query job by id", e);
        }
    }

    @Override
    public Optional<HarnessJobEnvelope> findByIdempotencyKey(String issuer, String idempotencyKey) {
        try (Connection conn = dataSource.getConnection()) {
            return findByIdempotencyKeyInternal(conn, issuer, idempotencyKey);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to query job by idempotency key", e);
        }
    }

    @Override
    public List<HarnessJobEnvelope> listJobs(String issuer) {
        List<HarnessJobEnvelope> result = new ArrayList<>();
        try (Connection conn = dataSource.getConnection();
             PreparedStatement ps = conn.prepareStatement(
                     "SELECT * FROM harness_jobs WHERE issuer = ? ORDER BY created_at ASC")) {
            ps.setString(1, issuer);
            try (ResultSet rs = ps.executeQuery()) {
                while (rs.next()) {
                    result.add(mapEnvelope(rs));
                }
            }
            return List.copyOf(result);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to list jobs", e);
        }
    }

    @Override
    public List<HarnessStreamEvent> listEvents(String issuer, String jobId, long afterSequence) {
        List<HarnessStreamEvent> result = new ArrayList<>();
        try (Connection conn = dataSource.getConnection();
             PreparedStatement ps = conn.prepareStatement("""
                     SELECT * FROM harness_events
                     WHERE issuer = ? AND job_id = ? AND sequence_num > ?
                     ORDER BY sequence_num ASC
                     """)) {
            ps.setString(1, issuer);
            ps.setString(2, jobId);
            ps.setLong(3, afterSequence);
            try (ResultSet rs = ps.executeQuery()) {
                while (rs.next()) {
                    result.add(mapEvent(rs));
                }
            }
            return List.copyOf(result);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to list events", e);
        }
    }

    @Override
    public List<HarnessEvidenceReceipt> listReceipts(String issuer, String jobId) {
        List<HarnessEvidenceReceipt> result = new ArrayList<>();
        try (Connection conn = dataSource.getConnection();
             PreparedStatement ps = conn.prepareStatement("""
                     SELECT * FROM harness_receipts
                     WHERE issuer = ? AND job_id = ?
                     ORDER BY recorded_at ASC
                     """)) {
            ps.setString(1, issuer);
            ps.setString(2, jobId);
            try (ResultSet rs = ps.executeQuery()) {
                while (rs.next()) {
                    result.add(mapReceipt(rs));
                }
            }
            return List.copyOf(result);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to list receipts", e);
        }
    }

    @Override
    public AdmissionReservationResult atomicReserve(
            HarnessJobEnvelope candidate,
            String requester,
            RunBudgetClock clock,
            HarnessEvidenceReceipt admittedReceipt
    ) {
        try (Connection conn = dataSource.getConnection()) {
            // Serialize every writer for this lease, including other JVMs. Separate reads
            // after the lock must see the previous holder's commit, even for a retry.
            conn.setTransactionIsolation(Connection.TRANSACTION_READ_COMMITTED);
            conn.setAutoCommit(false);
            try {
                RoleLease lease = findLeaseInternal(conn, candidate.issuer(), candidate.leaseId(), true)
                        .orElse(null);
                Instant now = clock.now();
                if (lease == null || !lease.authorizes(candidate, requester, now)) {
                    conn.rollback();
                    return AdmissionReservationResult.leaseInvalid(
                            "Scoped role lease '" + candidate.leaseId() + "' no longer authorizes this job");
                }

                Optional<HarnessJobEnvelope> existing =
                        findByIdempotencyKeyInternal(conn, candidate.issuer(), candidate.idempotencyKey());
                if (existing.isEmpty()) {
                    existing = findByJobIdInternal(conn, candidate.issuer(), candidate.jobId());
                }
                if (existing.isPresent()) {
                    conn.rollback();
                    HarnessJobEnvelope found = existing.get();
                    if (!found.inputDigest().equals(candidate.inputDigest())) {
                        return AdmissionReservationResult.conflict(
                                "Idempotency key '" + candidate.idempotencyKey()
                                        + "' already bound to a different input digest");
                    }
                    return AdmissionReservationResult.reconciled(found);
                }

                int activeCount = countActiveJobsForLease(conn, candidate.issuer(), candidate.leaseId());
                if (activeCount >= lease.maxConcurrent()) {
                    conn.rollback();
                    return AdmissionReservationResult.capacityDenied(
                            "Concurrency limit (" + lease.maxConcurrent()
                                    + ") reached for lease '" + candidate.leaseId() + "'");
                }

                int unitsToDebit = candidate.effectiveBudget().maxLeaseUnits();
                int debited;
                try (PreparedStatement ps = conn.prepareStatement("""
                        UPDATE harness_leases
                        SET remaining_units = remaining_units - ?
                        WHERE issuer = ? AND lease_id = ? AND revoked = FALSE AND remaining_units >= ?
                        """)) {
                    ps.setInt(1, unitsToDebit);
                    ps.setString(2, candidate.issuer());
                    ps.setString(3, candidate.leaseId());
                    ps.setInt(4, unitsToDebit);
                    debited = ps.executeUpdate();
                }
                if (debited == 0) {
                    conn.rollback();
                    return AdmissionReservationResult.capacityDenied(
                            "Insufficient lease units for lease '" + candidate.leaseId() + "'");
                }

                insertEnvelope(conn, candidate);
                insertReceipt(conn, admittedReceipt);
                insertEvent(conn, candidate.issuer(), new HarnessStreamEvent(
                        ContractVersion.CURRENT,
                        candidate.jobId(),
                        1L,
                        "JOB_ACCEPTED",
                        HarnessJobState.ACCEPTED,
                        "Admitted under policy revision " + candidate.policyRevision(),
                        now
                ));

                conn.commit();
                return AdmissionReservationResult.reserved(candidate);
            } catch (Exception ex) {
                conn.rollback();
                throw ex;
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed atomic reservation", e);
        }
    }

    @Override
    public synchronized Optional<HarnessJobEnvelope> transitionState(
            String issuer,
            String jobId,
            HarnessJobState nextState,
            String eventType,
            String reasonCode,
            String reasonDetail,
            Instant now,
            String receiptId
    ) {
        try (Connection conn = dataSource.getConnection()) {
            conn.setAutoCommit(false);
            try {
                Optional<HarnessJobEnvelope> currentOpt = findByJobIdInternal(conn, issuer, jobId);
                if (currentOpt.isEmpty()) {
                    conn.rollback();
                    return Optional.empty();
                }
                HarnessJobEnvelope current = currentOpt.get();
                if (current.state().isTerminal() || !current.state().canTransitionTo(nextState)) {
                    conn.rollback();
                    return Optional.of(current);
                }

                try (PreparedStatement ps = conn.prepareStatement("""
                        UPDATE harness_jobs
                        SET state = ?, updated_at = ?, terminal_reason = ?
                        WHERE issuer = ? AND job_id = ?
                        """)) {
                    ps.setString(1, nextState.name());
                    ps.setTimestamp(2, Timestamp.from(now));
                    ps.setString(3, reasonDetail);
                    ps.setString(4, issuer);
                    ps.setString(5, jobId);
                    ps.executeUpdate();
                }

                long nextSeq = maxEventSequence(conn, issuer, jobId) + 1L;
                insertEvent(conn, issuer, new HarnessStreamEvent(
                        ContractVersion.CURRENT,
                        jobId,
                        nextSeq,
                        eventType,
                        nextState,
                        reasonDetail,
                        now
                ));

                long elapsedMs = Math.max(0L, Duration.between(current.createdAt(), now).toMillis());
                insertReceipt(conn, new HarnessEvidenceReceipt(
                        receiptId,
                        ContractVersion.CURRENT,
                        current.jobId(),
                        current.idempotencyKey(),
                        current.issuer(),
                        current.actingInstance(),
                        current.role(),
                        current.scope(),
                        nextState,
                        reasonCode,
                        reasonDetail,
                        current.providerClass(),
                        current.resolvedModelId(),
                        current.policyRevision(),
                        current.inputDigest(),
                        0,
                        elapsedMs,
                        now
                ));

                conn.commit();
                return Optional.of(current.withState(nextState, now, reasonDetail));
            } catch (Exception ex) {
                conn.rollback();
                throw ex;
            }
        } catch (SQLException e) {
            throw new IllegalStateException("Failed state transition", e);
        }
    }

    @Override
    public void appendReceipt(HarnessEvidenceReceipt receipt) {
        try (Connection conn = dataSource.getConnection()) {
            insertReceipt(conn, receipt);
        } catch (SQLException e) {
            throw new IllegalStateException("Failed to append receipt", e);
        }
    }

    private Optional<RoleLease> findLeaseInternal(Connection conn, String issuer, String leaseId, boolean forUpdate)
            throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(forUpdate
                ? "SELECT * FROM harness_leases WHERE issuer = ? AND lease_id = ? FOR UPDATE"
                : "SELECT * FROM harness_leases WHERE issuer = ? AND lease_id = ?")) {
            ps.setString(1, issuer);
            ps.setString(2, leaseId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? Optional.of(mapLease(rs)) : Optional.empty();
            }
        }
    }

    private Optional<HarnessJobEnvelope> findByJobIdInternal(Connection conn, String issuer, String jobId)
            throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(
                "SELECT * FROM harness_jobs WHERE issuer = ? AND job_id = ?")) {
            ps.setString(1, issuer);
            ps.setString(2, jobId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? Optional.of(mapEnvelope(rs)) : Optional.empty();
            }
        }
    }

    private Optional<HarnessJobEnvelope> findByIdempotencyKeyInternal(
            Connection conn, String issuer, String idempotencyKey) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(
                "SELECT * FROM harness_jobs WHERE issuer = ? AND idempotency_key = ?")) {
            ps.setString(1, issuer);
            ps.setString(2, idempotencyKey);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? Optional.of(mapEnvelope(rs)) : Optional.empty();
            }
        }
    }

    private int countActiveJobsForLease(Connection conn, String issuer, String leaseId) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement("""
                SELECT COUNT(*) FROM harness_jobs
                WHERE issuer = ? AND lease_id = ? AND state IN ('ACCEPTED', 'RUNNING')
                """)) {
            ps.setString(1, issuer);
            ps.setString(2, leaseId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? rs.getInt(1) : 0;
            }
        }
    }

    private long maxEventSequence(Connection conn, String issuer, String jobId) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(
                "SELECT COALESCE(MAX(sequence_num), 0) FROM harness_events WHERE issuer = ? AND job_id = ?")) {
            ps.setString(1, issuer);
            ps.setString(2, jobId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? rs.getLong(1) : 0L;
            }
        }
    }

    private void insertEnvelope(Connection conn, HarnessJobEnvelope candidate) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement("""
                INSERT INTO harness_jobs (
                    issuer, job_id, idempotency_key, contract_version, acting_instance,
                    role, scope, lease_id, mode, state,
                    resolved_model_id, resolved_provider_id, provider_class, policy_revision,
                    input_digest, max_duration_ms, max_tokens, max_cost_micros, max_lease_units,
                    created_at, updated_at, deadline_at, attempt_count, terminal_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """)) {
            ps.setString(1, candidate.issuer());
            ps.setString(2, candidate.jobId());
            ps.setString(3, candidate.idempotencyKey());
            ps.setString(4, candidate.contractVersion());
            ps.setString(5, candidate.actingInstance());
            ps.setString(6, candidate.role());
            ps.setString(7, candidate.scope());
            ps.setString(8, candidate.leaseId());
            ps.setString(9, candidate.mode().name());
            ps.setString(10, candidate.state().name());
            ps.setString(11, candidate.resolvedModelId());
            ps.setString(12, candidate.resolvedProviderId());
            ps.setString(13, candidate.providerClass() != null ? candidate.providerClass().name() : null);
            ps.setString(14, candidate.policyRevision());
            ps.setString(15, candidate.inputDigest());
            ps.setLong(16, candidate.effectiveBudget().maxDurationMs());
            ps.setInt(17, candidate.effectiveBudget().maxTokens());
            ps.setLong(18, candidate.effectiveBudget().maxCostMicros());
            ps.setInt(19, candidate.effectiveBudget().maxLeaseUnits());
            ps.setTimestamp(20, Timestamp.from(candidate.createdAt()));
            ps.setTimestamp(21, Timestamp.from(candidate.updatedAt()));
            ps.setTimestamp(22, Timestamp.from(candidate.deadlineAt()));
            ps.setInt(23, candidate.attemptCount());
            ps.setString(24, candidate.terminalReason());
            ps.executeUpdate();
        }
    }

    private void insertReceipt(Connection conn, HarnessEvidenceReceipt receipt) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement("""
                INSERT INTO harness_receipts (
                    receipt_id, contract_version, issuer, job_id, idempotency_key,
                    acting_instance, role, scope, outcome_state, reason_code,
                    reason_detail, provider_class, resolved_model_id, policy_revision,
                    input_digest, lease_units_debited, elapsed_ms, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """)) {
            ps.setString(1, receipt.receiptId());
            ps.setString(2, receipt.contractVersion());
            ps.setString(3, receipt.issuer());
            ps.setString(4, receipt.jobId());
            ps.setString(5, receipt.idempotencyKey());
            ps.setString(6, receipt.actingInstance());
            ps.setString(7, receipt.role());
            ps.setString(8, receipt.scope());
            ps.setString(9, receipt.outcomeState().name());
            ps.setString(10, receipt.reasonCode());
            ps.setString(11, receipt.reasonDetail());
            ps.setString(12, receipt.providerClass() != null ? receipt.providerClass().name() : null);
            ps.setString(13, receipt.resolvedModelId());
            ps.setString(14, receipt.policyRevision());
            ps.setString(15, receipt.inputDigest());
            ps.setInt(16, receipt.leaseUnitsDebited());
            ps.setLong(17, receipt.elapsedMs());
            ps.setTimestamp(18, Timestamp.from(receipt.recordedAt()));
            ps.executeUpdate();
        }
    }

    private void insertEvent(Connection conn, String issuer, HarnessStreamEvent event) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement("""
                INSERT INTO harness_events (
                    issuer, job_id, sequence_num, contract_version, event_type, state, detail, occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """)) {
            ps.setString(1, issuer);
            ps.setString(2, event.jobId());
            ps.setLong(3, event.sequence());
            ps.setString(4, event.contractVersion());
            ps.setString(5, event.eventType());
            ps.setString(6, event.state().name());
            ps.setString(7, event.detail());
            ps.setTimestamp(8, Timestamp.from(event.occurredAt()));
            ps.executeUpdate();
        }
    }

    private RoleLease mapLease(ResultSet rs) throws SQLException {
        return new RoleLease(
                rs.getString("lease_id"),
                rs.getString("issuer"),
                rs.getString("role"),
                rs.getString("scope"),
                rs.getString("holder"),
                rs.getInt("remaining_units"),
                rs.getInt("max_concurrent"),
                rs.getTimestamp("expires_at").toInstant(),
                rs.getBoolean("revoked")
        );
    }

    private HarnessJobEnvelope mapEnvelope(ResultSet rs) throws SQLException {
        String providerClassRaw = rs.getString("provider_class");
        return new HarnessJobEnvelope(
                rs.getString("contract_version"),
                rs.getString("job_id"),
                rs.getString("idempotency_key"),
                rs.getString("issuer"),
                rs.getString("acting_instance"),
                rs.getString("role"),
                rs.getString("scope"),
                rs.getString("lease_id"),
                ExecutionMode.valueOf(rs.getString("mode")),
                HarnessJobState.valueOf(rs.getString("state")),
                rs.getString("resolved_model_id"),
                rs.getString("resolved_provider_id"),
                providerClassRaw != null ? ProviderClass.valueOf(providerClassRaw) : null,
                rs.getString("policy_revision"),
                rs.getString("input_digest"),
                new JobBudget(
                        rs.getLong("max_duration_ms"),
                        rs.getInt("max_tokens"),
                        rs.getLong("max_cost_micros"),
                        rs.getInt("max_lease_units")
                ),
                rs.getTimestamp("created_at").toInstant(),
                rs.getTimestamp("updated_at").toInstant(),
                rs.getTimestamp("deadline_at").toInstant(),
                rs.getInt("attempt_count"),
                rs.getString("terminal_reason"),
                false
        );
    }

    private HarnessStreamEvent mapEvent(ResultSet rs) throws SQLException {
        return new HarnessStreamEvent(
                rs.getString("contract_version"),
                rs.getString("job_id"),
                rs.getLong("sequence_num"),
                rs.getString("event_type"),
                HarnessJobState.valueOf(rs.getString("state")),
                rs.getString("detail"),
                rs.getTimestamp("occurred_at").toInstant()
        );
    }

    private HarnessEvidenceReceipt mapReceipt(ResultSet rs) throws SQLException {
        String providerClassRaw = rs.getString("provider_class");
        return new HarnessEvidenceReceipt(
                rs.getString("receipt_id"),
                rs.getString("contract_version"),
                rs.getString("job_id"),
                rs.getString("idempotency_key"),
                rs.getString("issuer"),
                rs.getString("acting_instance"),
                rs.getString("role"),
                rs.getString("scope"),
                HarnessJobState.valueOf(rs.getString("outcome_state")),
                rs.getString("reason_code"),
                rs.getString("reason_detail"),
                providerClassRaw != null ? ProviderClass.valueOf(providerClassRaw) : null,
                rs.getString("resolved_model_id"),
                rs.getString("policy_revision"),
                rs.getString("input_digest"),
                rs.getInt("lease_units_debited"),
                rs.getLong("elapsed_ms"),
                rs.getTimestamp("recorded_at").toInstant()
        );
    }
}
