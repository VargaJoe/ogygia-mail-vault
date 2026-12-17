// One Settings entry for configuration and mail operations. Tabs retain edits.
let settingsState = null;
let settingsHistoryCleanup = false;
let settingsHistoryPending = null;
let settingsHistoryResolve = null;
const settingsPanels = new Map();
const SETTINGS_TABS = [['accounts','Accounts'],['capture','SMTP test mail'],['security','Security'],['keys','API keys'],['rules','Filters & Rules'],['archive','Archive & Recovery'],['workspace','Mail operations']];
function settingsAllowed(tab) {
    if (tab === 'accounts') return ['read','manage_accounts','manage_sync'].some(hasPermission);
    if (tab === 'capture') return !isDelegatedClient();
    if (tab === 'security') return !isDelegatedClient() || Boolean(savedRemoteProfile) || Boolean(typeof desktopClientApi !== 'undefined' && desktopClientApi?.load_background_settings);
    if (tab === 'keys') return hasPermission('manage_keys');
    if (tab === 'rules') return hasPermission('read');
    if (tab === 'archive') return hasPermission('read') || hasPermission('import') || ['backup','restore'].some(hasVaultTransferPermission);
    if (tab === 'workspace') return ['read','sync','manage_sync','remote_write','purge'].some(hasPermission);
    return false;
}
function settingsCurrent(state) { return Boolean(state && state === settingsState && state.generation === clientLifecycleGeneration && state.overlay.isConnected); }
function settingsSaved(tab) { settingsState?.dirty.delete(tab); }
function settingsHasEdits() { return Boolean(settingsState?.dirty.size || (accountSettingsState && Object.values(accountSettingsState.dirty).some(Boolean))); }
function settingsMoveContent() {
    if (settingsPanels.size) return;
    const make = key => { const panel = document.createElement('section'); panel.id = 'settingsPanel-' + key; panel.className = 'settings-panel hidden'; panel.setAttribute('role','tabpanel'); panel.setAttribute('aria-labelledby','settingsTab-' + key); settingsPanels.set(key,panel); return panel; };
    for (const [key] of SETTINGS_TABS) make(key);
    const accountHome = document.getElementById('accountsModal').firstElementChild;
    const keySection = document.getElementById('apiKeyList').parentElement;
    settingsPanels.get('keys').append(keySection);
    for (const id of ['accountList','addAccountBtn']) settingsPanels.get('accounts').append(document.getElementById(id));
    accountHome.classList.add('hidden');
    for (const [key,id] of [['security','changePasswordModal'],['rules','filtersModal']]) {
        const home = document.getElementById(id).firstElementChild;
        for (const child of [...home.children].slice(1)) settingsPanels.get(key).append(child);
    }
    const security = settingsPanels.get('security');
    const help = workspaceNode('p','The master password encrypts this vault. Remembered client sign-in belongs to this device. Encrypted backups use their own separate password.','text-sm text-gray-400 mb-4');
    security.prepend(help);
    const desktop = workspaceNode('div'); desktop.id = 'settingsDesktopBackground'; security.append(desktop);
    const services = workspaceNode('div'); services.id = 'settingsServices'; security.append(services);
    const forget = workspaceButton('Forget saved connection and sign out', () => forgetRemoteProfile()); forget.id = 'settingsForgetProfile'; security.append(forget);
    for (const [key,panel] of settingsPanels) {
        panel.addEventListener('input', () => { if (settingsState && !['archive','workspace','capture'].includes(key)) settingsState.dirty.add(key); });
        panel.addEventListener('change', () => { if (settingsState && !['archive','workspace','capture'].includes(key)) settingsState.dirty.add(key); });
    }
    const schedules = workspaceNode('div'); schedules.id = 'settingsSchedules'; settingsPanels.get('accounts').append(schedules);
}
async function showSettings(tab = null) {
    if (tab && !settingsAllowed(tab)) throw permissionError('This Settings section is unavailable with your current access.');
    const generation = clientLifecycleGeneration;
    if (settingsHistoryPending) await settingsHistoryPending;
    if (generation !== clientLifecycleGeneration) return;
    if (outboundComposer && !await closeComposer()) return;
    if (generation !== clientLifecycleGeneration) return;
    settingsMoveContent();
    if (!settingsState) {
        workspaceNavigationGeneration++;
        const {overlay,dialog} = createOutboundDialog('settingsModal','Settings',() => closeSettings());
        overlay.classList.add('settings-overlay'); dialog.classList.add('settings-dialog');
        const state = {overlay,dialog,generation,tab:null,dirty:new Set(),loaded:new Set(),busy:false,scroll:{},tabs:{}}; settingsState = state;
        const tablist = workspaceNode('div',null,'settings-tabs'); tablist.setAttribute('role','tablist'); tablist.setAttribute('aria-label','Settings sections');
        const content = workspaceNode('div',null,'settings-content'); state.content = content;
        for (const [key,label] of SETTINGS_TABS) {
            if (!settingsAllowed(key)) continue;
            const button = workspaceButton(label,() => selectSettingsTab(key).catch(outboundFail)); button.id = 'settingsTab-' + key; button.setAttribute('role','tab'); button.setAttribute('aria-controls','settingsPanel-' + key); state.tabs[key] = button;
            button.onkeydown = event => {
                if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
                event.preventDefault(); const keys = Object.keys(state.tabs), index = keys.indexOf(state.tab);
                const next = event.key === 'Home' ? keys[0] : event.key === 'End' ? keys.at(-1) : keys[(index + (event.key === 'ArrowRight' ? 1 : keys.length - 1)) % keys.length];
                selectSettingsTab(next,true).catch(outboundFail);
            };
            tablist.append(button); content.append(settingsPanels.get(key));
        }
        dialog.append(tablist,content);
        if (window.history?.pushState) { state.historyBase = window.history.state; window.history.pushState({ogygiaSettings:true},''); state.historyGuard = true; }
    }
    return selectSettingsTab(tab || settingsState.tab || (settingsState.tabs.accounts ? 'accounts' : settingsState.tabs.archive ? 'archive' : Object.keys(settingsState.tabs)[0]), true);
}
async function selectSettingsTab(tab, focus = false) {
    if (!settingsAllowed(tab)) throw permissionError('This Settings section is unavailable with your current access.');
    const state = settingsState; if (!settingsCurrent(state)) return;
    if (accountSettingsState && !closeAccountSettings()) return;
    if (state.busy) return;
    if (state.tab) state.scroll[state.tab] = state.content.scrollTop;
    if (state.tab === 'archive' && tab !== 'archive') resetArchiveView();
    if (state.tab === 'capture' && tab !== 'capture' && typeof clearCaptureCredential === 'function') clearCaptureCredential();
    if (state.tab !== tab) workspaceNavigationGeneration++;
    state.tab = tab;
    if (tab !== 'workspace') state.workspaceReturn = null;
    document.getElementById('workspaceModal')?.classList.toggle('hidden',tab !== 'workspace');
    for (const [key,button] of Object.entries(state.tabs)) {
        const active = key === tab; button.setAttribute('aria-selected',String(active)); button.tabIndex = active ? 0 : -1; settingsPanels.get(key).classList.toggle('hidden',!active);
    }
    state.content.scrollTop = state.scroll[tab] || 0;
    if (focus) state.tabs[tab].focus();
    applyClientPermissions();
    if (tab === 'security') {
        const panel = settingsPanels.get(tab); panel.querySelector('form').classList.toggle('hidden',isDelegatedClient());
        document.getElementById('settingsForgetProfile').classList.toggle('hidden',!savedRemoteProfile);
        await renderDesktopBackground(state,document.getElementById('settingsDesktopBackground'));
        if (!settingsCurrent(state)) return;
        const services = document.getElementById('settingsServices');
        services.classList.toggle('hidden',isDelegatedClient());
        if (!isDelegatedClient()) await renderBackgroundServices(state,services);
    }
    if (tab === 'archive') { await renderArchiveSettings(settingsPanels.get(tab)); return; }
    if (tab === 'capture') { await renderCaptureAccountNavigation(state, settingsPanels.get(tab)); return; }
    if (tab === 'workspace') {
        const body = document.getElementById('workspacePanelBody');
        if (state.workspaceRendered && body?.isConnected && (workspaceCurrentTab !== 'results' || state.workspaceResultVersion === workspaceResultVersion)) return body;
        state.workspaceRendered = true;
        state.workspaceResultVersion = workspaceResultVersion;
        return showWorkspacePanel(workspaceCurrentTab,true).catch(error => { if (settingsCurrent(state)) state.workspaceRendered = false; throw error; });
    }
    if (state.loaded.has(tab)) return;
    state.loaded.add(tab);
    try {
        if (tab === 'accounts') {
            await renderAccountList();
            if (settingsCurrent(state) && hasPermission('manage_sync')) await renderWorkspaceSync(document.getElementById('settingsSchedules'),true);
        } else if (tab === 'keys') { requirePermission('manage_keys'); await loadApiKeys(); }
        else if (tab === 'rules') {
            requirePermission('read'); const list = document.getElementById('filterList');
            if (!document.getElementById('applyExistingRulesBtn')) { const b = workspaceButton('Preview rules on current search',previewExistingRules,'read'); b.id='applyExistingRulesBtn'; list.before(b); }
            await renderFilterList();
        }
    } catch (error) { if (settingsCurrent(state)) { state.loaded.delete(tab); throw error; } }
}

async function renderBackgroundServices(state, panel) {
    const status = await api('/services');
    if (!settingsCurrent(state)) return;
    const local = status.mode === 'local';
    panel.replaceChildren();
    panel.append(workspaceNode('h3',local ? 'Persistent service access' : 'Background services','font-semibold mt-4 mb-2'));
    panel.append(workspaceNode('p',local
        ? 'Off by default. Enable to let this app access this vault before sign-in on future starts. This does not keep the app running or start it automatically. Turning access off stops current service workers; unlock again to allow work for this app session. Restored work requires separate review.'
        : 'Signing out or closing a view leaves approved work running while the server runs. Restored work requires separate review.','text-sm text-gray-400 mb-2'));
    panel.append(workspaceNode('p',status.enabled ? (status.running ? 'Enabled and running' : 'Enabled; service authentication unavailable')
        : local && status.running ? 'Off; approved work can continue until this app exits' : 'Disabled','text-sm mb-2'));
    const control = workspaceButton(local
        ? (status.enabled ? 'Disable persistent service access' : 'Enable persistent service access')
        : (status.enabled ? 'Disable background services' : 'Enable background services'), () => (async () => {
        control.disabled = true;
        try {
            await api('/services',{method:'PUT',body:JSON.stringify({enabled:!status.enabled})});
            if (settingsCurrent(state)) await renderBackgroundServices(state,panel);
        } finally { control.disabled = false; }
    })().catch(outboundFail));
    panel.append(control);
}
async function renderDesktopBackground(state, panel) {
    const bridge = typeof desktopClientApi === 'undefined' ? null : desktopClientApi;
    panel.replaceChildren();
    panel.classList.toggle('hidden',!bridge?.load_background_settings);
    if (!bridge?.load_background_settings) return;
    const status = await bridge.load_background_settings();
    if (!settingsCurrent(state)) return;
    panel.append(workspaceNode('h3','Keep this app running','font-semibold mt-4 mb-2'));
    panel.append(workspaceNode('p','Off by default. When enabled, closing the window keeps Ogygia in the notification area. Use Show to reopen it or Quit to fully exit. This setting does not enable persistent vault access or automatic startup. A remote server continues independently.','text-sm text-gray-400 mb-2'));
    panel.append(workspaceNode('p',!status.supported ? (status.reason || 'A working notification area is unavailable in this desktop session.') : status.enabled ? 'On; closing the window hides it' : 'Off; closing the window exits the app','text-sm mb-2'));
    const control = workspaceButton(status.enabled ? 'Disable background running' : 'Enable background running', () => (async () => {
        control.disabled = true;
        try {
            await bridge.save_background_settings({enabled:!status.enabled});
            if (settingsCurrent(state)) await renderDesktopBackground(state,panel);
        } finally { control.disabled = !status.supported; }
    })().catch(outboundFail));
    control.disabled = !status.supported;
    panel.append(control);
}
function returnFromSettingsWorkspace() {
    const state = settingsState;
    if (!settingsCurrent(state) || state.tab !== 'workspace' || !state.workspaceReturn || state.busy) return false;
    const target = state.workspaceReturn; state.workspaceReturn = null;
    selectSettingsTab(target.tab,true).then(() => {
        if (settingsCurrent(state) && state.tab === target.tab && target.focus?.isConnected) target.focus.focus();
    }).catch(outboundFail);
    return true;
}
function resetSettings() {
    const state = settingsState; settingsState = null;
    if (typeof resetCaptureSettings === 'function') resetCaptureSettings();
    if (typeof resetArchiveView === 'function') resetArchiveView();
    if (!state) return;
    workspaceNavigationGeneration++;
    document.getElementById('workspaceModal')?.remove();
    workspaceCurrentTab = 'search';
    if (state.historyGuard && window.history?.state?.ogygiaSettings) window.history.replaceState(state.historyBase,'');
    for (const panel of settingsPanels.values()) {
        panel.querySelectorAll('input,textarea').forEach(input => { if (input.type === 'checkbox') input.checked = false; else input.value = ''; });
        panel.classList.add('hidden'); document.getElementById('accountsModal').append(panel);
    }
    document.getElementById('apiKeyValue').textContent = '';
    document.getElementById('apiKeyCreated').classList.add('hidden');
    document.getElementById('apiKeyFormWrap').classList.add('hidden'); hideFilterForm();
    removeOutboundDialog('settingsModal');
}
function closeSettings(fromHistory = false) {
    const state = settingsState; if (!state) return true;
    if (accountSettingsState) return closeAccountSettings();
    if (state.busy) { setStatus('Wait for the settings save to finish.'); return false; }
    if (returnFromSettingsWorkspace()) return false;
    if (state.dirty.size && !confirm('Discard unsaved Settings changes?')) return false;
    const history = state.historyGuard && window.history?.state?.ogygiaSettings;
    if (fromHistory) state.historyGuard = false;
    resetSettings();
    if (history && !fromHistory) {
        settingsHistoryCleanup = true;
        settingsHistoryPending = new Promise(resolve => { settingsHistoryResolve = resolve; });
        window.history.back();
    }
    return true;
}
window.addEventListener('popstate', () => {
    if (settingsHistoryCleanup) {
        settingsHistoryCleanup = false;
        settingsHistoryPending = null;
        const resolve = settingsHistoryResolve; settingsHistoryResolve = null; resolve?.();
        return;
    }
    const state = settingsState; if (!state?.historyGuard) return;
    if (returnFromSettingsWorkspace()) { window.history.pushState({ogygiaSettings:true},''); return; }
    state.historyGuard = false;
    closeSettings(true);
    if (settingsState === state) { window.history.pushState({ogygiaSettings:true},''); state.historyGuard = true; }
});
window.addEventListener('beforeunload',event => { if (settingsHasEdits() || settingsState?.busy) { event.preventDefault(); event.returnValue = ''; } });
