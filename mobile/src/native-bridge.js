import { Capacitor, registerPlugin } from '@capacitor/core';
import { Preferences } from '@capacitor/preferences';

const LEGACY_PROFILE_KEY = 'ogygia.remote.profile.v1';
const SecureProfile = registerPlugin('SecureProfile');
const ArchiveFile = registerPlugin('ArchiveFile');
let profileOperations = Promise.resolve();

// Queue the entire migration/read/write/removal, not just the Keystore call.
// A rejected operation must not prevent a later forget or new sign-in.
function serialiseProfileOperation(operation) {
  const result = profileOperations.then(operation);
  profileOperations = result.catch(() => {});
  return result;
}

function profileMetadata(values) {
  const credentialKind = values?.credential_kind ?? 'owner';
  if (!['owner', 'agent'].includes(credentialKind)) throw new Error('Invalid remote credential kind.');
  const rawUrl = String(values?.server_url || '').trim().replace(/\/+$/, '');
  let url;
  try { url = new URL(rawUrl); } catch (_) { throw new Error('Enter a valid HTTPS server URL.'); }
  if (url.protocol !== 'https:' || !url.hostname || url.username || url.password || url.search || url.hash || rawUrl.length > 2048) {
    throw new Error('The Android server URL must use HTTPS without credentials, a query, or a fragment.');
  }
  const vaultName = String(values?.vault_name || '').trim();
  const dnsServer = String(values?.dns_server || '').trim();
  if (vaultName.length > 255 || dnsServer.length > 255) throw new Error('Remote connection metadata is too long.');
  return {
    server_url: url.toString().replace(/\/+$/, ''),
    vault_name: vaultName,
    dns_server: dnsServer,
    credential_kind: credentialKind,
  };
}

function restoreProfile(stored) {
  if (!stored?.profile) return null;
  const profile = { ...profileMetadata(stored.profile), trusted: false };
  if (stored.profile.trusted === true && typeof stored.value === 'string' && stored.value) {
    profile[profile.credential_kind === 'owner' ? 'password' : 'api_key'] = stored.value;
    profile.trusted = true;
  }
  return profile;
}

async function loadProfile() {
  const stored = await SecureProfile.getProfile();
  if (stored?.profile) return restoreProfile(stored);

  const { value } = await Preferences.get({ key: LEGACY_PROFILE_KEY });
  if (!value) return null;
  let legacy;
  try { legacy = JSON.parse(value); } catch (_) { return null; }
  if (!legacy || typeof legacy !== 'object' || !legacy.server_url) return null;
  const profile = { ...profileMetadata(legacy), trusted: false };
  let secret = null;
  if (legacy.trusted === true) {
    const savedSecret = await SecureProfile.getSecret();
    if (typeof savedSecret?.value === 'string' && savedSecret.value) {
      profile.trusted = true;
      secret = savedSecret.value;
    }
  }
  // Atomic native save preserves the legacy profile until protection succeeds.
  await SecureProfile.setProfile({ profile, value: secret });
  await Preferences.remove({ key: LEGACY_PROFILE_KEY });
  return restoreProfile({ profile, value: secret });
}

async function saveProfile(values) {
  const profile = {
    ...profileMetadata(values),
    trusted: Object.hasOwn(values || {}, 'remember_login')
      ? values.remember_login === true
      : values?.trust_password === true,
  };
  const secret = values?.[profile.credential_kind === 'owner' ? 'password' : 'api_key'];
  if (profile.trusted && (typeof secret !== 'string' || !secret)) {
    throw new Error('A login credential is required to remember this Android login.');
  }
  await SecureProfile.setProfile({ profile, value: profile.trusted ? secret : null });
  await Preferences.remove({ key: LEGACY_PROFILE_KEY });
  return profile;
}

async function forgetProfile() {
  // Remove the migration source first so a failed removal cannot resurrect it.
  await Preferences.remove({ key: LEGACY_PROFILE_KEY });
  await SecureProfile.removeProfile();
  return { ok: true };
}

window.ogygiaNative = {
  platform: Capacitor.getPlatform(),
  load_remote_profile: () => serialiseProfileOperation(loadProfile),
  save_remote_profile: values => {
    const snapshot = { ...values };
    return serialiseProfileOperation(() => saveProfile(snapshot));
  },
  forget_remote_profile: () => serialiseProfileOperation(forgetProfile),
  save_archive_download: values => ArchiveFile.saveArchiveDownload({
    url: values.url, server_url: values.server_url, filename: values.filename,
    max_bytes: values.max_bytes, headers: {...values.headers},
  }),
  cancel_archive_downloads: () => ArchiveFile.cancelArchiveDownloads(),
};
