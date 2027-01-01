package org.nexus.correspondence.core;

import org.nexus.correspondence.model.CorrespondenceModels.*;

import javax.sql.DataSource;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.SQLException;
import java.util.Collection;
import java.util.Map;
import java.util.function.Function;

/**
 * Each request uses a private kernel, hydrated after acquiring the writer lock.
 * No mutable cache survives a rollback or hides a commit from another JVM.
 * Stateless operations (e.g. compare) remain in the kernel.
 */
public final class PostgresCorrespondenceService extends CorrespondenceService {
    private final DataSource source;

    public PostgresCorrespondenceService(DataSource source, Path legacyFile, Path importFile, boolean initializeEmpty) {
        this.source = source;
        transaction(journal -> {
            journal.initialize(legacyFile, importFile, initializeEmpty);
            journal.kernel();
            return null;
        });
    }

    @FunctionalInterface
    private interface Transaction<T> {
        T run(CorrespondenceJournal journal) throws Exception;
    }

    private <T> T transaction(Transaction<T> operation) {
        try (Connection connection = source.getConnection()) {
            // READ COMMITTED gives the query *after* waiting its own fresh snapshot.
            connection.setTransactionIsolation(Connection.TRANSACTION_READ_COMMITTED);
            connection.setAutoCommit(false);
            try {
                try (var statement = connection.createStatement()) {
                    statement.execute("SET LOCAL lock_timeout='5s'");
                    statement.execute("SELECT pg_advisory_xact_lock(250, 251)");
                }
                T result = operation.run(new CorrespondenceJournal(connection));
                connection.commit();
                return result;
            } catch (Exception failure) {
                try {
                    connection.rollback();
                } catch (SQLException rollbackFailure) {
                    failure.addSuppressed(rollbackFailure);
                }
                throw failure;
            }
        } catch (Rejected rejection) {
            throw rejection;
        } catch (Exception failure) {
            var error = new Rejected("CORRESPONDENCE_DURABILITY_FAILURE");
            error.initCause(failure);
            throw error;
        }
    }

    private record Outcome<T>(T answer, Rejected quarantine) {}

    private <T> T apply(Function<CorrespondenceService, T> command) {
        Outcome<T> result = transaction(journal -> {
            var kernel = journal.kernel();
            try {
                T answer = command.apply(kernel);
                journal.flush();
                return new Outcome<>(answer, null);
            } catch (Rejected refusal) {
                if (!"COLLISION_QUARANTINED".equals(refusal.getMessage())
                        && !"PACKAGE_CONFLICT_QUARANTINED".equals(refusal.getMessage())) {
                    throw refusal;
                }
                // Persist the evidence before reporting the protocol-level rejection.
                journal.flush();
                return new Outcome<>(null, refusal);
            }
        });
        if (result.quarantine() != null) throw result.quarantine();
        return result.answer();
    }

    @Override public Receipt intake(Envelope envelope, String caller, String adapter) {
        return apply(k -> k.intake(envelope, caller, adapter));
    }
    @Override public Receipt receipt(String id, String caller) {
        return apply(k -> k.receipt(id, caller));
    }
    @Override public Collection<Receipt> receipts() { return apply(CorrespondenceService::receipts); }
    @Override public int collisionCount() { return apply(CorrespondenceService::collisionCount); }
    @Override public PackageReceipt ingest(PackageRequest request, String caller) {
        return apply(k -> k.ingest(request, caller));
    }
    @Override public PackageReceipt adopt(String source, String id, boolean accepted) {
        return apply(k -> k.adopt(source, id, accepted));
    }
    @Override public PackageReceipt supplement(String source, String id, PackageRequest request) {
        return apply(k -> k.supplement(source, id, request));
    }
    @Override public int packageConflictCount() { return apply(CorrespondenceService::packageConflictCount); }
    @Override public Finding refer(ReferralRequest request) { return apply(k -> k.refer(request)); }
    @Override public Finding reassess(String key, String reviewer, String evidence) {
        return apply(k -> k.reassess(key, reviewer, evidence));
    }
    @Override public Finding close(String key, String reviewer, String evidence) {
        return apply(k -> k.close(key, reviewer, evidence));
    }
    @Override public Map<String, Finding> findings() { return apply(CorrespondenceService::findings); }
}
