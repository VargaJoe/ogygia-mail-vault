// ── Accounts ─────────────────────────────────────────────────────────
let accountConnectionTestToken = 0;
function isCaptureAccount(account) { return account?.source_kind === 'smtp_capture'; }

async function loadAccounts() {
    const generation = clientLifecycleGeneration;
    try {
        const data = await api(hasPermission('read') ? '/accounts' : '/client/bootstrap');
        if (generation !== clientLifecycleGeneration) return;
        accounts = data.accounts || [];
        renderAccountFilter();
    } catch (err) { if (generation === clientLifecycleGeneration && !isAbortError(err)) setStatus('Accounts unavailable: ' + err.message); throw err; }
}

function renderAccountFilter() {
    const sel = document.getElementById('accountFilter');
    sel.innerHTML = '<option value="">All accounts</option>' +
        accounts.map(a => `<option value="${a.id}">${escapeHtml(a.name || a.imap_user)}</option>`).join('');
    if (filterAccountId) sel.value = filterAccountId;
    if (typeof updateCaptureSyncControl === 'function') updateCaptureSyncControl();
}

async function handleAccountFilter(val) {
    const kind = currentOutboundView || (!hasPermission('read') ? (hasPermission('draft') ? 'drafts' : hasPermission('send') ? 'outbox' : null) : null);
    requirePermission(kind === 'drafts' ? 'draft' : kind === 'outbox' ? 'send' : 'read');
    const nextId = val ? Number(val) : null, generation = clientLifecycleGeneration, request = ++outboundNavigationSeq;
    if (nextId !== null && (!Number.isInteger(nextId) || !accounts.some(account => Number(account.id) === nextId) || (isDelegatedClient() && clientCapabilities?.account_ids !== null && !clientCapabilities?.account_ids?.includes(nextId)))) throw permissionError('Choose an allowed account.');
    if (typeof outboundComposer !== 'undefined' && outboundComposer && !await closeComposer()) { renderAccountFilter(); return; }
    if (generation !== clientLifecycleGeneration || request !== outboundNavigationSeq) return;
    resetWorkspaceQuery();
    filterAccountId = nextId;
    currentLabel = null;
    selectedIds.clear(); selectionActive = false;
    closeReader();
    if (kind) await showOutboundList(kind);
    else loadEmails();
    if (hasPermission('read')) setTimeout(() => { if (generation === clientLifecycleGeneration) { loadFolders(); loadLabels(); } }, 0);
}

// Accounts panel

function showAccountsPanel() { return showSettings('accounts'); }
function closeAccountsModal() { return closeSettings(); }

async function renderAccountList() {
    const generation = clientLifecycleGeneration;
    try { await loadAccounts(); } catch (err) { return; }
    if (generation !== clientLifecycleGeneration) return;
    const el = document.getElementById('accountList');
    if (accounts.length === 0) {
        el.innerHTML = '<p class="text-sm text-gray-500 text-center py-4">No allowed accounts.</p>';
        return;
    }
    el.innerHTML = accounts.map((a, idx) => {
        const capture = isCaptureAccount(a);
        const editable = capture ? !isDelegatedClient() || hasPermission('manage_accounts') : hasPermission('manage_accounts') || hasPermission('manage_sync');
        return `
        <div class="bg-gray-800 rounded-lg p-3 border border-gray-700 flex items-center justify-between ${!capture && a.enabled === false ? 'opacity-50' : ''}"
             draggable="${!isDelegatedClient()}" data-acct-id="${a.id}" data-acct-idx="${idx}"
             ondragstart="acctDragStart(event)" ondragover="acctDragOver(event)" ondrop="acctDrop(event)"
             ondragenter="event.currentTarget.classList.add('border-vault-500')"
             ondragleave="event.currentTarget.classList.remove('border-vault-500')">
            <div class="flex items-center gap-2 min-w-0">
                <span data-owner-only class="${isDelegatedClient() ? 'hidden' : ''} cursor-grab text-gray-600 hover:text-gray-400 mr-0.5" title="Drag to reorder">
                    <i class="fas fa-grip-vertical text-xs"></i>
                </span>
                <span class="acct-dot" style="background:${a.enabled === false ? '#6b7280' : acctColor(a.id)}"></span>
                <div class="min-w-0">
                    <div class="text-sm font-medium text-white truncate">
                        ${escapeHtml(a.name || a.imap_user)}
                        ${!capture && a.enabled === false ? '<span class="text-xs text-gray-500 ml-1">(disabled)</span>' : ''}
                    </div>
                    ${capture ? '<div class="text-xs text-vault-300">SMTP test source · receives directly; no IMAP sync</div>' : a.imap_user ? `<div class="text-xs text-gray-500 truncate">${escapeHtml(a.imap_user)} · ${escapeHtml(a.imap_host)}</div>` : ''}
                    <div class="${capture || a.max_messages == null ? 'hidden' : ''} flex items-center gap-2 mt-0.5">
                        <span class="text-xs text-gray-500"><i class="fas fa-envelope-open-text text-[10px]"></i> ${a.max_messages > 0 ? 'last ' + a.max_messages : 'all'}</span>
                        ${a.sync_mark_read ? '<span class="text-xs text-blue-400"><i class="fas fa-eye text-[10px]"></i> mark read</span>' : ''}
                        ${a.sync_archive ? '<span class="text-xs text-amber-400"><i class="fas fa-box-archive text-[10px]"></i> archive</span>' : ''}
                        ${!a.sync_mark_read && !a.sync_archive ? '<span class="text-xs text-gray-600">no server changes</span>' : ''}
                    </div>
                </div>
            </div>
            <div class="flex items-center gap-1 shrink-0 ml-2">
                <button data-permission="manage_accounts" onclick="toggleAccountEnabled(${a.id}, ${a.enabled ? 'true' : 'false'})" class="${capture || !hasPermission('manage_accounts') || a.enabled == null ? 'hidden' : ''} p-1.5 ${a.enabled ? 'text-green-400 hover:text-yellow-400' : 'text-gray-500 hover:text-green-400'} transition-colors" title="${a.enabled ? 'Disable account' : 'Enable account'}">
                    <i class="fas fa-${a.enabled ? 'toggle-on' : 'toggle-off'} text-sm"></i>
                </button>
                <button onclick="editAccount(${a.id}).catch(outboundFail)" class="${editable ? '' : 'hidden'} p-1.5 text-gray-400 hover:text-vault-400 transition-colors" title="Account settings" aria-label="Account settings">
                    <i class="fas fa-pen text-xs"></i>
                </button>
                <button data-owner-only onclick="confirmDeleteAccount(${a.id})" class="${capture || isDelegatedClient() ? 'hidden' : ''} p-1.5 text-gray-400 hover:text-red-400 transition-colors" title="Delete">
                    <i class="fas fa-trash text-xs"></i>
                </button>
            </div>
        </div>
    `; }).join('');
}

function showAccountForm(acct) {
    if (!acct) requireOwner();
    else if (!hasPermission('manage_accounts') && !hasPermission('manage_sync')) requirePermission('manage_accounts');
    return openAccountSettings(acct?.id ?? null, {account:acct || null});
}
function reflectMailAuth(provider) {
    const connected = Boolean(provider);
    const local = clientMode === 'local';
    document.getElementById('oauthHelp').classList.toggle('hidden', !local);
    document.getElementById('acctPass').parentElement.classList.toggle('hidden', connected || !hasPermission('manage_accounts'));
    for (const id of ['acctHost', 'acctUser', 'acctPort', 'acctSsl', 'acctPass']) {
        document.getElementById(id).disabled = connected || !hasPermission('manage_accounts');
    }
    const label = provider === 'gmail' ? 'Gmail' : 'Outlook';
    document.getElementById('oauthMode').textContent = connected ? label + ' OAuth connected' : 'Password or app password';
    document.getElementById('oauthDisconnect').classList.toggle('hidden', !local || !connected);
    document.getElementById('oauthGmail').classList.toggle('hidden', !local || (connected && provider !== 'gmail'));
    document.getElementById('oauthOutlook').classList.toggle('hidden', !local || (connected && provider !== 'outlook'));
}

function clearOAuthLink() {
    const link = document.getElementById('oauthLink');
    link.removeAttribute('href');
    link.classList.add('hidden');
}

async function changeMailAuth(provider) {
    requireOwner();
    const state = accountSettingsState;
    if (clientMode !== 'local' || !accountSettingsIsCurrent(state) || state.busy || state.oauthPending) return;
    const status = document.getElementById('oauthStatus');
    if (!state.accountId || state.dirty.imap) {
        status.textContent = 'Save your IMAP settings first. Leave the password blank for a new OAuth account.';
        return;
    }
    if (!confirm(provider ? 'After mailbox verification, replace the saved IMAP credential with OAuth? SMTP will follow if it reuses IMAP authentication.' :
        'Remove local tokens and turn off IDLE? Save a new password or reconnect before syncing. Revoke consent separately at the provider.')) return;
    const base = `/accounts/${state.accountId}/oauth`;
    const request = (suffix, body) => api(base + suffix, {method:body ? 'POST' : 'DELETE', body:JSON.stringify(body), signal:state.abort.signal});
    const alive = () => accountSettingsIsCurrent(state);
    state.oauthPending = true;
    const inputs = ['acctHost', 'acctUser', 'acctPort', 'acctSsl', 'acctPass', 'acctIdle'].map(id => document.getElementById(id));
    const previous = inputs.map(node => node.disabled);
    inputs.forEach(node => { node.disabled = true; });
    let completed = false;
    try {
        if (provider) {
            status.textContent = 'Preparing sign-in…';
            const {url, flow} = await request('/start', {provider});
            if (!alive()) return;
            state.oauthFlow = flow;
            const expected = provider === 'gmail' ? 'https://accounts.google.com' : 'https://login.microsoftonline.com';
            if (new URL(url).origin !== expected) throw new Error('Unexpected sign-in address.');
            const link = document.getElementById('oauthLink');
            link.href = url;
            link.classList.remove('hidden');
            status.textContent = 'Open the link in your system browser on the vault computer. Return here within five minutes.';
            while (alive()) {
                await new Promise(resolve => setTimeout(resolve, 1500));
                if (!alive()) return;
                const result = await request('/finish', {flow});
                if (result.status === 'connected') break;
                if (result.status !== 'waiting') throw new Error('Sign-in did not finish.');
            }
        } else {
            await request('');
        }
        if (!alive()) return;
        document.getElementById('acctPass').value = '';
        if (!provider) {
            document.getElementById('acctIdle').checked = false;
            document.getElementById('acctIdleStatus').textContent = 'Monitoring disabled.';
        }
        completed = true;
        reflectMailAuth(provider);
        document.getElementById('acctIdle').disabled = false;
        status.textContent = provider ? 'Mailbox verified. To send with OAuth, choose IMAP authentication on the SMTP tab.' : 'Disconnected. Enter a new password or sign in again.';
        await renderAccountList();
    } catch (error) {
        if (alive() && !isAbortError(error)) status.textContent = error.message;
    } finally {
        state.oauthFlow = null;
        state.oauthPending = false;
        if (alive()) {
            if (!completed) inputs.forEach((node, i) => { node.disabled = previous[i]; });
            clearOAuthLink();
        }
    }
}

function populateAccountForm(acct) {
    if (isCaptureAccount(acct)) throw new Error('SMTP test accounts do not use IMAP settings.');
    if (!acct) requireOwner();
    else if (!hasPermission('manage_accounts') && !hasPermission('manage_sync')) requirePermission('manage_accounts');
    const wrap = document.getElementById('accountFormWrap');
    wrap.classList.remove('hidden');
    document.getElementById('accountFormTitle').textContent = acct ? 'Edit Account' : 'New Account';
    document.getElementById('acctEditId').value = acct ? acct.id : '';
    document.getElementById('accountSaveStatus').textContent = '';
    document.getElementById('acctName').value = acct ? (acct.name || '') : '';
    document.getElementById('acctHost').value = acct ? acct.imap_host || '' : 'imap.gmail.com';
    document.getElementById('acctPort').value = acct ? acct.imap_port || 993 : 993;
    document.getElementById('acctUser').value = acct ? acct.imap_user || '' : '';
    document.getElementById('acctPass').value = '';
    document.getElementById('acctSsl').checked = acct ? !!acct.use_ssl : true;
    document.getElementById('acctMarkRead').checked = acct ? !!acct.sync_mark_read : false;
    document.getElementById('acctArchive').checked = acct ? !!acct.sync_archive : false;
    document.getElementById('acctMaxMessages').value = acct ? (acct.max_messages !== null && acct.max_messages !== undefined ? acct.max_messages : 200) : 200;
    document.getElementById('acctSyncFolders').value = acct ? (acct.sync_folders || '') : '';
    const roles = typeof acct?.mailbox_roles === 'string' ? JSON.parse(acct.mailbox_roles || '{}') : (acct?.mailbox_roles || {});
    document.getElementById('acctArchiveMailbox').value = roles.archive?.mailbox || roles.archive || '';
    if (acct) document.getElementById('acctPass').placeholder = '(leave blank to keep current)';
    else document.getElementById('acctPass').placeholder = 'App-specific password';
    let providerControls = document.getElementById('accountProviderControls');
    if (!providerControls) {
        providerControls = document.createElement('div');
        providerControls.id = 'accountProviderControls';
        providerControls.className = 'mt-3 p-3 border border-gray-700 rounded text-xs';
        const label = document.createElement('label');
        const optIn = document.createElement('input'); optIn.id = 'acctRemoteWrite'; optIn.type = 'checkbox'; optIn.className = 'mr-2';
        label.dataset.ownerOnly = ''; label.append(optIn, document.createTextNode('Allow explicit provider changes for this account'));
        const help = document.createElement('p'); help.className = 'text-gray-400 mt-1';
        help.textContent = 'Owner opt-in. Delegated provider changes also require remote_write. Import-only keys leave provider flags and folders unchanged.';
        const test = document.createElement('button'); test.id = 'testSavedAccountConnectionBtn'; test.type = 'button'; test.className = 'mt-2 px-3 py-2 bg-gray-800 border border-gray-600 rounded text-vault-300'; test.textContent = 'Test saved connection';
        test.dataset.permission = 'manage_accounts'; test.classList.toggle('hidden', !hasPermission('manage_accounts')); test.addEventListener('click', testSavedAccountConnection);
        const status = document.createElement('p'); status.id = 'accountConnectionStatus'; status.className = 'mt-2 text-gray-300'; status.setAttribute('role', 'status'); status.setAttribute('aria-live', 'polite');
        providerControls.append(label, help, test, status); wrap.append(providerControls);
    }
    providerControls.classList.toggle('hidden', !acct);
    accountConnectionTestToken++;
    document.getElementById('accountConnectionStatus').textContent = 'Tests the saved IMAP settings. Save edits before testing.';
    document.getElementById('testSavedAccountConnectionBtn').disabled = false;
    document.getElementById('testSavedAccountConnectionBtn').textContent = 'Test saved connection';
    document.getElementById('testSavedAccountConnectionBtn').removeAttribute('aria-busy');
    document.getElementById('testSavedAccountConnectionBtn').classList.toggle('hidden', !hasPermission('manage_accounts'));
    document.getElementById('acctRemoteWrite').checked = !!acct?.remote_write_enabled;
    document.getElementById('acctRemoteWrite').disabled = isDelegatedClient();
    // Hide and disable each independently authorized form section. Disabled
    // required inputs must not block a policy-only submission.
    for (const id of ['acctName', 'acctHost', 'acctPort', 'acctUser', 'acctPass', 'acctSsl']) {
        const input = document.getElementById(id); input.disabled = !hasPermission('manage_accounts');
        const container = input.closest('label') || input.parentElement;
        container.classList.toggle('hidden', input.disabled);
    }
    const policySection = document.getElementById('acctMaxMessages').closest('.border-t');
    policySection.classList.toggle('hidden', !hasPermission('manage_sync'));
    for (const id of ['acctMaxMessages', 'acctSyncFolders', 'acctArchiveMailbox']) document.getElementById(id).disabled = !hasPermission('manage_sync');
    for (const id of ['acctMarkRead', 'acctArchive']) {
        const input = document.getElementById(id); input.disabled = isDelegatedClient();
        input.closest('label').classList.toggle('hidden', isDelegatedClient());
    }
    const idle = document.getElementById('acctIdle');
    idle.checked = Boolean(acct?.idle_enabled);
    idle.disabled = isDelegatedClient() || (clientMode !== 'local' && acct?.idle_enabled == null);
    document.getElementById('acctIdleStatus').textContent = idle.disabled
        ? 'Open a saved account on an IDLE-enabled server to configure monitoring.'
        : (acct?.idle_status ? 'Last check: ' + acct.idle_status : '');
    document.getElementById('oauthStatus').textContent = clientMode === 'local' ? ''
        : 'Open Ogygia on the vault computer to connect or disconnect OAuth.';
    clearOAuthLink();
    reflectMailAuth(acct?.oauth_provider);
    applyClientPermissions();
}

function hideAccountForm() {
    return closeAccountSettings();
}

async function editAccount(id) {
    if (isCaptureAccount(accounts.find(account => Number(account.id) === Number(id)))) return openAccountSettings(id, {tab:isDelegatedClient() ? 'smtp' : 'imap'});
    if (!hasPermission('manage_accounts') && !hasPermission('manage_sync')) requirePermission('manage_accounts');
    return openAccountSettings(id);
}

async function saveAccount(e) {
    e.preventDefault();
    const editId = document.getElementById('acctEditId').value;
    if (!editId) requireOwner();
    else if (!hasPermission('manage_accounts') && !hasPermission('manage_sync')) requirePermission('manage_accounts');
    const state = accountSettingsState;
    if (!accountSettingsIsCurrent(state) || !state.imapLoaded) return;
    if (String(state.accountId ?? '') !== String(editId)) throw permissionError('Reopen the selected account before saving.');
    if (state.oauthPending) { state.status.textContent = 'Finish signing in or close the editor first.'; return; }
    if (state.busy) { state.status.textContent = 'Wait for the current settings save to finish.'; return; }
    const alive = () => accountSettingsIsCurrent(state);
    const request = (path, opts) => {
        if (!alive()) { const error = new Error('Account settings changed.'); error.name = 'AbortError'; throw error; }
        return api(path, {...opts, signal:state.abort.signal});
    };
    const userVal = document.getElementById('acctUser').value.trim();
    const hostVal = document.getElementById('acctHost').value.trim();
    const nameVal = document.getElementById('acctName').value.trim();
    const maxMessagesRaw = parseInt(document.getElementById('acctMaxMessages').value, 10);
    const maxMessagesVal = Number.isNaN(maxMessagesRaw) ? 200 : Math.max(0, maxMessagesRaw);
    const data = {
        name: nameVal || userVal,
        imap_host: hostVal,
        imap_port: parseInt(document.getElementById('acctPort').value) || 993,
        imap_user: userVal,
        use_ssl: document.getElementById('acctSsl').checked,
        sync_mark_read: document.getElementById('acctMarkRead').checked,
        sync_archive: document.getElementById('acctArchive').checked,
        max_messages: maxMessagesVal,
        sync_folders: document.getElementById('acctSyncFolders').value.trim(),
        mailbox_roles: { archive: document.getElementById('acctArchiveMailbox').value.trim() },
    };
    const idle = document.getElementById('acctIdle');
    if (!isDelegatedClient() && !idle.disabled) data.idle_enabled = idle.checked;
    const passVal = document.getElementById('acctPass').value;
    const form = document.getElementById('accountFormWrap');
    const controls = [...form.querySelectorAll('input,select,button,textarea')].map(node => [node,node.disabled]);
    state.imapDisabledControls = controls;
    controls.forEach(([node]) => { node.disabled = true; });
    accountSettingsBusy(state, true);
    const status = document.getElementById('accountSaveStatus'); status.textContent = 'Saving IMAP settings…';

    try {
        if (editId) {
            // Update existing
            if (passVal) data.imap_pass = passVal;
            const policy = {};
            for (const key of ['sync_mark_read', 'sync_archive', 'max_messages', 'sync_folders', 'mailbox_roles']) { policy[key] = data[key]; delete data[key]; }
            if (isDelegatedClient()) { delete policy.sync_mark_read; delete policy.sync_archive; }
            if (hasPermission('manage_accounts')) await request(`/accounts/${editId}/settings`, { method: 'PUT', body: JSON.stringify(data) });
            if (hasPermission('manage_sync')) await request(`/accounts/${editId}/sync-policy`, { method: 'PUT', body: JSON.stringify(policy) });
            if (!isDelegatedClient()) await request(`/accounts/${editId}/remote-write`, { method: 'PUT', body: JSON.stringify({ enabled: document.getElementById('acctRemoteWrite').checked }) });
        } else {
            // Create new
            data.imap_pass = passVal;
            const created = await request('/accounts', { method: 'POST', body: JSON.stringify(data) });
            if (!alive()) return;
            if (!Number.isInteger(Number(created.account_id)) || Number(created.account_id) <= 0) throw new Error('The server did not acknowledge the new account.');
            state.accountId = Number(created.account_id);
            document.getElementById('acctEditId').value = String(state.accountId);
            document.getElementById('acctPass').placeholder = '(leave blank to keep current)';
            document.getElementById('accountFormTitle').textContent = 'Edit Account';
            document.getElementById('accountProviderControls').classList.remove('hidden');
        }
        if (!alive()) return;
        document.getElementById('acctPass').value = '';
        accountSettingsSaved(state, 'imap');
        if ('idle_enabled' in data) {
            document.getElementById('acctIdleStatus').textContent = data.idle_enabled
                ? 'Monitoring requested. Reopen settings to check the connection.'
                : 'Monitoring disabled.';
        }
        status.textContent = 'IMAP settings saved.';
        await renderAccountList();
        if (alive()) updateAccountSettingsTabs(state);
    } catch (err) { if (alive() && !isAbortError(err)) status.textContent = 'Failed to save IMAP settings: ' + err.message; }
    finally {
        accountSettingsBusy(state, false);
        if (alive()) { controls.forEach(([node,disabled]) => { node.disabled = disabled; }); state.imapDisabledControls = null; applyClientPermissions(); }
    }
}

async function testSavedAccountConnection() {
    requirePermission('manage_accounts');
    if (accountSettingsState?.busy) return;
    const id = document.getElementById('acctEditId').value;
    if (!id) return;
    const button = document.getElementById('testSavedAccountConnectionBtn');
    if (button.getAttribute('aria-busy') === 'true') return;
    const status = document.getElementById('accountConnectionStatus');
    const token = ++accountConnectionTestToken, generation = clientLifecycleGeneration;
    const alive = () => token === accountConnectionTestToken && generation === clientLifecycleGeneration && document.getElementById('acctEditId').value === id && !document.getElementById('accountFormWrap').classList.contains('hidden');
    button.disabled = true; button.setAttribute('aria-busy', 'true'); button.textContent = 'Testing…'; status.textContent = 'Testing the saved IMAP connection…';
    try {
        requirePermission('manage_accounts');
        const result = await api(`/accounts/${id}/test-connection`, { method: 'POST' });
        if (alive()) status.textContent = `IMAP connection verified. ${result.folders.length} mailbox(es) available.`;
    } catch (err) { if (alive() && !isAbortError(err)) status.textContent = 'IMAP connection failed: ' + err.message; }
    finally { if (alive()) { button.disabled = false; button.removeAttribute('aria-busy'); button.textContent = 'Test saved connection'; } }
}

async function confirmDeleteAccount(id) {
    requireOwner();
    const acct = accounts.find(a => a.id === id);
    if (isCaptureAccount(acct)) return showCaptureMailbox(id);
    if (!confirm(`Delete account "${acct?.name || acct?.imap_user}"?\n\nThis will also delete all downloaded emails for this account.`)) return;
    try {
        await api(`/accounts/${id}`, { method: 'DELETE' });
        await renderAccountList();
        loadEmails();
    } catch (err) { alert('Failed to delete: ' + err.message); }
}

async function toggleAccountEnabled(id, currentlyEnabled) {
    if (isCaptureAccount(accounts.find(account => Number(account.id) === Number(id)))) return showCaptureMailbox(id);
    requirePermission('manage_accounts');
    try {
        await api(`/accounts/${id}${isDelegatedClient() ? '/settings' : ''}`, { method: 'PUT', body: JSON.stringify({ enabled: !currentlyEnabled }) });
        await renderAccountList();
    } catch (err) { alert('Failed to toggle account: ' + err.message); }
}

async function detectRemoteFolders() {
    requirePermission('sync');
    requirePermission('manage_sync');
    const editId = document.getElementById('acctEditId').value;
    if (!editId) { alert('Save the account first, then use Detect.'); return; }
    const input = document.getElementById('acctSyncFolders');
    const state = accountSettingsState;
    const alive = () => accountSettingsIsCurrent(state) && String(state.accountId) === String(editId);
    if (!alive() || state.busy) return;
    const startingValue = input.value, token = state.detectToken = (state.detectToken || 0) + 1;
    try {
        input.placeholder = 'Detecting…';
        const data = await api(`/accounts/${editId}/remote-folders`);
        if (!alive() || token !== state.detectToken) return;
        if (state.busy || input.value !== startingValue) {
            document.getElementById('accountSaveStatus').textContent = 'Detection results were not applied because settings changed. Run Detect again.';
            return;
        }
        const folders = (data.folders || []).filter(f => f && f !== 'INBOX');
        // Prepend INBOX and show all detected
        input.value = ['INBOX', ...folders].join(', ');
        state.dirty.imap = true;
        setStatus(`Detected ${folders.length + 1} folders.`);
    } catch (err) {
        if (alive() && token === state.detectToken && !isAbortError(err)) document.getElementById('accountSaveStatus').textContent = 'Failed to detect folders: ' + err.message;
    } finally {
        if (alive() && token === state.detectToken) input.placeholder = 'INBOX';
    }
}
