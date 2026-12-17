package com.vargajoe.ogygia;

import android.content.Intent;
import android.os.Bundle;
import android.view.WindowManager;
import android.webkit.WebView;

import androidx.activity.OnBackPressedCallback;

import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    private boolean nativeBackInFlight;
    private int nativeBackGeneration;
    private final DocumentActivityState documentActivities = new DocumentActivityState();

    private static boolean isOwnedDocumentIntent(Intent intent) {
        if (intent == null) return false;
        if (DocumentActivityState.isDocumentAction(intent.getAction())) return true;
        if (!Intent.ACTION_CHOOSER.equals(intent.getAction())) return false;
        // Inspect only the explicit chooser target, never unrelated initial or
        // alternate intents. A chooser around a camera/share intent is not exempt.
        Object target = intent.getParcelableExtra(Intent.EXTRA_INTENT);
        return target instanceof Intent
            && DocumentActivityState.isDocumentAction(((Intent) target).getAction());
    }

    @Override
    public void startActivityForResult(Intent intent, int requestCode) {
        // ActivityCompat/ActivityResultLauncher uses the three-argument overload.
        // Route legacy two-argument calls through it once, without double tracking.
        startActivityForResult(intent, requestCode, null);
    }

    @Override
    public void startActivityForResult(Intent intent, int requestCode, Bundle options) {
        long token = isOwnedDocumentIntent(intent) ? documentActivities.begin(requestCode) : 0;
        try {
            super.startActivityForResult(intent, requestCode, options);
        } catch (RuntimeException | Error failure) {
            if (token != 0) documentActivities.complete(requestCode, token);
            throw failure;
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        long token = documentActivities.tokenFor(requestCode);
        try {
            super.onActivityResult(requestCode, resultCode, data);
        } finally {
            // Also runs for cancellation and callback failures. Token matching
            // preserves a new activity launched synchronously by the callback.
            documentActivities.complete(requestCode, token);
        }
    }

    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(SecureProfilePlugin.class);
        registerPlugin(ArchiveFilePlugin.class);
        super.onCreate(savedInstanceState);
        getWindow().setFlags(
            WindowManager.LayoutParams.FLAG_SECURE,
            WindowManager.LayoutParams.FLAG_SECURE
        );
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                handleNativeBack();
            }
        });
    }

    private void handleNativeBack() {
        if (nativeBackInFlight) {
            return;
        }

        WebView webView = bridge == null ? null : bridge.getWebView();
        if (webView == null) {
            moveTaskToBack(true);
            return;
        }

        nativeBackInFlight = true;
        int requestGeneration = ++nativeBackGeneration;
        webView.evaluateJavascript(
            "(function () {"
                + "if (typeof window.ogygiaHandleNativeBack !== 'function') return false;"
                + "return window.ogygiaHandleNativeBack();"
                + "})()",
            result -> {
                if (requestGeneration != nativeBackGeneration || isFinishing() || isDestroyed()) {
                    return;
                }
                nativeBackInFlight = false;
                // Only an explicit root-screen result may background the task.
                // A JavaScript error or unexpected return value keeps the app open.
                if ("false".equals(result)) {
                    moveTaskToBack(true);
                }
            }
        );
    }

    @Override
    public void onPause() {
        // Ignore a Back result that arrives after the app leaves the foreground.
        nativeBackGeneration++;
        nativeBackInFlight = false;
        if (!documentActivities.preserveForDocumentDeparture() && bridge != null) {
            bridge.getWebView().evaluateJavascript(
                "window.ogygiaHandleNativeBackground && window.ogygiaHandleNativeBackground()",
                null
            );
        }
        super.onPause();
    }

    @Override
    public void onResume() {
        super.onResume();
        if (bridge != null) {
            bridge.getWebView().evaluateJavascript(
                "window.ogygiaHandleNativeForeground && window.ogygiaHandleNativeForeground()",
                null
            );
        }
    }
}
