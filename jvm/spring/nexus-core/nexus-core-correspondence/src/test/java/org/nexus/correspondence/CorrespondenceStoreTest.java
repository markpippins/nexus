package org.nexus.correspondence;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.correspondence.api.CorrespondenceConfiguration;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.PostgresCorrespondenceService;
import org.springframework.beans.factory.support.DefaultListableBeanFactory;

import javax.sql.DataSource;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.SQLException;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class CorrespondenceStoreTest {
    @TempDir Path temp;

    @Test void fileModeIsDefaultCompatibleAndConflictingOptionsAreRejected() {
        var config = new CorrespondenceConfiguration();
        var providers = new DefaultListableBeanFactory().getBeanProvider(DataSource.class);
        String path = temp.resolve("state.json").toString();
        assertTrue(config.correspondenceService(path,"file","",false,providers).receipts().isEmpty());
        assertThrows(IllegalArgumentException.class, () ->
                config.correspondenceService(path,"postgresql","",false,providers));
        assertThrows(IllegalArgumentException.class, () ->
                config.correspondenceService(path,"file","",true,providers));
        assertThrows(IllegalArgumentException.class, () ->
                config.correspondenceService(path,"file",path,false,providers));
    }

    @Test void missingDatabaseNeverFallsBackToFile() throws Exception {
        var source = mock(DataSource.class);
        when(source.getConnection()).thenThrow(new SQLException("database offline"));
        var file = temp.resolve("state.json");
        Files.writeString(file,"[]");
        var error = assertThrows(CorrespondenceService.Rejected.class,
                () -> new PostgresCorrespondenceService(source,file,file,false));
        assertEquals("CORRESPONDENCE_DURABILITY_FAILURE",error.getMessage());
        assertEquals("[]",Files.readString(file));
    }
}
