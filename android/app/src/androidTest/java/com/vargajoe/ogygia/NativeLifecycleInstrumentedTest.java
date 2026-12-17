package com.vargajoe.ogygia;

import static org.junit.Assert.*;

import android.os.SystemClock;

import androidx.lifecycle.Lifecycle;
import androidx.test.core.app.ActivityScenario;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.junit.Test;
import org.junit.runner.RunWith;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

@RunWith(AndroidJUnit4.class)
public class NativeLifecycleInstrumentedTest {
    private String evaluate(ActivityScenario<MainActivity> scenario, String javascript) throws Exception {
        CountDownLatch completed = new CountDownLatch(1);
        AtomicReference<String> value = new AtomicReference<>();
        scenario.onActivity(activity -> activity.getBridge().getWebView().evaluateJavascript(javascript, result -> {
            value.set(result);
            completed.countDown();
        }));
        assertTrue("WebView evaluation completed", completed.await(10, TimeUnit.SECONDS));
        return value.get();
    }

    @Test
    public void pauseClearsJsCredentialAndResumeEmitsForegroundCallback() throws Exception {
        assertTrue(InstrumentationRegistry.getInstrumentation().getTargetContext().getPackageName().endsWith(".profiletest"));
        try (ActivityScenario<MainActivity> scenario = ActivityScenario.launch(MainActivity.class)) {
            scenario.onActivity(activity -> assertFalse("Native bridge logging must not expose credentials", activity.getBridge().getConfig().isLoggingEnabled()));
            long deadline = SystemClock.elapsedRealtime() + 20000;
            String ready = "document.readyState==='complete' && Boolean(window.ogygiaNative) && Boolean(document.getElementById('lockScreen'))";
            while (!"true".equals(evaluate(scenario, ready)) && SystemClock.elapsedRealtime() < deadline) {
                SystemClock.sleep(100);
            }
            assertEquals("true", evaluate(scenario, ready));
            assertEquals("true", evaluate(scenario,
                "window.profileTestToken='disposable-in-memory-token';window.profileTestBackground=0;window.profileTestForeground=0;"
                + "window.ogygiaHandleNativeBackground=()=>{window.profileTestToken=null;window.profileTestBackground++;};"
                + "window.ogygiaHandleNativeForeground=()=>{window.profileTestForeground++;};true"));
            scenario.moveToState(Lifecycle.State.CREATED);
            scenario.moveToState(Lifecycle.State.RESUMED);
            assertEquals("[null,1,1]", evaluate(scenario,
                "JSON.stringify([window.profileTestToken,window.profileTestBackground,window.profileTestForeground])").replace("\"", ""));
        }
    }
}
