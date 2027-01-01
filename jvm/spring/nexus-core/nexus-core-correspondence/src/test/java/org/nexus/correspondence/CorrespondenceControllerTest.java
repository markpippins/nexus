package org.nexus.correspondence;

import org.junit.jupiter.api.Test;
import org.nexus.correspondence.adapter.CorrespondenceController;
import org.nexus.correspondence.core.CorrespondenceService;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class CorrespondenceControllerTest {
    private final MockMvc mvc = MockMvcBuilders.standaloneSetup(new CorrespondenceController(new CorrespondenceService())).build();

    @Test void exposesDiscoveryAndInquiryCompilation() throws Exception {
        mvc.perform(get("/api/correspondence/discovery").header("x-correspondence-origin", "unknown").param("audience", "operator"))
                .andExpect(status().isForbidden()).andExpect(jsonPath("$.code").value("DISCLOSURE_REFUSED"));
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus specification --peer titanium --key GS-05\"}"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.contract").value("specification.read"))
                .andExpect(jsonPath("$.maxBytes").value(262144));
    }

    @Test void mapsCollisionToBoundedConflictError() throws Exception {
        String first = "{\"envelopeVersion\":\"v1\",\"originId\":\"iridium\",\"messageId\":\"m1\",\"targetInstance\":\"titanium\",\"sentAt\":\"2026-12-31T00:00:00Z\",\"kind\":\"observation_report\",\"body\":{\"x\":1}}";
        String changed = first.replace("\"x\":1", "\"x\":2");
        mvc.perform(post("/api/correspondence/reports").header("x-correspondence-origin", "iridium").contentType(MediaType.APPLICATION_JSON).content(first)).andExpect(status().isOk());
        mvc.perform(post("/api/correspondence/reports").header("x-correspondence-origin", "iridium").contentType(MediaType.APPLICATION_JSON).content(changed))
                .andExpect(status().isConflict()).andExpect(jsonPath("$.code").value("COLLISION_QUARANTINED"));
    }
}
