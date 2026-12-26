// One account editor owns receiving, sending and relay. Tabs keep edited data.
let accountSettingsState = null;
let accountSettingsToken = 0;

function accountSettingsIsCurrent(state) {
    return Boolean(state && state === accountSettingsState && state.token === accountSettingsToken
        && state.generation === clientLifecycleGeneration && document.getElementById('accountSettingsDialog') === state.overlay);
}
function accountSettingsBusy(state, pending) {
    state.busy = Math.max(0, state.busy + (pending ? 1 : -1));
}
function resetAccountSettings() {
    accountSettingsToken++;
    const state = accountSettingsState;
    accountSettingsState = null;
    accountConnectionTestToken++;
    if (!state) return;
    state.abort.abort();
    if (state.oauthFlow && state.generation === clientLifecycleGeneration) {
        api('/oauth/cancel', {method:'POST', body:JSON.stringify({flow:state.oauthFlow})}).catch(() => {});
    }
    const link = document.getElementById('oauthLink');
    link?.removeAttribute('href');
    link?.classList.add('hidden');
    if (typeof captureSettingsState !== 'undefined' && captureSettingsState?.accountSettings === state) resetCaptureSettings();
    state.imapDisabledControls?.forEach(([node,disabled]) => { node.disabled = disabled; });
    state.imapDisabledControls = null;
    const form = document.getElementById('accountFormWrap');
    if (form) {
        form.querySelectorAll('input').forEach(input => { input.value = ''; if (input.type === 'checkbox') input.checked = false; });
        form.classList.add('hidden');
        document.getElementById('accountFormHome').append(form);
    }
    state.overlay.querySelectorAll('input,textarea').forEach(input => { input.value = ''; });
    removeOutboundDialog('accountSettingsDialog');
    if (!state.overlay._previousFocus?.isConnected) document.querySelector('#settingsTab-accounts')?.focus();
}
function closeAccountSettings() {
    const state = accountSettingsState;
    if (!state) return true;
    if (state.busy) { state.status.textContent = 'Wait for the settings save to finish before closing.'; return false; }
    if (Object.values(state.dirty).some(Boolean) && !confirm('Discard unsaved account settings?')) return false;
    resetAccountSettings();
    return true;
}
function accountSettingsSaved(state, kind) {
    if (accountSettingsIsCurrent(state)) { state.dirty[kind] = false; state.status.textContent = ''; }
}
function updateAccountSettingsTabs(state) {
    if (!accountSettingsIsCurrent(state)) return;
    state.tabs.smtp.classList.toggle('hidden', !hasPermission('manage_accounts'));
    state.tabs.smtp.disabled = state.accountId == null || !accounts.some(account => Number(account.id) === state.accountId);
    state.tabs.smtp.title = state.accountId == null ? 'Save this account before configuring sending.' : 'Send (SMTP)';
    state.tabs.imap.textContent = state.kind === 'smtp_capture' ? 'Receive (SMTP test)' : 'Receive (IMAP)';
    state.tabs.imap.classList.toggle('hidden', state.kind === 'smtp_capture' && isDelegatedClient());
    if (state.tabs.relay) {
        state.tabs.relay.classList.toggle('hidden', state.kind !== 'smtp_capture' || isDelegatedClient());
        state.tabs.relay.disabled = state.accountId == null;
    }
    if (state.kindPicker) state.kindPicker.disabled = state.accountId != null;
    if (state.accountId == null) state.status.textContent = 'Save this account first, then configure sending.';
}
async function selectAccountSettingsKind(state, kind) {
    if (!accountSettingsIsCurrent(state) || state.accountId != null || !['imap','smtp_capture'].includes(kind)) return;
    if (state.busy || state.imapPromise) { state.kindPicker.value = state.kind; return; }
    if (kind === state.kind) return;
    if (Object.values(state.dirty).some(Boolean) && !confirm('Discard unsaved account settings and change the account type?')) { state.kindPicker.value = state.kind; return; }
    if (typeof captureSettingsState !== 'undefined' && captureSettingsState?.accountSettings === state) resetCaptureSettings();
    const form = document.getElementById('accountFormWrap');
    if (form?.parentElement === state.panels.imap) { form.querySelectorAll('input').forEach(input => { input.value = ''; }); form.classList.add('hidden'); document.getElementById('accountFormHome').append(form); }
    state.panels.imap.replaceChildren(); state.imapLoaded = false; state.kind = kind; state.dirty.imap = false;
    state.providedAccount = null; state.kindPicker.value = kind;
    updateAccountSettingsTabs(state);
    await selectAccountSettingsTab(state, 'imap');
}
async function loadAccountSettingsImap(state, providedAccount) {
    if (state.imapLoaded) return;
    if (state.kind === 'smtp_capture') {
        await renderCaptureSettings(state.panels.imap, {
            accountSettings:state, accountId:state.accountId,
            onSaved:async box => {
                if (!accountSettingsIsCurrent(state)) return;
                state.accountId = Number(box.account_id || box.id); state.providedAccount = box;
                accountSettingsSaved(state, 'imap');
                await renderAccountList();
                if (accountSettingsIsCurrent(state)) updateAccountSettingsTabs(state);
            },
        });
        if (accountSettingsIsCurrent(state)) state.imapLoaded = true;
        return;
    }
    const panel = state.panels.imap;
    const attempt = state.imapLoadAttempt = (state.imapLoadAttempt || 0) + 1;
    const form = document.getElementById('accountFormWrap');
    if (form?.parentElement === panel) { form.classList.add('hidden'); document.getElementById('accountFormHome').append(form); }
    const loading = document.createElement('p'); loading.className = 'p-4 text-sm text-gray-300'; loading.textContent = 'Loading saved IMAP settings…'; panel.replaceChildren(loading);
    try {
        let account = providedAccount;
        if (account === undefined && state.accountId != null) {
            const [settings, policy] = await Promise.all([
                hasPermission('manage_accounts') ? api(`/accounts/${state.accountId}/settings`, {signal:state.abort.signal}) : Promise.resolve({}),
                hasPermission('manage_sync') ? api(`/accounts/${state.accountId}/sync-policy`, {signal:state.abort.signal}) : Promise.resolve({}),
            ]);
            account = {...settings, ...policy, id:state.accountId};
        }
        if (!accountSettingsIsCurrent(state)) return;
        loading.remove();
        panel.append(form);
        populateAccountForm(account || null);
        state.imapLoaded = true;
    } catch (error) {
        if (!accountSettingsIsCurrent(state) || isAbortError(error)) return;
        if (form?.parentElement === panel) { form.classList.add('hidden'); document.getElementById('accountFormHome').append(form); }
        loading.textContent = 'IMAP settings unavailable: ' + error.message;
        panel.replaceChildren(loading);
        const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'm-4 px-3 py-2 bg-gray-800 rounded'; retry.textContent = 'Retry';
        retry.onclick = () => {
            if (accountSettingsIsCurrent(state) && !state.imapLoaded && !state.imapPromise && attempt === state.imapLoadAttempt) selectAccountSettingsTab(state, 'imap').catch(outboundFail);
        };
        panel.append(retry);
    }
}
async function selectAccountSettingsTab(state, kind, focus = false) {
    if (!accountSettingsIsCurrent(state) || !['imap','smtp','relay'].includes(kind) || !state.tabs[kind]) return;
    if (kind === 'relay') requireOwner();
    if (kind === 'imap' && state.kind === 'smtp_capture') requireOwner();
    if (kind === 'smtp') {
        requirePermission('manage_accounts');
        if (state.accountId == null) return;
        requireOutboundAccount(state.accountId);
    }
    if (kind === 'relay' && (state.kind !== 'smtp_capture' || state.accountId == null)) return;
    if (state.busy && state.tab !== kind) { state.status.textContent = 'Wait for the current account operation to finish before changing tabs.'; return; }
    if (state.tab) state.scroll[state.tab] = state.content.scrollTop;
    if (state.tab === 'imap' && kind !== 'imap' && state.kind === 'smtp_capture') clearCaptureCredential();
    state.tab = kind;
    for (const key of Object.keys(state.tabs)) {
        state.tabs[key].setAttribute('aria-selected', String(key === kind));
        state.tabs[key].tabIndex = key === kind ? 0 : -1;
        state.tabs[key].classList.toggle('bg-vault-700', key === kind);
        state.panels[key].classList.toggle('hidden', key !== kind);
    }
    if (focus) state.tabs[kind].focus();
    if (kind === 'imap') {
        if (!state.imapPromise) state.imapPromise = loadAccountSettingsImap(state, state.providedAccount).finally(() => { state.imapPromise = null; });
        await state.imapPromise;
    } else if (kind === 'relay' && !state.relayLoaded) {
        state.relayLoaded = true;
        await renderCaptureRelayPolicy(state, state.panels.relay);
    } else if (kind === 'smtp' && !state.smtpLoaded) {
        state.smtpLoaded = true;
        await renderSmtpSettingsPanel(state.accountId, state.panels.smtp, {
            composeOptions:state.composeOptions,
            isCurrent:() => accountSettingsIsCurrent(state),
            onDirty:() => { if (accountSettingsIsCurrent(state)) state.dirty.smtp = true; },
            onSaved:settings => {
                accountSettingsSaved(state, 'smtp');
                if (accountSettingsIsCurrent(state) && state.kind === 'smtp_capture' && settings?.identities) refreshCaptureRelaySenders(state,settings.identities);
            },
            setBusy:pending => accountSettingsBusy(state, pending),
            openComposer:async () => {
                if (!accountSettingsIsCurrent(state)) return;
                const options = state.composeOptions;
                if (closeAccountSettings()) await openComposer(options || {accountId:state.accountId});
            },
        });
    }
    if (accountSettingsIsCurrent(state) && state.tab === kind) state.content.scrollTop = state.scroll[kind];
}
async function openAccountSettings(accountId = null, options = {}) {
    const account = accounts.find(account => Number(account.id) === Number(accountId));
    if (accountId == null) requireOwner();
    else {
        if (!hasPermission('manage_accounts') && !hasPermission('manage_sync')) requirePermission('manage_accounts');
        accountId = requireOutboundAccount(accountId);
    }
    if ((account?.source_kind === 'smtp_capture' || options.kind === 'smtp_capture') && options.tab !== 'smtp') requireOwner();
    if (options.tab === 'smtp') requirePermission('manage_accounts');
    if (typeof showSettings === 'function') {
        const generation = clientLifecycleGeneration;
        if (!settingsState) await showSettings('accounts');
        else if (settingsState.tab !== 'accounts') await selectSettingsTab('accounts');
        if (generation !== clientLifecycleGeneration || !settingsState || settingsState.tab !== 'accounts') return;
    }
    if (accountSettingsState && !closeAccountSettings()) return;
    const {overlay, dialog} = createOutboundDialog('accountSettingsDialog', accountId == null ? 'New account' : 'Account settings', closeAccountSettings);
    const state = {overlay, token:++accountSettingsToken, generation:clientLifecycleGeneration, accountId,
        abort:new AbortController(), busy:0, dirty:{imap:false,smtp:false,relay:false}, tabs:{}, panels:{}, kind:account?.source_kind || options.kind || 'imap',
        imapLoaded:false, smtpLoaded:false, scroll:{imap:0,smtp:0,relay:0}, providedAccount:options.account, composeOptions:options.composeOptions};
    accountSettingsState = state;
    if (accountId == null) {
        const label = workspaceNode('label','Account type','block text-sm px-3 pt-3');
        const picker = workspaceNode('select'); picker.id = 'accountKind'; picker.className = 'block w-full my-2 bg-gray-800 border border-gray-600 rounded px-3 py-2';
        for (const [value,title] of [['imap','Mailbox (IMAP)'],['smtp_capture','SMTP test account']]) { const option = workspaceNode('option',title); option.value = value; picker.append(option); }
        picker.value = state.kind; picker.onchange = () => selectAccountSettingsKind(state, picker.value).catch(outboundFail);
        state.kindPicker = picker; label.append(picker); dialog.append(label);
    }
    const tablist = document.createElement('div'); tablist.className = 'account-settings-tabs flex flex-wrap gap-2 p-2 border-b border-gray-700 shrink-0';
    tablist.setAttribute('role','tablist'); tablist.setAttribute('aria-label','Account connection settings');
    const content = document.createElement('div'); content.className = 'min-h-0 flex-1 overflow-y-auto';
    state.content = content;
    for (const [kind,label] of [['imap','Receive (IMAP)'],['smtp','Send (SMTP)'],['relay','Relay']]) {
        if (kind === 'relay' && accountId != null && state.kind !== 'smtp_capture') continue;
        const button = document.createElement('button'); button.type = 'button'; button.id = kind === 'imap' ? 'accountTabImap' : kind === 'smtp' ? 'accountTabSmtp' : 'accountTabRelay';
        button.textContent = label; button.className = 'flex-1 px-3 py-3 rounded text-sm font-medium text-white'; button.style.minHeight = '48px';
        button.setAttribute('role','tab'); button.setAttribute('aria-selected','false');
        const panel = document.createElement('section'); panel.id = kind === 'imap' ? 'accountImapPanel' : kind === 'smtp' ? 'accountSmtpPanel' : 'accountRelayPanel';
        panel.className = 'hidden'; panel.setAttribute('role','tabpanel'); panel.setAttribute('aria-labelledby',button.id); button.setAttribute('aria-controls',panel.id);
        state.tabs[kind] = button; state.panels[kind] = panel;
        button.onclick = () => selectAccountSettingsTab(state, kind).catch(outboundFail);
        button.onkeydown = event => {
            if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
            event.preventDefault();
            const keys = Object.keys(state.tabs).filter(key => !state.tabs[key].disabled && !state.tabs[key].classList.contains('hidden')), index = keys.indexOf(state.tab);
            const next = event.key === 'Home' ? keys[0] : event.key === 'End' ? keys.at(-1) : keys[(index + (event.key === 'ArrowRight' ? 1 : keys.length - 1)) % keys.length];
            if (next) selectAccountSettingsTab(state, next, true).catch(outboundFail);
        };
        const markDirty = () => { if (accountSettingsIsCurrent(state) && !(kind === 'imap' && state.kind === 'smtp_capture')) state.dirty[kind] = true; };
        panel.addEventListener('input', markDirty); panel.addEventListener('change', markDirty);
        tablist.append(button); content.append(panel);
    }
    state.status = document.createElement('p'); state.status.id = 'accountSettingsStatus'; state.status.className = 'px-3 text-xs text-gray-300 shrink-0'; state.status.setAttribute('role','status'); state.status.setAttribute('aria-live','polite');
    dialog.append(tablist, state.status, content);
    updateAccountSettingsTabs(state);
    state.tabs[options.tab || 'imap'].focus();
    await selectAccountSettingsTab(state, options.tab || 'imap');
}
