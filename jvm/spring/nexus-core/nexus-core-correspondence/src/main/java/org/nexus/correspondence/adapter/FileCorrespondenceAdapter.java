package org.nexus.correspondence.adapter;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.PeerSignatureVerifier;
import org.nexus.correspondence.model.CorrespondenceModels.Envelope;
import org.nexus.correspondence.model.CorrespondenceModels.PackageReceipt;
import org.nexus.correspondence.model.CorrespondenceModels.Receipt;

import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;

/**
 * NC-02 / NC-06 second adapter: bounded offline file intake for observation envelopes
 * and cryptographically signed `.nexus-pkg.json` specification package bundles.
 */
public final class FileCorrespondenceAdapter {
    private static final long MAX_FILE_BYTES = 256L * 1024L;

    private final CorrespondenceService service;
    private final CapabilityRegistry capabilities;
    private final ObjectMapper mapper = new ObjectMapper();

    public FileCorrespondenceAdapter(CorrespondenceService s) {
        this(s, new CapabilityRegistry());
    }

    public FileCorrespondenceAdapter(CorrespondenceService s, CapabilityRegistry capabilities) {
        this.service = s;
        this.capabilities = capabilities != null ? capabilities : new CapabilityRegistry();
    }

    public Receipt submit(Path file, String origin) throws Exception {
        if (Files.size(file) > MAX_FILE_BYTES) {
            throw new CorrespondenceService.Rejected("PAYLOAD_TOO_LARGE");
        }
        return service.intake(mapper.readValue(Files.readAllBytes(file), Envelope.class), origin, "file");
    }

    /**
     * Verify and ingest a signed offline `.nexus-pkg.json` bundle using this adapter's CapabilityRegistry.
     * Separates receipt (`state='understood'`, `localAdoptionStatus='pending'`, `automaticAdoptions=0`,
     * `executionEffects=0`) from explicit local adoption.
     */
    public PackageReceipt submitSignedPackageBundle(Path bundlePath, PeerSignatureVerifier verifier) throws Exception {
        return submitSignedPackageBundle(bundlePath, verifier, this.capabilities, Instant.now());
    }

    public PackageReceipt submitSignedPackageBundle(
            Path bundlePath,
            PeerSignatureVerifier verifier,
            CapabilityRegistry registry,
            Instant now
    ) throws Exception {
        if (Files.size(bundlePath) > MAX_FILE_BYTES) {
            throw new CorrespondenceService.Rejected("PAYLOAD_TOO_LARGE");
        }
        byte[] rawBytes = Files.readAllBytes(bundlePath);
        PeerSignatureVerifier.VerifiedBundle verified = verifier.verifyBundleJson(rawBytes, registry, now);
        return service.ingest(verified.pkg(), verified.originId());
    }
}
