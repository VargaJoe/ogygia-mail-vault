package com.vargajoe.ogygia;

import java.util.HashMap;
import java.util.Map;

/** In-memory, one-departure exemption for document activities this app launched. */
final class DocumentActivityState {
    private static final class Pending {
        final long token;
        boolean departurePending = true;
        Pending(long token) { this.token = token; }
    }

    private final Map<Integer, Pending> pending = new HashMap<>();
    private long sequence;

    static boolean isDocumentAction(String action) {
        return "android.intent.action.GET_CONTENT".equals(action)
            || "android.intent.action.OPEN_DOCUMENT".equals(action)
            || "android.intent.action.CREATE_DOCUMENT".equals(action);
    }

    synchronized long begin(int requestCode) {
        if (requestCode < 0) return 0; // No result callback means no owned workflow.
        long token = ++sequence;
        pending.put(requestCode, new Pending(token));
        return token;
    }

    synchronized long tokenFor(int requestCode) {
        Pending request = pending.get(requestCode);
        return request == null ? 0 : request.token;
    }

    synchronized void complete(int requestCode, long token) {
        Pending request = pending.get(requestCode);
        if (request != null && request.token == token) pending.remove(requestCode);
    }

    synchronized boolean preserveForDocumentDeparture() {
        boolean preserve = false;
        for (Pending request : pending.values()) {
            preserve |= request.departurePending;
            // A launch can exempt only its departure, never a later app switch.
            request.departurePending = false;
        }
        return preserve;
    }
}
