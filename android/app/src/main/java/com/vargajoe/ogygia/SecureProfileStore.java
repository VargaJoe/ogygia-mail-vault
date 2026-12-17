package com.vargajoe.ogygia;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import org.json.JSONArray;
import org.json.JSONObject;

import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** Atomic metadata/credential storage. Keystore keys never leave the app. */
final class SecureProfileStore {
    private static final Object PROFILE_LOCK = new Object();
    private static final String KEYSTORE_PROVIDER = "AndroidKeyStore";
    private static final String KEY_ALIAS = "ogygia.remote.profile.v1";
    private static final String PREFERENCES_NAME = "ogygia_secure_profile";
    private static final String PROFILE_KEY = "profile_v2";
    private static final String CIPHERTEXT_KEY = "ciphertext";
    private static final String IV_KEY = "iv";
    private final SharedPreferences preferences;

    SecureProfileStore(Context context) {
        preferences = context.getSharedPreferences(PREFERENCES_NAME, Context.MODE_PRIVATE);
    }

    private SecretKey getKey(boolean create) throws Exception {
        KeyStore keyStore = KeyStore.getInstance(KEYSTORE_PROVIDER);
        keyStore.load(null);
        if (keyStore.containsAlias(KEY_ALIAS)) {
            return ((KeyStore.SecretKeyEntry) keyStore.getEntry(KEY_ALIAS, null)).getSecretKey();
        }
        if (!create) throw new IllegalStateException("The saved credential key is unavailable.");
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER);
        generator.init(new KeyGenParameterSpec.Builder(
            KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT
        )
            .setKeySize(256)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setRandomizedEncryptionRequired(true)
            .build());
        return generator.generateKey();
    }

    private static String boundedText(JSONObject values, String field) {
        String value = values.optString(field, "").trim();
        if (value.length() > 255) throw new IllegalArgumentException("Remote connection metadata is too long.");
        return value;
    }

    private static JSONObject metadata(JSONObject values) throws Exception {
        if (values == null) throw new IllegalArgumentException("Invalid remote connection profile.");
        String serverUrl = values.optString("server_url", "").trim().replaceAll("/+$", "");
        URI uri = new URI(serverUrl);
        if (serverUrl.length() > 2048 || !"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null
            || uri.getUserInfo() != null || uri.getQuery() != null || uri.getFragment() != null) {
            throw new IllegalArgumentException("The Android server URL must use HTTPS without credentials, a query, or a fragment.");
        }
        String kind = values.optString("credential_kind", "owner");
        if (!"owner".equals(kind) && !"agent".equals(kind)) {
            throw new IllegalArgumentException("Invalid remote credential kind.");
        }
        return new JSONObject()
            .put("server_url", serverUrl)
            .put("vault_name", boundedText(values, "vault_name"))
            .put("dns_server", boundedText(values, "dns_server"))
            .put("credential_kind", kind)
            .put("trusted", Boolean.TRUE.equals(values.opt("trusted")));
    }

    private static byte[] associatedData(JSONObject profile) {
        // A JSON array avoids ambiguous separators in arbitrary vault names.
        return new JSONArray()
            .put("ogygia.remote.profile.v2")
            .put(profile.optString("server_url"))
            .put(profile.optString("vault_name"))
            .put(profile.optString("dns_server"))
            .put(profile.optString("credential_kind"))
            .toString().getBytes(StandardCharsets.UTF_8);
    }

    JSONObject save(JSONObject values, String secret) throws Exception {
        synchronized (PROFILE_LOCK) {
            JSONObject profile = metadata(values);
            SharedPreferences.Editor edit = preferences.edit().clear();
            if (profile.getBoolean("trusted")) {
                if (secret == null || secret.isEmpty()) throw new IllegalArgumentException("A login credential is required.");
                Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
                cipher.init(Cipher.ENCRYPT_MODE, getKey(true));
                cipher.updateAAD(associatedData(profile));
                byte[] encrypted = cipher.doFinal(secret.getBytes(StandardCharsets.UTF_8));
                edit.putString(CIPHERTEXT_KEY, Base64.encodeToString(encrypted, Base64.NO_WRAP));
                edit.putString(IV_KEY, Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP));
            }
            edit.putString(PROFILE_KEY, profile.toString());
            if (!edit.commit()) throw new IllegalStateException("Secure profile write failed.");
            return profile;
        }
    }

    JSONObject load() throws Exception {
        synchronized (PROFILE_LOCK) {
            String encoded = preferences.getString(PROFILE_KEY, null);
            if (encoded == null) return null;
            JSONObject profile = metadata(new JSONObject(encoded));
            String secret = null;
            if (profile.getBoolean("trusted")) {
                try {
                    secret = decrypt(associatedData(profile));
                } catch (Exception exception) {
                    // Keep metadata and ciphertext intact after key loss, a
                    // failed restore, or tampering. Only explicit forget deletes.
                }
            }
            profile.put("trusted", secret != null && !secret.isEmpty());
            return new JSONObject().put("profile", profile).put("value", secret == null ? JSONObject.NULL : secret);
        }
    }

    private String decrypt(byte[] aad) throws Exception {
        String ciphertext = preferences.getString(CIPHERTEXT_KEY, null);
        String iv = preferences.getString(IV_KEY, null);
        if (ciphertext == null || iv == null) return null;
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, getKey(false), new GCMParameterSpec(128, Base64.decode(iv, Base64.NO_WRAP)));
        if (aad != null) cipher.updateAAD(aad);
        return new String(cipher.doFinal(Base64.decode(ciphertext, Base64.NO_WRAP)), StandardCharsets.UTF_8);
    }

    String loadLegacySecret() {
        synchronized (PROFILE_LOCK) {
            // Version-2 secrets can only be read with their authenticated metadata.
            if (preferences.contains(PROFILE_KEY)) return null;
            try { return decrypt(null); } catch (Exception exception) { return null; }
        }
    }

    void forget() throws Exception {
        synchronized (PROFILE_LOCK) {
            if (!preferences.edit().clear().commit()) throw new IllegalStateException("Secure profile removal failed.");
            KeyStore keyStore = KeyStore.getInstance(KEYSTORE_PROVIDER);
            keyStore.load(null);
            if (keyStore.containsAlias(KEY_ALIAS)) keyStore.deleteEntry(KEY_ALIAS);
        }
    }
}
