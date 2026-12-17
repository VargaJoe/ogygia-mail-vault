function keyUiSnapshot() { return {generation:clientLifecycleGeneration,settings:typeof settingsState === 'undefined' ? null : settingsState}; }
function keyUiCurrent(snapshot) { return snapshot.generation === clientLifecycleGeneration && (!snapshot.settings || snapshot.settings === settingsState); }
// ── API Key management ─────────────────────────────────────────────

function showCreateApiKeyForm() {
    requirePermission('manage_keys');
    ensureAdvancedKeyControls();
    constrainApiKeyControls();
    document.getElementById('apiKeyFormWrap').classList.remove('hidden');
    document.getElementById('apiKeyCreated').classList.add('hidden');
}

async function createApiKey() {
    requirePermission('manage_keys');
    const snapshot = keyUiSnapshot();
    const perms = [];
    if (document.getElementById('apiKeyPermRead').checked) perms.push('read');
    if (document.getElementById('apiKeyPermSync').checked) perms.push('sync');
    if (document.getElementById('apiKeyPermWrite').checked) perms.push('write');
    for (const scope of ['draft', 'send', 'purge', 'remote_write', 'manage_accounts', 'manage_keys', 'manage_sync', 'backup', 'restore', 'import']) {
        if (document.getElementById(`apiKeyPerm_${scope}`)?.checked) perms.push(scope);
    }
    const data = {
        name: document.getElementById('apiKeyName').value.trim() || 'API Key',
        permissions: perms.join(','),
        account_ids: document.getElementById('apiKeyAccounts').value.trim(),
    };
    try {
        const scope = validateKeySelection(perms, data.account_ids);
        data.sender_ids = validateKeySenderSelection(document.getElementById('apiKeySenders').value, scope);
        data.permissions = perms; data.account_ids = scope;
        const resp = await api('/keys', { method: 'POST', body: JSON.stringify(data) });
        if (!keyUiCurrent(snapshot)) return;
        if (typeof settingsSaved === 'function') settingsSaved('keys');
        document.getElementById('apiKeyFormWrap').classList.add('hidden');
        document.getElementById('apiKeyCreated').classList.remove('hidden');
        document.getElementById('apiKeyValue').textContent = resp.key;
        loadApiKeys();
    } catch (err) { if (keyUiCurrent(snapshot) && !isAbortError(err)) alert('Failed to create API key: ' + err.message); }
}

async function loadApiKeys() {
    requirePermission('manage_keys');
    ensureAdvancedKeyControls();
    const snapshot = keyUiSnapshot();
    try {
        const data = await api('/keys');
        if (!keyUiCurrent(snapshot)) return;
        const list = document.getElementById('apiKeyList');
        const keys = data.keys || [];
        if (!keys.length) { list.innerHTML = '<p class="text-xs text-gray-600">No API keys yet.</p>'; return; }
        list.innerHTML = keys.map(k => `
            <div class="flex items-center justify-between bg-gray-800 rounded px-3 py-2 ${k.revoked ? 'opacity-50' : ''}">
                <div class="min-w-0 flex-1">
                    <div class="text-sm text-gray-300">${escapeHtml(k.name)} <span class="text-xs text-gray-600">${escapeHtml(k.prefix || k.fingerprint || '')}…</span></div>
                    <div class="text-xs text-gray-500">${escapeHtml(k.permissions)} ${k.account_ids ? '· accts: ' + escapeHtml(k.account_ids) : '· all accounts'} · senders: ${escapeHtml(Array.isArray(k.sender_ids) ? k.sender_ids.join(', ') : (k.sender_ids || 'all allowed'))} ${k.revoked ? '· <span class="text-red-400">REVOKED</span>' : ''}</div>
                </div>
                <div class="flex items-center gap-1 ml-2 shrink-0">
                    ${!k.revoked ? `<button onclick="revokeApiKey(${k.id})" class="p-1 text-yellow-500 hover:text-yellow-400 text-xs" title="Revoke"><i class="fas fa-ban"></i></button>` : ''}
                    ${!k.revoked ? `<button onclick="rotateApiKey(${k.id})" class="p-1 text-blue-300 text-xs" title="Rotate key"><i class="fas fa-rotate"></i></button><button onclick="editApiKeyGrant(${k.id})" class="p-1 text-gray-300 text-xs" title="Edit grants and allowed accounts"><i class="fas fa-pen"></i></button>` : ''}
                    ${!isDelegatedClient() ? `<button data-owner-only onclick="deleteApiKey(${k.id})" class="p-1 text-red-500 hover:text-red-400 text-xs" title="Delete"><i class="fas fa-trash"></i></button>` : ''}
                </div>
            </div>
        `).join('');
    } catch (err) { if (keyUiCurrent(snapshot) && !isAbortError(err)) document.getElementById('apiKeyList').textContent = 'Keys unavailable: ' + err.message; }
}

async function revokeApiKey(id) {
    requirePermission('manage_keys');
    const snapshot = keyUiSnapshot();
    if (!confirm('Revoke this API key? It will immediately stop working.')) return;
    try { await api(`/keys/${id}/revoke`, { method: 'POST' }); if (keyUiCurrent(snapshot)) loadApiKeys(); }
    catch (err) { if (keyUiCurrent(snapshot) && !isAbortError(err)) alert('Error: ' + err.message); }
}

async function deleteApiKey(id) {
    requireOwner();
    const snapshot = keyUiSnapshot();
    if (!confirm('Permanently delete this API key?')) return;
    try { await api(`/api-keys/${id}`, { method: 'DELETE' }); if (keyUiCurrent(snapshot)) loadApiKeys(); }
    catch (err) { if (keyUiCurrent(snapshot) && !isAbortError(err)) alert('Error: ' + err.message); }
}

function ensureAdvancedKeyControls() {
    const wrap = document.getElementById('apiKeyFormWrap');
    if (!wrap) return;
    if (document.getElementById('advancedKeyScopes')) { constrainApiKeyControls(); return; }
    const fieldset = document.createElement('fieldset');
    fieldset.id = 'advancedKeyScopes';
    fieldset.className = 'space-y-1 my-3 text-xs text-gray-300';
    const legend = document.createElement('legend'); legend.textContent = 'Additional permissions (off by default)'; fieldset.appendChild(legend);
    const names = { draft: 'Create and edit own encrypted drafts (no sending)', send: 'Submit mail and manage own outbox', purge: 'Permanent local deletion', remote_write: 'Explicit provider changes', manage_accounts: 'Manage account connections', manage_keys: 'Delegate and manage keys', manage_sync: 'Manage sync schedules and policy', backup: 'Encrypted whole-vault backup', restore: 'Restore into a new vault', import: 'Import EML, MBOX and Ogygia EML-ZIP archives' };
    for (const [scope, name] of Object.entries(names)) {
        const label = document.createElement('label'); label.className = 'flex gap-2 items-center';
        const input = document.createElement('input'); input.type = 'checkbox'; input.id = 'apiKeyPerm_' + scope;
        label.append(input, document.createTextNode(name)); fieldset.appendChild(label);
    }
    wrap.appendChild(fieldset);
    const senderLabel = document.createElement('label'); senderLabel.className = 'block text-xs text-gray-300 my-3'; senderLabel.textContent = 'Allowed senders (account_id:identity_id, comma separated; empty inherits caller scope)';
    const senders = document.createElement('input'); senders.id = 'apiKeySenders'; senders.type = 'text'; senders.className = 'block w-full bg-gray-800 border border-gray-700 rounded px-2 py-2 mt-1';
    senderLabel.append(senders); wrap.append(senderLabel);
    constrainApiKeyControls();
}

function constrainApiKeyControls() {
    for (const grant of ['read', 'sync', 'write', 'draft', 'send', 'purge', 'remote_write', 'manage_accounts', 'manage_keys', 'manage_sync', 'backup', 'restore', 'import']) {
        const id = ['read', 'sync', 'write'].includes(grant) ? 'apiKeyPerm' + grant[0].toUpperCase() + grant.slice(1) : 'apiKeyPerm_' + grant;
        const input = document.getElementById(id);
        if (!input) continue;
        input.disabled = !hasPermission(grant);
        if (input.disabled) input.checked = false;
        input.closest('label')?.classList.toggle('hidden', input.disabled);
    }
    const input = document.getElementById('apiKeyAccounts');
    if (isDelegatedClient()) {
        const allowed = clientCapabilities?.account_ids;
        input.placeholder = allowed ? 'Allowed IDs: ' + allowed.join(', ') : 'All caller accounts (leave empty)';
        if (allowed && !input.value.trim()) input.value = allowed.join(',');
        const senders = document.getElementById('apiKeySenders');
        const senderScope = clientCapabilities?.sender_ids;
        if (senders) {
            senders.placeholder = senderScope ? 'Allowed: ' + senderScope.join(', ') : 'All caller sender identities';
            if (senderScope && !senders.value.trim()) senders.value = senderScope.join(',');
        }
    }
}

function validateKeySelection(permissions, accountText, target = null) {
    if (!permissions.length) throw new Error('Choose at least one implemented permission.');
    for (const grant of permissions) requirePermission(grant);
    const raw = accountText.trim();
    if (raw && !/^\d+(\s*,\s*\d+)*$/.test(raw)) throw new Error('Enter comma-separated account IDs.');
    const callerScope = isDelegatedClient() ? clientCapabilities?.account_ids : null;
    const scope = raw ? [...new Set(raw.split(',').map(Number))] : callerScope;
    if (scope && scope.some(id => !accounts.some(account => Number(account.id) === id))) throw new Error('Select existing allowed accounts.');
    if (callerScope && (!scope || scope.some(id => !callerScope.includes(id)))) throw new Error('Child accounts must stay within your current account scope.');
    if (isDelegatedClient() && target) {
        const grants = (target.permissions || '').split(',').map(value => value.trim());
        if (permissions.some(grant => !grants.includes(grant))) throw new Error('Delegated keys can only be narrowed.');
        const targetScope = target.account_ids ? target.account_ids.split(',').map(Number) : null;
        if (targetScope && (!scope || scope.some(id => !targetScope.includes(id)))) throw new Error('Delegated key account scope can only be narrowed.');
    }
    return scope || null;
}

function validateKeySenderSelection(senderText, accountScope, target = null) {
    const raw = senderText.trim();
    if (raw && !/^\d+:[A-Za-z0-9_.-]+(\s*,\s*\d+:[A-Za-z0-9_.-]+)*$/.test(raw)) throw new Error('Enter comma-separated account_id:identity_id sender IDs.');
    const caller = isDelegatedClient() ? (clientCapabilities?.sender_ids ?? null) : null;
    const selection = raw ? [...new Set(raw.split(',').map(value => value.trim()))] : caller;
    if (selection && selection.some(value => !accounts.some(account => Number(account.id) === Number(value.split(':')[0])) || (accountScope && !accountScope.includes(Number(value.split(':')[0]))))) throw new Error('Sender accounts must stay within the selected account scope.');
    if (caller !== null && (!Array.isArray(caller) || !selection || selection.some(value => !caller.includes(value)))) throw permissionError('Child sender scope cannot exceed your sender scope.');
    if (isDelegatedClient() && target) {
        const targetScope = Array.isArray(target.sender_ids) ? target.sender_ids : (target.sender_ids ? target.sender_ids.split(',') : null);
        if (targetScope && (!selection || selection.some(value => !targetScope.includes(value)))) throw new Error('Delegated key sender scope can only be narrowed.');
    }
    return selection || null;
}

function hasVaultTransferPermission(grant) {
    return hasPermission(grant) && (!isDelegatedClient() || clientCapabilities?.account_ids === null);
}

function requireVaultTransferPermission(grant) {
    requirePermission(grant);
    if (!hasVaultTransferPermission(grant)) { const error = new Error('Whole-vault account scope is required for ' + grant + '.'); error.status = 403; throw error; }
}

async function rotateApiKey(id) {
    requirePermission('manage_keys');
    const snapshot = keyUiSnapshot();
    if (!confirm('Rotate this key? Its old credential stops working immediately. Child keys keep their current boundaries.')) return;
    try {
        const response = await api('/keys/' + id + '/rotate', { method: 'POST' });
        if (!keyUiCurrent(snapshot)) return;
        document.getElementById('apiKeyCreated').classList.remove('hidden');
        document.getElementById('apiKeyValue').textContent = response.key;
        if (keyUiCurrent(snapshot)) await loadApiKeys();
    } catch (error) { if (keyUiCurrent(snapshot) && !isAbortError(error)) alert(error.message); }
}

async function editApiKeyGrant(id) {
    requirePermission('manage_keys');
    const snapshot = keyUiSnapshot();
    try {
        const result = await api('/keys');
        if (!keyUiCurrent(snapshot)) return;
        const key = result.keys.find(item => item.id === id);
        if (!key) throw new Error('Key no longer exists.');
        const permissions = prompt('Implemented permissions, comma separated:', key.permissions);
        if (permissions === null) return;
        const accountText = prompt('Allowed account IDs, comma separated; empty inherits your current account scope:', key.account_ids || '');
        if (accountText === null) return;
        const selectedPermissions = permissions.split(',').map(v => v.trim()).filter(Boolean);
        const scope = validateKeySelection(selectedPermissions, accountText, key);
        const senderText = prompt('Allowed sender IDs (account_id:identity_id); empty inherits your current sender scope:', Array.isArray(key.sender_ids) ? key.sender_ids.join(',') : (key.sender_ids || ''));
        if (senderText === null) return;
        const senderScope = validateKeySenderSelection(senderText, scope, key);
        await api('/keys/' + id, { method: 'PUT', body: JSON.stringify({ name: key.name, permissions: selectedPermissions, account_ids: scope, sender_ids: senderScope }) });
        if (keyUiCurrent(snapshot)) await loadApiKeys();
    } catch (error) { if (keyUiCurrent(snapshot) && !isAbortError(error)) alert(error.message); }
}
