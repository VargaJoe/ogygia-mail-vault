package com.vargajoe.ogygia;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.util.concurrent.CancellationException;
import java.util.function.BooleanSupplier;

/** Download policy shared by the native adapter and JVM tests. */
final class ArchiveDownloadPolicy {
    private ArchiveDownloadPolicy() {}

    static URI validate(String server, String target, long maximum) throws Exception {
        URI base = new URI(server), url = new URI(target);
        if (!"https".equals(base.getScheme()) || !"https".equals(url.getScheme())
                || base.getHost() == null || !base.getHost().equalsIgnoreCase(url.getHost())
                || port(base) != port(url) || base.getRawUserInfo() != null || url.getRawUserInfo() != null
                || base.getRawQuery() != null || url.getRawQuery() != null
                || base.getRawFragment() != null || url.getRawFragment() != null
                || !base.normalize().equals(base) || !url.normalize().equals(url)
                || server.length() > 2048 || target.length() > 2300) {
            throw new IllegalArgumentException("Use the signed-in HTTPS server.");
        }
        String prefix = base.getRawPath().replaceAll("/+$", "");
        String path = url.getRawPath();
        if (!path.startsWith(prefix + "/")) throw new IllegalArgumentException("Server path mismatch.");
        String route = path.substring(prefix.length());
        boolean backup = route.matches("/(api|agent)/backups/[a-f0-9]{32}/download");
        boolean export = route.matches("/(api|agent)/exports/[a-f0-9]{32}/download")
            || route.matches("/(api|agent)/archive/exports/[a-f0-9]{32}/parts/[0-9]{1,6}/download");
        long cap = backup ? 20L * 1024 * 1024 * 1024 : 64L * 1024 * 1024;
        if ((!backup && !export) || maximum < 1 || maximum > cap) {
            throw new IllegalArgumentException("Unsupported archive route or size.");
        }
        return url;
    }

    private static int port(URI value) { return value.getPort() < 0 ? 443 : value.getPort(); }

    static long copy(InputStream input, OutputStream output, long maximum, BooleanSupplier cancelled) throws IOException {
        byte[] buffer = new byte[64 * 1024];
        long count = 0;
        for (;;) {
            if (cancelled.getAsBoolean()) throw new CancellationException();
            int read = input.read(buffer);
            if (read < 0) break;
            if (cancelled.getAsBoolean()) throw new CancellationException();
            if (read > maximum - count) throw new IOException("Archive exceeds selected transfer size.");
            output.write(buffer, 0, read);
            count += read;
        }
        if (cancelled.getAsBoolean()) throw new CancellationException();
        output.flush();
        return count;
    }
}
