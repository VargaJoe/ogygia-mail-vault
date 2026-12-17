import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

function harness({ legacy = null, legacySecret = null, native = null, handlers = {} } = {}) {
  let saved = native, legacyValue = legacy && JSON.stringify(legacy);
  const calls = [];
  const secure = {
    async getProfile() { calls.push('getProfile'); return handlers.getProfile ? handlers.getProfile() : structuredClone(saved || { profile: null }); },
    async getSecret() { calls.push('getSecret'); return { value: legacySecret }; },
    async setProfile(values) {
      calls.push({ method: 'setProfile', values: structuredClone(values) });
      if (handlers.setProfile) await handlers.setProfile(values);
      saved = structuredClone(values);
    },
    async removeProfile() { calls.push('removeProfile'); saved = null; },
  };
  const preferences = {
    async get() { calls.push('getLegacy'); return { value: legacyValue }; },
    async remove() {
      calls.push('removeLegacy');
      if (handlers.removeLegacy) await handlers.removeLegacy();
      legacyValue = null;
    },
  };
  const context = vm.createContext({
    window: {}, URL,
    Capacitor: { getPlatform: () => 'android' },
    registerPlugin: name => { if (name === 'ArchiveFile') return {}; assert.equal(name, 'SecureProfile'); return secure; },
    Preferences: preferences,
  });
  const source = readFileSync(new URL('../mobile/src/native-bridge.js', import.meta.url), 'utf8')
    .replace(/^import .*;\r?\n/gm, '');
  vm.runInContext(source, context);
  return {
    api: context.window.ogygiaNative, calls,
    stored: () => structuredClone(saved), legacy: () => legacyValue,
  };
}

const owner = { server_url: 'https://ogygia.example.test', vault_name: 'mail' };

test('agent credential is native-only and returned under api_key with generic remember opt-in', async () => {
  const ui = harness();
  const saved = await ui.api.save_remote_profile({
    ...owner, credential_kind: 'agent', remember_login: true,
    api_key: 'disposable-agent-key', password: 'ignored-owner', bearer: 'ignored-bearer',
  });
  assert.equal(saved.trusted, true);
  assert.equal(saved.credential_kind, 'agent');
  assert.equal(saved.api_key, undefined);
  assert.deepEqual(ui.stored(), {
    profile: { ...owner, dns_server: '', credential_kind: 'agent', trusted: true },
    value: 'disposable-agent-key',
  });
  const loaded = await ui.api.load_remote_profile();
  assert.equal(loaded.api_key, 'disposable-agent-key');
  assert.equal(loaded.password, undefined);
  assert.equal(ui.legacy(), null);
});

test('legacy trusted owner profile migrates atomically without changing its secret', async () => {
  const ui = harness({ legacy: { ...owner, trusted: true }, legacySecret: 'legacy-owner-secret' });
  const loaded = await ui.api.load_remote_profile();
  assert.equal(loaded.credential_kind, 'owner');
  assert.equal(loaded.password, 'legacy-owner-secret');
  assert.equal(loaded.trusted, true);
  assert.equal(ui.stored().value, 'legacy-owner-secret');
  assert.equal(ui.legacy(), null);
  assert.deepEqual(ui.calls.map(call => typeof call === 'string' ? call : call.method), [
    'getProfile', 'getLegacy', 'getSecret', 'setProfile', 'removeLegacy',
  ]);
});

test('failed legacy protection leaves migration source and profile intact', async () => {
  const legacy = { ...owner, trusted: true };
  const ui = harness({ legacy, legacySecret: 'legacy-owner-secret', handlers: {
    setProfile: async () => { throw new Error('Keystore unavailable'); },
  } });
  await assert.rejects(ui.api.load_remote_profile(), /Keystore unavailable/);
  assert.deepEqual(JSON.parse(ui.legacy()), legacy);
  assert.equal(ui.stored(), null);
  assert.equal(ui.calls.includes('removeLegacy'), false);
});

test('unreadable credential restores metadata with trust disabled', async () => {
  const ui = harness({ native: { profile: { ...owner, credential_kind: 'agent', trusted: true }, value: null } });
  const loaded = await ui.api.load_remote_profile();
  assert.equal(loaded.trusted, false);
  assert.equal(loaded.api_key, undefined);
  assert.equal(loaded.password, undefined);
});

test('remember false overrides legacy trust and drops both secrets', async () => {
  const ui = harness();
  await ui.api.save_remote_profile({
    ...owner, credential_kind: 'agent', remember_login: false, trust_password: true,
    api_key: 'unremembered-agent-key',
  });
  assert.equal(ui.stored().profile.trusted, false);
  assert.equal(ui.stored().value, null);
});

test('save and forget cannot race to resurrect a credential', async () => {
  let releaseSave;
  const gate = new Promise(resolve => { releaseSave = resolve; });
  const ui = harness({ handlers: { setProfile: () => gate } });
  const saving = ui.api.save_remote_profile({ ...owner, remember_login: true, password: 'disposable-owner' });
  const forgetting = ui.api.forget_remote_profile();
  const loading = ui.api.load_remote_profile();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ui.calls.includes('removeProfile'), false);
  releaseSave();
  await saving;
  await forgetting;
  assert.equal(await loading, null);
  assert.equal(ui.stored(), null);
});

test('queued save captures the requested target and credential before caller mutation', async () => {
  const ui = harness();
  const request = { ...owner, remember_login: true, password: 'requested-owner-secret' };
  const saving = ui.api.save_remote_profile(request);
  request.server_url = 'https://changed.example.test';
  request.password = 'changed-owner-secret';
  await saving;
  assert.equal(ui.stored().profile.server_url, owner.server_url);
  assert.equal(ui.stored().value, 'requested-owner-secret');
});

test('rejected save does not poison operation queue or permit an incorrect secret field', async () => {
  const ui = harness();
  await assert.rejects(ui.api.save_remote_profile({
    ...owner, credential_kind: 'agent', remember_login: true, password: 'owner-secret',
  }), /login credential/);
  await ui.api.save_remote_profile({ ...owner, trust_password: true, password: 'legacy-opt-in' });
  assert.equal((await ui.api.load_remote_profile()).password, 'legacy-opt-in');
  await ui.api.forget_remote_profile();
  assert.equal(ui.stored(), null);
});

test('native failure does not fall back to stale legacy secret', async () => {
  const ui = harness({ legacy: { ...owner, trusted: true }, legacySecret: 'stale-secret', handlers: {
    getProfile: async () => { throw new Error('native transport failed'); },
  } });
  await assert.rejects(ui.api.load_remote_profile(), /native transport failed/);
  assert.deepEqual(ui.calls, ['getProfile']);
});

test('failed legacy removal does not delete native state and permit migration resurrection', async () => {
  const original = { profile: { ...owner, credential_kind: 'owner', trusted: true }, value: 'existing-owner' };
  const ui = harness({ native: original, legacy: { ...owner, trusted: true }, handlers: {
    removeLegacy: async () => { throw new Error('preferences removal failed'); },
  } });
  await assert.rejects(ui.api.forget_remote_profile(), /preferences removal failed/);
  assert.deepEqual(ui.stored(), original);
  assert.equal(ui.calls.includes('removeProfile'), false);
});

test('Android refuses non-HTTPS URLs and unknown credential kinds before writing', async () => {
  const ui = harness();
  for (const server_url of ['http://ogygia.example.test', 'https://user:pass@ogygia.example.test', 'https://ogygia.example.test?token=1']) {
    await assert.rejects(ui.api.save_remote_profile({ server_url }), /HTTPS/);
  }
  await assert.rejects(ui.api.save_remote_profile({ ...owner, credential_kind: 'other' }), /credential kind/);
  assert.deepEqual(ui.calls, []);
});
