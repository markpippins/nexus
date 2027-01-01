package org.nexus.correspondence;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.PostgresCorrespondenceService;
import org.nexus.correspondence.model.CorrespondenceModels.*;
import org.postgresql.ds.PGSimpleDataSource;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.*;

/** Run with bin/test-correspondence-postgres.sh, which provisions a disposable PostgreSQL 17. */
class CorrespondencePostgresIT {
    @TempDir Path temp;

    private final PGSimpleDataSource db = new PGSimpleDataSource();

    private static Envelope report(String id, int value) {
        return new Envelope("v1","probe",id,"titanium","2026-12-31T00:00:00Z",
                Kind.observation_report,"internal",null,null,null, Map.of("value",value));
    }

    private int count(String query) throws Exception {
        try (var conn = db.getConnection(); var st = conn.createStatement(); var rs = st.executeQuery(query)) {
            assertTrue(rs.next());
            return rs.getInt(1);
        }
    }

    private PostgresCorrespondenceService restart() {
        return new PostgresCorrespondenceService(db,temp.resolve("state.json"),null,false);
    }

    @Test void importReplayRollbackAndConcurrency() throws Exception {
        db.setServerNames(new String[]{"127.0.0.1"});
        db.setPortNumbers(new int[]{Integer.parseInt(System.getenv("CORRESPONDENCE_TEST_PORT"))});
        db.setDatabaseName("postgres");
        db.setUser("gestalt_app");
        db.setPassword(System.getenv("CORRESPONDENCE_TEST_PASSWORD"));
        Path legacy = temp.resolve("state.json");
        assertThrows(IllegalStateException.class, this::restart);
        Files.writeString(legacy, "{\"messages\":[]}");
        assertThrows(IllegalStateException.class, () -> new PostgresCorrespondenceService(db,legacy,legacy,false));
        assertThrows(IllegalStateException.class, () -> new PostgresCorrespondenceService(db,legacy,null,true));
        assertEquals(0,count("select count(*) from correspondence.jvm_state"));
        Files.delete(legacy);
        var old = new CorrespondenceService("titanium",262144,legacy);
        Receipt original = old.intake(report("imported",1),"probe","file");
        var one = new PostgresCorrespondenceService(db,legacy,legacy,false);
        assertEquals(original,one.receipt(original.receiptId(),"probe"));
        var two = new PostgresCorrespondenceService(db,legacy,legacy,false);
        assertEquals(original.correspondenceId(), two.intake(report("imported",1),"probe","mcp").correspondenceId());
        assertEquals(2,one.receipt(original.receiptId(),"probe").deliveryCount());
        assertThrows(CorrespondenceService.Rejected.class, () -> one.receipt(original.receiptId(),"other"));
        Files.writeString(legacy,"[]");
        assertThrows(IllegalStateException.class, () -> new PostgresCorrespondenceService(db,legacy,legacy,false));
        assertEquals(1,restart().receipts().size());
        var rejected = assertThrows(CorrespondenceService.Rejected.class,
                () -> one.intake(report("imported",2),"probe","rest"));
        assertEquals("COLLISION_QUARANTINED",rejected.getMessage());
        assertEquals(1,restart().collisionCount());
        assertEquals(1,count("select count(*) from correspondence.collision_quarantine"));

        // Violate the last V250 insert after message and receipt inserts.
        var error = assertThrows(CorrespondenceService.Rejected.class,
                () -> one.intake(report("new",1),"probe","invalid"));
        assertEquals("CORRESPONDENCE_DURABILITY_FAILURE",error.getMessage());
        assertEquals(1,count("select count(*) from correspondence.messages"));
        assertEquals(1,count("select count(*) from correspondence.receipts"));
        assertEquals(1,one.receipts().size());

        var gate = new CountDownLatch(1);
        try (var pool = Executors.newFixedThreadPool(2)) {
            var a = pool.submit(() -> { gate.await(); return one.intake(report("new",1),"probe","mcp"); });
            var b = pool.submit(() -> { gate.await(); return two.intake(report("new",1),"probe","rest"); });
            gate.countDown();
            var first = a.get(10,TimeUnit.SECONDS);
            var second = b.get(10,TimeUnit.SECONDS);
            assertEquals(first.correspondenceId(),second.correspondenceId());
            assertNotEquals(first.replayed(),second.replayed());
            assertEquals(2,restart().receipt(first.receiptId(),"probe").deliveryCount());
        }
        assertEquals(2,count("select count(*) from correspondence.messages"));
        assertEquals(2,count("select count(*) from correspondence.receipts"));
        assertEquals(4,count("select count(*) from correspondence.delivery_attempts"));
        assertEquals(0,count("select has_table_privilege(current_user,'correspondence.jvm_state','UPDATE')::int"));
        assertEquals(0,count("select has_table_privilege(current_user,'correspondence.messages','DELETE')::int"));
        var finding = one.refer(new ReferralRequest("o","s","f","p","contract_violation","m","path","root","bad",null,false));
        two.reassess(finding.findingKey(),"reviewer","evidence");
        one.close(finding.findingKey(),"reviewer","evidence");
        assertTrue(restart().findings().get(finding.findingKey()).closed());
        var item = new ManifestItem("peer","x","specification",1,"v1","absent",true,List.of(),true,null);
        var pkg = new PackageRequest("pkg","peer","2027-01-01T00:00:00Z","v1","invalid",List.of(item));
        one.ingest(pkg,"peer");
        two.adopt("peer","pkg",false);
        assertEquals("declined",restart().ingest(pkg,"peer").localAdoptionStatus());
    }
}
