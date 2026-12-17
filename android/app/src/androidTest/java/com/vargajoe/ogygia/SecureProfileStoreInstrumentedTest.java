package com.vargajoe.ogygia;

import static org.junit.Assert.*;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Base64;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.json.JSONObject;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;

import java.nio.charset.StandardCharsets;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.SecretKey;

@RunWith(AndroidJUnit4.class)
public class SecureProfileStoreInstrumentedTest {
    private Context context;
    private SecureProfileStore store;

    @Before
    public void prepareDisposableProfile() throws Exception {
        context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        // These tests must never erase a user's installed Ogygia profile.
        assertTrue("Use an isolated applicationId ending in .profiletest", context.getPackageName().endsWith(".profiletest"));
        store = new SecureProfileStore(context);
        store.forget();
    }

    @After
    public void removeDisposableProfile() throws Exception {
        if (store != null) store.forget();
    }

    private JSONObject profile(String kind, boolean trusted) throws Exception {
        return new JSONObject().put("server_url", "https://disposable.example.test")
            .put("vault_name", "test-mail").put("dns_server", "")
            .put("credential_kind", kind).put("trusted", trusted);
    }

    private SharedPreferences preferences() {
        return context.getSharedPreferences("ogygia_secure_profile", Context.MODE_PRIVATE);
    }

    private KeyStore keyStore() throws Exception {
        KeyStore keys = KeyStore.getInstance("AndroidKeyStore");
        keys.load(null);
        return keys;
    }

    @Test
    public void ownerAndAgentSecretsSurviveNewStoreWithoutPlaintextPersistence() throws Exception {
        for (String kind : new String[]{"owner", "agent"}) {
            String secret = "disposable-" + kind + "-credential";
            JSONObject requested = profile(kind, true).put("bearer", "never-persist-bearer");
            store.save(requested, secret);
            JSONObject loaded = new SecureProfileStore(context).load();
            assertEquals(kind, loaded.getJSONObject("profile").getString("credential_kind"));
            assertTrue(loaded.getJSONObject("profile").getBoolean("trusted"));
            assertEquals(secret, loaded.getString("value"));
            String persisted = preferences().getAll().toString();
            assertFalse(persisted.contains(secret));
            assertFalse(persisted.contains("never-persist-bearer"));
            SecretKey key = ((KeyStore.SecretKeyEntry) keyStore().getEntry("ogygia.remote.profile.v1", null)).getSecretKey();
            assertNull("Android Keystore key material is non-exportable", key.getEncoded());
        }
    }

    @Test
    public void alteredTargetOrCredentialKindCannotDecryptSavedSecret() throws Exception {
        store.save(profile("agent", true), "disposable-agent-credential");
        String ciphertext = preferences().getString("ciphertext", null);
        JSONObject changed = new JSONObject(preferences().getString("profile_v2", ""));
        changed.put("credential_kind", "owner");
        assertTrue(preferences().edit().putString("profile_v2", changed.toString()).commit());
        JSONObject loaded = store.load();
        assertFalse(loaded.getJSONObject("profile").getBoolean("trusted"));
        assertTrue(loaded.isNull("value"));
        assertEquals(ciphertext, preferences().getString("ciphertext", null));

        store.save(profile("owner", true), "disposable-owner-credential");
        changed = new JSONObject(preferences().getString("profile_v2", ""));
        changed.put("server_url", "https://other.example.test");
        assertTrue(preferences().edit().putString("profile_v2", changed.toString()).commit());
        assertTrue(store.load().isNull("value"));
    }

    @Test
    public void unrememberAndForgetRemoveCiphertextAndKeystoreAlias() throws Exception {
        store.save(profile("agent", true), "disposable-agent-credential");
        store.save(profile("agent", false), null);
        assertFalse(preferences().contains("ciphertext"));
        assertFalse(preferences().contains("iv"));
        assertFalse(store.load().getJSONObject("profile").getBoolean("trusted"));
        store.forget();
        assertNull(store.load());
        assertTrue(preferences().getAll().isEmpty());
        assertFalse(keyStore().containsAlias("ogygia.remote.profile.v1"));
    }

    @Test
    public void legacyOwnerCiphertextMigratesThroughRealKeystore() throws Exception {
        // Seed the same unbound ciphertext format used by version 1.
        store.save(profile("owner", true), "initial-disposable-secret");
        SecretKey key = ((KeyStore.SecretKeyEntry) keyStore().getEntry("ogygia.remote.profile.v1", null)).getSecretKey();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key);
        byte[] encrypted = cipher.doFinal("legacy-disposable-secret".getBytes(StandardCharsets.UTF_8));
        assertTrue(preferences().edit().clear()
            .putString("ciphertext", Base64.encodeToString(encrypted, Base64.NO_WRAP))
            .putString("iv", Base64.encodeToString(cipher.getIV(), Base64.NO_WRAP)).commit());
        assertNull(store.load());
        String migrated = store.loadLegacySecret();
        assertEquals("legacy-disposable-secret", migrated);
        store.save(profile("owner", true), migrated);
        assertEquals(migrated, new SecureProfileStore(context).load().getString("value"));
        assertNull("Legacy API must not bypass version-2 AAD", store.loadLegacySecret());
    }

    @Test
    public void missingKeyDisablesTrustAndValidationFailurePreservesExistingProfile() throws Exception {
        store.save(profile("agent", true), "disposable-agent-credential");
        String before = preferences().getAll().toString();
        try {
            store.save(profile("owner", true), "");
            fail("Empty credentials must fail before commit");
        } catch (IllegalArgumentException expected) { }
        assertEquals(before, preferences().getAll().toString());
        keyStore().deleteEntry("ogygia.remote.profile.v1");
        JSONObject loaded = store.load();
        assertFalse(loaded.getJSONObject("profile").getBoolean("trusted"));
        assertTrue(loaded.isNull("value"));
        assertFalse("Read must not silently recreate an absent key", keyStore().containsAlias("ogygia.remote.profile.v1"));
        assertEquals(before, preferences().getAll().toString());
    }
}
