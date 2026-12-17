// Features describe server support. Only permissions authorize client actions.
function isDelegatedClient() { return clientMode === 'agent'; }
function hasPermission(grant) {
    return !isDelegatedClient() || Boolean(clientCapabilities?.permissions?.includes(grant));
}
function permissionError(message = 'This API key does not allow this operation.') {
    const error = new Error(message); error.status = 403; error.code = 'client_permission_denied'; return error;
}
function requirePermission(grant) { if (!hasPermission(grant)) throw permissionError(); }
function requireOwner() { if (isDelegatedClient()) throw permissionError('This operation requires owner sign-in.'); }

// Deny unknown delegated paths before sending anything. This supplements the server.
function delegatedRoutePermission(path, opts = {}) {
    const route = path.split('?')[0];
    const method = (opts.method || 'GET').toUpperCase();
    if (['/capabilities', '/client/bootstrap', '/status/metadata'].includes(route) && method === 'GET') return null;
    if (route === '/capture/mailboxes' && method === 'GET') return 'read';
    if (/^\/capture\/mailboxes\/\d+\/relay$/.test(route) && method === 'GET') return 'read';
    if (/^\/capture\/mailboxes\/\d+\/messages\/\d+\/relay(?:-preview)?$/.test(route) && method === 'POST') return 'read send';
    if (/^\/capture\/mailboxes\/\d+\/messages$/.test(route) && ['GET','DELETE'].includes(method)) return method === 'GET' ? 'read' : 'purge';
    if (/^\/outbound\/identities$/.test(route) && method === 'GET') return 'draft send';
    if (/^\/outbound\/context$/.test(route) && method === 'POST') return 'draft send';
    if (/^\/outbound\/drafts(?:\/[^/]+(?:\/attachments(?:\/[^/]+)?)?)?$/.test(route)) return 'draft';
    if (/^\/outbound\/submissions$/.test(route) && method === 'POST') return 'send';
    if (/^\/outbound\/outbox(?:\/[^/]+(?:\/(?:cancel|retry|resume|resolve|filing\/retry))?)?$/.test(route)) return 'send';
    if (/^\/outbound\/accounts\/\d+\/smtp(?:\/test)?$/.test(route)) return 'manage_accounts';
    if (/^\/keys(?:\/\d+(?:\/(?:revoke|rotate))?)?$/.test(route)) return 'manage_keys';
    if (/^\/archive\/imports(?:\/.*)?$/.test(route)) return 'import';
    if (/^\/archive\/exports(?:\/.*)?$/.test(route)) return 'read';
    if (/^\/backups(?:\/[^/]+(?:\/download)?)?$/.test(route)) return 'backup';
    if (/^\/restores(?:\/validate|\/[^/]+(?:\/commit)?)$/.test(route)) return 'restore';
    if (/^\/accounts\/\d+\/(?:settings|test-connection)$/.test(route)) return 'manage_accounts';
    if (/^\/accounts\/\d+\/sync-policy$/.test(route) || /^\/sync\/schedules(?:\/[^/]+)?$/.test(route)) return 'manage_sync';
    if (route === '/sync/status' && method === 'GET') return 'read sync';
    if (/^\/jobs(?:\/[^/]+)?$/.test(route) && method === 'GET') return 'read';
    if (/^\/accounts\/\d+\/remote-folders$/.test(route) || /^\/jobs(?:\/[^/]+(?:\/(?:stop|retry))?)?$/.test(route) || route === '/sync') return 'sync';
    if (/^\/remote-actions(?:\/.*)?$/.test(route)) return 'remote_write';
    if (/^\/purge\/(?:preview|apply)$/.test(route)) return 'purge';
    if (/^\/local-folders(?:\/rename)?$/.test(route) || /^\/labels\/(?:preview|rename|merge)$/.test(route)) return 'write';
    if (/^\/messages\/\d+\/(?:read|flag|spam|move|labels|trash|restore)$/.test(route) && method !== 'GET') return 'write';
    if (/^\/bulk(?:\/[^/]+\/undo)?$/.test(route)) return 'write';
    if (/^\/rules\/apply-existing$/.test(route)) return 'write';
    if (/^\/(?:views|filters)(?:\/[^/]+)?$/.test(route)) return method === 'GET' ? 'read' : 'write';
    if ((method === 'GET' && (/^\/messages(?:\/.*)?$/.test(route) || /^\/inline-images\/\d+$/.test(route) || /^\/exports\/[^/]+(?:\/download)?$/.test(route) || ['/accounts', '/folders', '/labels', '/operations', '/events', '/search/status'].includes(route)))
        || (method === 'POST' && ['/query', '/query/count', '/rules/preview', '/exports', '/remote-images'].includes(route))) return 'read';
    throw permissionError('This function is unavailable with API-key sign-in.');
}

function delegatedPath(path) {
    if (path.startsWith('/api-keys')) return path.replace('/api-keys', '/keys');
    if (path.split('?')[0] === '/status') return '/status/metadata';
    return path;
}

function validateDelegatedTarget(path, opts = {}) {
    if (!isDelegatedClient()) return;
    const scope = clientCapabilities?.account_ids;
    const check = ids => {
        if (!Array.isArray(ids)) ids = [ids];
        if (scope !== null && ids.some(id => !scope?.includes(Number(id)))) throw permissionError('This API key does not allow the selected account.');
    };
    const url = new URL(path, 'https://client.invalid');
    const account = url.pathname.match(/^\/(?:outbound\/)?accounts\/(\d+)\//);
    if (account) check(account[1]);
    const captureMailbox = url.pathname.match(/^\/capture\/mailboxes\/(\d+)(?:\/|$)/);
    if (captureMailbox) check(captureMailbox[1]);
    if (typeof validateCaptureRelayTarget === 'function') validateCaptureRelayTarget(url);
    if (url.searchParams.has('account_id')) check(url.searchParams.get('account_id'));
    if (url.searchParams.has('account_ids')) check(url.searchParams.get('account_ids').split(','));
    let body;
    try { if (typeof opts.body === 'string') body = JSON.parse(opts.body); } catch (_) { throw new Error('Invalid request body.'); }
    const inspect = object => {
        if (!object || typeof object !== 'object') return;
        if (object.account_id != null) check(object.account_id);
        if (object.account_ids != null) check(object.account_ids);
        for (const name of ['filters','selector']) inspect(object[name]);
    };
    inspect(body);
    if (url.pathname === '/outbound/context') requirePermission('read');
    if (url.pathname === '/outbound/submissions' && body?.draft_id != null) requirePermission('draft');
    if (typeof validateOutboundRequestTarget === 'function' && url.pathname.startsWith('/outbound/')) validateOutboundRequestTarget(url, body);
    if (/^\/accounts\/\d+\/sync-policy$/.test(url.pathname) && (body?.sync_mark_read != null || body?.sync_archive != null)) requireOwner();
    if (/^\/keys(?:\/\d+)?$/.test(url.pathname) && Array.isArray(body?.permissions) && body.permissions.some(grant => !hasPermission(grant))) throw permissionError('A child key cannot exceed this key’s permissions.');
    if (/^\/keys(?:\/\d+)?$/.test(url.pathname) && body && Object.prototype.hasOwnProperty.call(body, 'sender_ids')) {
        const callerSenders = clientCapabilities?.sender_ids;
        if (Array.isArray(callerSenders) && (!Array.isArray(body.sender_ids) || body.sender_ids.some(sender => !callerSenders.includes(sender)))) throw permissionError('A child key cannot exceed this key’s sender scope.');
    }
}

function applyClientPermissions() {
    document.querySelectorAll('[data-permission], [data-owner-only]').forEach(node => {
        const grants = (node.dataset.permission || '').split(' ').filter(Boolean);
        const allowed = (!node.hasAttribute('data-owner-only') || !isDelegatedClient())
            && (!grants.length || grants.some(hasPermission)) && (!node.hasAttribute('data-read-required') || hasPermission('read'));
        node.toggleAttribute('data-permission-denied', !allowed);
        if ('disabled' in node) node.disabled = !allowed;
    });
    const badge = document.getElementById('clientAccessMode');
    if (badge) badge.textContent = isDelegatedClient() ? 'API key · ' + (clientCapabilities?.permissions?.join(', ') || 'no grants') : 'Owner';
    if (typeof updateCaptureSyncControl === 'function') updateCaptureSyncControl();
}

async function refreshClientCapabilities() {
    if (!isDelegatedClient()) return null;
    const generation = clientLifecycleGeneration, token = remoteAccessToken, base = API;
    if (capabilityRefreshPromise?.generation === generation && capabilityRefreshPromise.token === token && capabilityRefreshPromise.base === base) return capabilityRefreshPromise.promise;
    const refresh = {generation, token, base, promise:null};
    capabilityRefreshPromise = refresh;
    refresh.promise = (async () => {
        const response = await fetch(base + '/capabilities', {headers:{Authorization:`Bearer ${token}`}, credentials:'omit', cache:'no-store', redirect:'error', signal:AbortSignal.timeout(10000)});
        const result = await response.json().catch(() => null);
        if (generation !== clientLifecycleGeneration) { const error = new Error('Session changed.'); error.name = 'AbortError'; throw error; }
        if (!response.ok) {
            const error = new Error(response.status === 401 ? 'The API key is invalid or revoked. Sign in again.' : 'Could not verify API-key permissions.'); error.status = response.status;
            if (response.status === 401) disconnectInvalidCredential(error.message);
            throw error;
        }
        if (!Array.isArray(result?.permissions)) throw new Error('The server returned an invalid capability response.');
        const changed = clientCapabilities && JSON.stringify([clientCapabilities.permissions, clientCapabilities.account_ids, clientCapabilities.sender_ids]) !== JSON.stringify([result.permissions,result.account_ids,result.sender_ids]);
        clientCapabilities = result;
        applyClientPermissions();
        if (changed) {
            // Clear sensitive rows/dialogs before obtaining a fresh scoped bootstrap.
            clientLifecycleGeneration++;
            exitApp();
            useRemoteApi(remoteServerUrl, token, base, 'agent');
            clientCapabilities = result;
            const nextGeneration = clientLifecycleGeneration;
            const bootstrapResponse = await fetch(base + '/client/bootstrap', {headers:{Authorization:`Bearer ${token}`},credentials:'omit',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(30000)});
            const bootstrap = await bootstrapResponse.json();
            if (nextGeneration !== clientLifecycleGeneration) { const error = new Error('Session changed.'); error.name = 'AbortError'; throw error; }
            if (!bootstrapResponse.ok) throw permissionError('Access changed. Sign in again.');
            clientCapabilities = bootstrap.capabilities;
            // New-generation secondary loads must not join this old request.
            if (capabilityRefreshPromise === refresh) capabilityRefreshPromise = null;
            enterApp(bootstrap);
            const error = new Error('Access changed; review the refreshed view.'); error.name = 'AbortError'; throw error;
        }
        return result;
    })().finally(() => { if (capabilityRefreshPromise === refresh) capabilityRefreshPromise = null; });
    return refresh.promise;
}

function startCapabilityRefresh() {
    if (capabilityTimer) clearInterval(capabilityTimer);
    capabilityTimer = isDelegatedClient() ? setInterval(() => {
        if (!document.hidden && !nativeClientBackground) refreshClientCapabilities().catch(error => { if (!isAbortError(error)) setStatus(error.message); });
    }, 15000) : null;
}
