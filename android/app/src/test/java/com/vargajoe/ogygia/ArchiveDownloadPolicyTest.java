package com.vargajoe.ogygia;

import org.junit.Test;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.util.concurrent.CancellationException;
import java.util.concurrent.atomic.AtomicInteger;
import static org.junit.Assert.*;

public class ArchiveDownloadPolicyTest {
    private static final String SERVER = "https://mail.example.test/vault";
    private static final String ROUTE = "/agent/archive/exports/" + "a".repeat(32) + "/parts/0/download";

    @Test public void acceptsOnlySameServerAndSupportedReadRoutes() throws Exception {
        assertEquals(SERVER + ROUTE, ArchiveDownloadPolicy.validate(SERVER, SERVER + ROUTE, 24 * 1024 * 1024).toString());
        for (String target : new String[] {"http://mail.example.test/vault" + ROUTE,
                "https://other.example.test/vault" + ROUTE, SERVER + ROUTE + "?token=secret",
                SERVER + ROUTE + "#fragment", "https://user@mail.example.test/vault" + ROUTE,
                SERVER + "/x/../" + ROUTE, SERVER + "/%2e%2e" + ROUTE,
                SERVER + "/api/accounts", "https://mail.example.test/vault-foreign" + ROUTE,
                "https://mail.example.test:444/vault" + ROUTE}) {
            assertThrows("Rejected URL " + target, Exception.class,
                () -> ArchiveDownloadPolicy.validate(SERVER, target, 1024));
        }
        assertThrows(Exception.class, () -> ArchiveDownloadPolicy.validate(SERVER, SERVER + ROUTE, 0));
        assertThrows(Exception.class, () -> ArchiveDownloadPolicy.validate(SERVER, SERVER + ROUTE, 65L * 1024 * 1024));
    }

    @Test public void streamsBytesExactlyAndStopsBeforeWritingPastTheBound() throws Exception {
        byte[] original = new byte[200000];
        for (int i = 0; i < original.length; i++) original[i] = (byte) i;
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        assertEquals(original.length, ArchiveDownloadPolicy.copy(new ByteArrayInputStream(original), output, original.length, () -> false));
        assertArrayEquals(original, output.toByteArray());
        ByteArrayOutputStream bounded = new ByteArrayOutputStream();
        assertThrows(IOException.class, () -> ArchiveDownloadPolicy.copy(new ByteArrayInputStream(original), bounded, 100000, () -> false));
        assertTrue(bounded.size() <= 100000);
    }

    @Test public void cancellationStopsBeforeAnotherOutputChunk() {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        AtomicInteger checks = new AtomicInteger();
        assertThrows(CancellationException.class, () -> ArchiveDownloadPolicy.copy(
            new ByteArrayInputStream(new byte[200000]), output, 200000, () -> checks.incrementAndGet() >= 3));
        assertEquals(65536, output.size());
    }
}
