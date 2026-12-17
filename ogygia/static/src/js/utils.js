// ── Utility ──────────────────────────────────────────────────────────

function usesCompactLayout() {
    return isAndroidClient || window.matchMedia('(max-width: 639px)').matches;
}

async function apiFetch(path, opts = {}) {
    const generation = clientLifecycleGeneration;
    if (isDelegatedClient()) {
        path = delegatedPath(path);
        if (path !== '/capabilities') await refreshClientCapabilities();
        assertResponseGeneration(generation);
        const grant = delegatedRoutePermission(path, opts);
        if (grant && !grant.split(' ').some(hasPermission)) throw permissionError();
        validateDelegatedTarget(path, opts);
    }
    const headers = { ...opts.headers };
    if (remoteAccessToken) headers.Authorization = 'Bearer ' + remoteAccessToken;
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (opts.signal?.aborted) abort();
    else opts.signal?.addEventListener('abort', abort, {once:true});
    const timeout = setTimeout(abort, opts.timeoutMs || 30000);
    let res;
    try {
        res = await fetch(API + path, {...opts, headers, redirect:'error', signal:controller.signal,
            credentials: clientMode === 'local' ? 'same-origin' : 'omit'});
    } catch (error) {
        if (controller.signal.aborted && !opts.signal?.aborted && generation === clientLifecycleGeneration) {
            const timeoutError = new Error('The server request timed out. Try again when the connection is available.');
            timeoutError.name = 'TimeoutError'; timeoutError.code = 'timeout'; throw timeoutError;
        }
        throw error;
    } finally {
        clearTimeout(timeout);
        opts.signal?.removeEventListener('abort', abort);
    }
    assertResponseGeneration(generation);
    if (!res.ok) {
        const payload = await res.json().catch(() => ({detail:res.statusText || 'Request failed'}));
        assertResponseGeneration(generation);
        const detail = payload.detail;
        const error = new Error(typeof detail === 'object' ? (detail.message || 'Request denied') : (detail || 'Request failed'));
        error.status = res.status; error.code = detail?.code; error.currentRevision = detail?.current_revision;
        if (res.status === 401 && !loginInProgress) disconnectInvalidCredential('Sign-in expired or was revoked. Sign in again.');
        throw error;
    }
    return res;
}

function assertResponseGeneration(generation) {
    if (generation !== clientLifecycleGeneration) {
        const stale = new Error('The vault session changed.'); stale.name = 'AbortError'; throw stale;
    }
}

async function api(path, opts = {}) {
    const generation = clientLifecycleGeneration;
    const headers = {...opts.headers};
    if (opts.body != null && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
    const response = await apiFetch(path, {...opts, headers});
    const result = await response.json();
    assertResponseGeneration(generation);
    return result;
}

async function apiBlob(path, opts = {}) {
    const generation = clientLifecycleGeneration;
    const response = await apiFetch(path, opts);
    const blob = await response.blob();
    assertResponseGeneration(generation);
    return {response, blob};
}

// Every individual local edit carries the revision actually displayed to the user.
// A stale edit refreshes the view and asks for another user action; it is not retried.
async function mutateLocalMessage(message, suffix, opts = {}) {
    if (!message || !Number.isInteger(message.workspace_revision)) {
        throw new Error('Refresh this message before editing it.');
    }
    const id = message.id;
    const generation = clientLifecycleGeneration;
    try {
        const result = await api(`/messages/${id}${suffix}`, {
            ...opts,
            headers: { ...opts.headers, 'If-Match': String(message.workspace_revision) },
        });
        if (Number.isInteger(result.workspace_revision)) {
            Object.assign(message, result);
            const listed = emails.find(e => e.id === id);
            if (listed) Object.assign(listed, result);
            if (currentEmail?.id === id && currentEmail !== message) Object.assign(currentEmail, result);
        }
        return result;
    } catch (err) {
        if (generation === clientLifecycleGeneration && [409, 412, 428].includes(err.status)) {
            await Promise.all([loadEmails(), loadFolders(), loadLabels()]);
            if (generation !== clientLifecycleGeneration) throw err;
            if (currentEmailId === id) {
                // Refresh without triggering openEmail's automatic read mutation.
                const refreshed = await api(`/messages/${id}?include_content=false`);
                if (currentEmailId === id) {
                    currentEmail = refreshed;
                    renderEmailViewer(refreshed);
                    _loadEmailContentAsync(id);
                }
            }
            setStatus('This message changed. The view was refreshed; review it before trying again.');
        }
        throw err;
    }
}

function normalizeRemoteServerUrl(value) {
    const raw = String(value || '').trim();
    if (!raw) throw new Error('Remote server URL is required.');
    let parsed;
    try { parsed = new URL(raw); } catch (_) { throw new Error('Enter a valid remote server URL.'); }
    if (!['http:', 'https:'].includes(parsed.protocol)) throw new Error('Remote server must use HTTP or HTTPS.');
    if (parsed.username || parsed.password) throw new Error('Credentials are not allowed in the server URL.');
    if (parsed.search || parsed.hash) throw new Error('Server URL cannot contain a query or fragment.');
    parsed.pathname = parsed.pathname.replace(/\/+$/, '');
    if (/\/(api|agent)$/i.test(parsed.pathname)) parsed.pathname = parsed.pathname.replace(/\/(api|agent)$/i, '');
    const normalized = parsed.origin + (parsed.pathname === '/' ? '' : parsed.pathname);
    if (window.location.protocol === 'https:' && parsed.protocol === 'http:') {
        throw new Error('This HTTPS client cannot connect to an HTTP server. Use HTTPS on the remote Ogygia server.');
    }
    return normalized;
}

function remoteTransportError(serverUrl, cause) {
    const host = new URL(serverUrl).host;
    const detail = String(cause?.message || cause || 'connection failed');
    return new Error(
        `Cannot reach the Ogygia API at ${host}. `
        + 'Check that the remote server is running the Remote Client API version, '
        + 'its TLS certificate is trusted, and its CORS/reverse-proxy configuration allows this client. '
        + `Technical detail: ${detail}`
    );
}

async function configureRemoteTransport(serverUrl, dnsServer, kind = 'owner') {
    const dns = String(dnsServer || '').trim();
    if (!dns) return `${serverUrl}/${kind === 'agent' ? 'agent' : 'api'}`;
    if (isAndroidClient) {
        throw new Error('This Android alpha uses the phone system or Private DNS setting. Clear the app-specific DNS value and try again.');
    }
    let res;
    try {
        res = await fetch('/api/desktop/remote-proxy', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            credentials: 'same-origin',
            redirect: 'error',
            signal: AbortSignal.timeout(10000),
            body: JSON.stringify({ server_url: serverUrl, dns_server: dns }),
        });
    } catch (err) {
        throw new Error(`Could not configure the desktop custom DNS relay: ${err.message || err}`);
    }
    const result = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(result.detail || `Custom DNS setup failed with HTTP ${res.status}.`);
    const base = kind === 'agent' ? result.agent_base : result.api_base;
    if (typeof base !== 'string' || !base || (kind === 'agent' && !base.endsWith('/agent'))) {
        throw new Error('This local app does not support the selected custom-DNS sign-in mode. Update the local app.');
    }
    return base;
}

async function checkRemoteCompatibility(serverUrl, apiBase = `${serverUrl}/api`, timeoutMs = 10000) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    let res;
    try {
        res = await fetch(`${apiBase}/info`, {
            headers: { Accept: 'application/json' },
            credentials: 'omit',
            cache: 'no-store',
            redirect: 'error',
            signal: controller.signal,
        });
    } catch (err) {
        throw remoteTransportError(serverUrl, err);
    } finally {
        clearTimeout(timeout);
    }
    if (res.status === 404) {
        throw new Error('The remote Ogygia server is outdated: /api/info is missing. Update and restart the remote server before using Remote client mode.');
    }
    if (!res.ok) {
        const error = await res.json().catch(() => ({}));
        throw new Error(error.detail || `The remote Ogygia compatibility check failed with HTTP ${res.status}.`);
    }
    const info = await res.json().catch(() => null);
    const capabilities = Array.isArray(info?.capabilities) ? info.capabilities : [];
    const compatible = info?.product === 'ogygia-mail-vault'
        && Number(info?.api_version) >= 1
        && capabilities.includes('remote-client')
        && capabilities.includes('client-bootstrap')
        && capabilities.includes('split-bootstrap')
        && capabilities.includes('bearer-session');
    if (!compatible) {
        throw new Error('The remote Ogygia server does not support this Remote client API. Update and restart the remote server.');
    }
    return info;
}

function useLocalApi() {
    API = '/api';
    clientMode = 'local';
    remoteServerUrl = null;
    remoteAccessToken = null;
    capabilityRefreshPromise = null;
}

function useRemoteApi(serverUrl, accessToken = null, apiBase = null, kind = 'owner') {
    remoteServerUrl = normalizeRemoteServerUrl(serverUrl);
    API = apiBase || `${remoteServerUrl}/${kind === 'agent' ? 'agent' : 'api'}`;
    clientMode = kind === 'agent' ? 'agent' : 'remote';
    remoteAccessToken = accessToken;
}

async function apiDownload(path, suggestedName = '') {
    const generation = clientLifecycleGeneration;
    if (isDelegatedClient()) {
        path = delegatedPath(path);
        await refreshClientCapabilities(); assertResponseGeneration(generation);
        const grants = delegatedRoutePermission(path);
        if (grants && !grants.split(' ').some(hasPermission)) throw permissionError();
        validateDelegatedTarget(path);
    }
    const nativeDownload = typeof desktopClientApi !== 'undefined' && desktopClientApi?.save_archive_download;
    if (nativeDownload && /^https:\/\//.test(API) && /^\/(?:archive\/exports\/[^/]+\/parts\/\d+\/download|exports\/[^/]+\/download|backups\/[^/]+\/download)$/.test(path)) {
        const headers = {}; if (remoteAccessToken) headers.Authorization = 'Bearer ' + remoteAccessToken;
        const max_bytes = path.startsWith('/backups/') ? 20*1024*1024*1024 : path.startsWith('/archive/') ? 24*1024*1024 : 64*1024*1024;
        let result;
        try { result = await desktopClientApi.save_archive_download({url:API + path,server_url:remoteServerUrl,headers,filename:suggestedName || 'ogygia-archive.zip',max_bytes}); }
        catch (error) {
            assertResponseGeneration(generation);
            if (error?.code === 'http_401' || error?.status === 401) disconnectInvalidCredential('Sign-in expired or was revoked. Sign in again.');
            throw error;
        }
        assertResponseGeneration(generation);
        if (result?.status !== 'saved' && result?.status !== 'cancelled') throw new Error('Native archive save failed.');
        return result;
    }
    const {response:res, blob} = await apiBlob(path);
    const blobUrl = URL.createObjectURL(blob);
    const disposition = res.headers.get('Content-Disposition') || '';
    const match = disposition.match(/filename="?([^";]+)"?/i);
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = suggestedName || (match ? match[1] : 'download');
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
}

async function apiRemoteImage(url) {
    try {
        return (await apiBlob('/remote-images', {method:'POST', headers:{'Content-Type':'application/json', Accept:'image/*, application/json'}, body:JSON.stringify({url})})).blob;
    } catch (error) { error.trackerBlocked = error.status === 422; throw error; }
}

async function apiInlineImage(attachmentId) {
    return (await apiBlob(`/inline-images/${attachmentId}`, {headers:{Accept:'image/*, application/json'}})).blob;
}

function setStatus(text) { document.getElementById('statusText').textContent = text; }
function showError(id, msg) { const el = document.getElementById(id); el.textContent = msg; el.classList.remove('hidden'); }
function hideError(id) { document.getElementById(id).classList.add('hidden'); }
function togglePassword(id) { const i = document.getElementById(id); i.type = i.type === 'password' ? 'text' : 'password'; }

function setVaultFileName(vaultPath) {
    const badge = document.getElementById('vaultFileName');
    if (!badge) return;
    if (!vaultPath) {
        badge.textContent = '';
        badge.classList.add('hidden');
        return;
    }
    const parts = String(vaultPath).split(/[\\/]/);
    const vaultName = parts[parts.length - 1] || String(vaultPath);
    badge.textContent = clientMode !== 'local'
        ? `${new URL(remoteServerUrl).host} · ${vaultName}`
        : vaultName;
    badge.classList.remove('hidden');
}

async function refreshVaultStatus() {
    try {
        const status = await api('/status');
        setVaultFileName(status.vault_path || status.vault_name || null);
        return status;
    } catch (_) {
        setVaultFileName(null);
        return null;
    }
}

function formatDate(dateStr) {
    if (!dateStr) return '';
    try {
        const d = new Date(dateStr), now = new Date();
        if (d.toDateString() === now.toDateString()) return d.toLocaleTimeString('en', { hour: '2-digit', minute: '2-digit' });
        if (d.getFullYear() === now.getFullYear()) return d.toLocaleDateString('en', { month: 'short', day: 'numeric' });
        return d.toLocaleDateString('en', { year: 'numeric', month: 'short', day: 'numeric' });
    } catch { return dateStr; }
}

function isAbortError(err) {
    return !!err && (
        err.name === 'AbortError'
        || String(err.message || '').toLowerCase().includes('aborted')
    );
}

function perfEnabled() {
    try {
        return window.localStorage.getItem('ogygiaPerf') === '1';
    } catch (_) {
        return false;
    }
}

function perfNow() {
    if (window.performance && typeof window.performance.now === 'function') {
        return window.performance.now();
    }
    return Date.now();
}

function perfLog(metric, ms, extra = {}) {
    if (!perfEnabled()) return;
    const details = Object.keys(extra).length ? ` ${JSON.stringify(extra)}` : '';
    console.info(`[perf] ${metric}: ${ms.toFixed(1)}ms${details}`);
}

function senderInitials(s) { if (!s) return '?'; const n = s.replace(/<.*>/,'').trim().split(/\s+/); return n.length >= 2 ? (n[0][0]+n[1][0]).toUpperCase() : (n[0][0]||'?').toUpperCase(); }
function senderName(s) { if (!s) return 'Unknown'; const m = s.match(/^"?([^"<]+)"?\s*</); return m ? m[1].trim() : s.replace(/<.*>/,'').trim() || s; }
function escapeHtml(str) { const d = document.createElement('div'); d.textContent = str; return d.innerHTML; }
function formatSize(b) { if (!b) return '0 B'; const u = ['B','KB','MB','GB']; let i=0; while (b>=1024&&i<u.length-1){b/=1024;i++;} return b.toFixed(i===0?0:1)+' '+u[i]; }
