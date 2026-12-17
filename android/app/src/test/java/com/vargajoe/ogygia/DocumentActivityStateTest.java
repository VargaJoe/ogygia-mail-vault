package com.vargajoe.ogygia;

import org.junit.Test;
import static org.junit.Assert.*;

public class DocumentActivityStateTest {
    @Test public void onlyDocumentActionsAreAllowed() {
        assertTrue(DocumentActivityState.isDocumentAction("android.intent.action.GET_CONTENT"));
        assertTrue(DocumentActivityState.isDocumentAction("android.intent.action.OPEN_DOCUMENT"));
        assertTrue(DocumentActivityState.isDocumentAction("android.intent.action.CREATE_DOCUMENT"));
        for (String action : new String[] {null, "", "android.intent.action.VIEW", "android.intent.action.SEND",
                "android.media.action.IMAGE_CAPTURE", "android.intent.action.CHOOSER"}) {
            assertFalse(DocumentActivityState.isDocumentAction(action));
        }
    }

    @Test public void knownPendingRequestExemptsOnlyItsFirstDeparture() {
        DocumentActivityState state = new DocumentActivityState();
        assertEquals(0, state.begin(-1));
        assertFalse(state.preserveForDocumentDeparture());
        long token = state.begin(42);
        assertTrue(state.preserveForDocumentDeparture());
        assertFalse("A pending picker cannot exempt later unrelated background", state.preserveForDocumentDeparture());
        state.complete(42, token);
        assertEquals(0, state.tokenFor(42));
        assertFalse(state.preserveForDocumentDeparture());
    }

    @Test public void resultCancellationOrLaunchFailureRemovesOnlyTheMatchingRequest() {
        DocumentActivityState state = new DocumentActivityState();
        long cancelled = state.begin(1), other = state.begin(2);
        state.complete(1, cancelled);
        assertEquals(other, state.tokenFor(2));
        assertTrue(state.preserveForDocumentDeparture());
        state.complete(2, other);
        assertFalse(state.preserveForDocumentDeparture());
        long failed = state.begin(3);
        state.complete(3, failed);
        assertFalse("A failed launch must not exempt a later background", state.preserveForDocumentDeparture());
        assertEquals(0, state.tokenFor(999));
        state.complete(999, 0);
    }

    @Test public void allLaunchesForOneDepartureAreConsumedAndOldCallbackCannotClearANewLaunch() {
        DocumentActivityState state = new DocumentActivityState();
        long first = state.begin(1);
        state.begin(2);
        assertTrue(state.preserveForDocumentDeparture());
        assertFalse(state.preserveForDocumentDeparture());
        long replacement = state.begin(1);
        state.complete(1, first);
        assertEquals(replacement, state.tokenFor(1));
        assertTrue(state.preserveForDocumentDeparture());
        state.complete(1, replacement);
        assertFalse(state.preserveForDocumentDeparture());
        assertFalse("A recreated process cannot inherit a document exemption", new DocumentActivityState().preserveForDocumentDeparture());
    }
}
