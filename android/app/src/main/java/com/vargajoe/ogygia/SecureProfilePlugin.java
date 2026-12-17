package com.vargajoe.ogygia;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import org.json.JSONObject;

@CapacitorPlugin(name = "SecureProfile")
public class SecureProfilePlugin extends Plugin {
    private SecureProfileStore store() {
        return new SecureProfileStore(getContext());
    }

    @PluginMethod
    public void setProfile(PluginCall call) {
        try {
            JSONObject profile = store().save(call.getObject("profile"), call.getString("value"));
            call.resolve(new JSObject().put("profile", profile));
        } catch (Exception exception) {
            call.reject("Could not protect the saved login profile.", exception);
        }
    }

    @PluginMethod
    public void getProfile(PluginCall call) {
        try {
            JSONObject saved = store().load();
            call.resolve(saved == null
                ? new JSObject().put("profile", JSONObject.NULL)
                : JSObject.fromJSONObject(saved));
        } catch (Exception exception) {
            call.reject("Could not read the saved login profile.", exception);
        }
    }

    // Read-only migration path for the owner password saved by version 1.
    @PluginMethod
    public void getSecret(PluginCall call) {
        String secret = store().loadLegacySecret();
        call.resolve(new JSObject().put("value", secret == null ? JSONObject.NULL : secret));
    }

    @PluginMethod
    public void removeProfile(PluginCall call) {
        try {
            store().forget();
            call.resolve();
        } catch (Exception exception) {
            call.reject("Could not remove the saved login profile.", exception);
        }
    }
}
