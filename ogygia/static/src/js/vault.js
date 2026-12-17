// Native secrets are loaded only for an explicit login attempt. Browser storage is metadata-only.
function showSignInLoading() {
    const screen = document.getElementById('signInLoading');
    if (!screen) return;
    const owner = ++signInLoadingOwner;
    screen.classList.remove('hidden');
    document.getElementById('lockScreen').inert = true;
    document.getElementById('signInLoadingMessage').textContent = 'Connecting to your vault…';
    document.getElementById('signInLoadingHint').textContent = 'Signing in with your saved credentials.';
    if (signInLoadingTimer) clearTimeout(signInLoadingTimer);
    signInLoadingTimer = setTimeout(() => {
        document.getElementById('signInLoadingHint').textContent = 'Connecting is taking longer than usual. You can wait or use another sign-in.';
    }, 8000);
    return owner;
}

function hideSignInLoading(owner = null) {
    if (owner !== null && owner !== signInLoadingOwner) return;
    if (signInLoadingTimer) clearTimeout(signInLoadingTimer);
    signInLoadingTimer = null;
    document.getElementById('signInLoading')?.classList.add('hidden');
    document.getElementById('lockScreen').inert = false;
}

function cancelAutomaticLogin() {
    // Retire this attempt before revealing editable connection fields. A late
    // successful owner unlock is disposed by unlockRemoteOwner's generation check.
    invalidateLoginInput();
    automaticLoginOffline = false;
    loginInProgress = false;
    activeLoginGeneration = null;
    const button = document.getElementById('unlockBtn');
    button.disabled = false;
    button.innerHTML = '<i class="fas fa-lock-open"></i> Sign in';
    useLocalApi();
    exitApp();
    hideSignInLoading();
}

function browserRemoteProfile() {
    try {
        const value = JSON.parse(window.localStorage.getItem(REMOTE_PROFILE_STORAGE_KEY));
        if (!value || typeof value !== 'object' || !value.server_url) return null;
        return {server_url:String(value.server_url),vault_name:String(value.vault_name || ''),dns_server:String(value.dns_server || ''),credential_kind:value.credential_kind === 'agent' ? 'agent' : 'owner',trusted:false};
    } catch (_) { return null; }
}

function selectedCredentialKind() {
    return selectedSource === 'remote' && document.getElementById('remoteCredentialKind').value === 'agent' ? 'agent' : 'owner';
}

function invalidateLoginInput() {
    clientLifecycleGeneration++;
    automaticLoginSuppressed = true;
    automaticLoginRequested = false;
}

function updateCredentialKind(invalidate = true) {
    if (invalidate) { clientLifecycleGeneration++; document.getElementById('unlockPassword').value = ''; automaticLoginSuppressed = true; }
    const agent = selectedCredentialKind() === 'agent';
    document.getElementById('unlockSecretLabel').textContent = agent ? 'Private API key' : 'Master Password';
    document.getElementById('unlockPassword').placeholder = agent ? 'Enter private API key' : 'Enter master password';
    document.getElementById('remoteVaultName').closest('div').classList.toggle('hidden', agent);
}

function updateRemoteProfileControls() {
    document.getElementById('remoteTrustFields').classList.toggle('hidden', !desktopClientApi);
    document.getElementById('forgetRemoteProfileBtn').classList.toggle('hidden', !savedRemoteProfile);
    document.getElementById('remoteProfileHint').textContent = desktopClientApi
        ? 'Remembered sign-in reconnects automatically on app restart and return.'
        : 'This browser remembers connection details only. Passwords and API keys are never saved.';
}

function configureAndroidClientUi() {
    document.body.classList.add('android-client');
    document.getElementById('sourceTabs').classList.add('hidden');
    document.getElementById('remoteAdvancedToggle').classList.add('hidden');
    document.getElementById('remoteAdvancedFields').classList.add('hidden');
    document.getElementById('remoteDnsServer').value = '';
    document.getElementById('remoteDnsServer').disabled = true;
    document.getElementById('androidDnsHint').classList.remove('hidden');
    document.getElementById('trustRemoteDeviceDescription').textContent = 'Save this password or API key with Android Keystore protection. Anyone who can unlock this phone can use this sign-in.';
}

function assertClientLifecycle(generation) { assertResponseGeneration(generation); }

function bestEffortRemoteLock(lockUrl, token) {
    if (!token) return;
    fetch(lockUrl, {method:'POST',headers:{Authorization:'Bearer '+token},credentials:'omit',redirect:'error',keepalive:true}).catch(() => {});
}

async function unlockRemoteOwner(apiBase, body, generation) {
    // A late successful unlock owns a server session even after local teardown.
    // Parse that token so it can be retired before discarding a stale response.
    const response = await fetch(apiBase + '/client/unlock', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body),
        credentials:'omit', redirect:'error', signal:AbortSignal.timeout(30000),
    });
    const result = await response.json().catch(() => ({}));
    if (generation !== clientLifecycleGeneration) {
        if (response.ok && result.access_token) bestEffortRemoteLock(apiBase + '/lock', result.access_token);
        assertClientLifecycle(generation);
    }
    if (!response.ok) {
        const error = new Error('Owner sign-in failed. Check the password and selected vault.');
        error.status = response.status; throw error;
    }
    if (!result.access_token) throw new Error('The server returned an invalid owner sign-in response.');
    return result;
}

function applyRemoteProfile(profile) {
    if (!profile) return;
    document.getElementById('remoteServerUrl').value = profile.server_url || '';
    document.getElementById('remoteVaultName').value = profile.vault_name || '';
    document.getElementById('remoteDnsServer').value = profile.dns_server || '';
    document.getElementById('remoteCredentialKind').value = profile.credential_kind === 'agent' ? 'agent' : 'owner';
    document.getElementById('trustRemotePassword').checked = profile.trusted === true;
    updateCredentialKind(false);
    if (profile.dns_server) {
        document.getElementById('remoteAdvancedFields').classList.remove('hidden');
        document.getElementById('remoteAdvancedIcon').className = 'fas fa-chevron-down mr-1';
    }
}

async function restoreRemoteProfile(preferDesktop = false) {
    const generation = clientLifecycleGeneration;
    let profile = null;
    if (desktopClientApi) {
        try { profile = await desktopClientApi.load_remote_profile(); }
        catch (_) { showError('lockError', 'Could not load the protected sign-in. Enter your credentials manually.'); }
    }
    assertClientLifecycle(generation);
    if (!profile && (!preferDesktop || !savedRemoteProfile)) profile = browserRemoteProfile();
    if (profile) {
        savedRemoteProfile = {server_url:profile.server_url,vault_name:profile.vault_name || '',dns_server:profile.dns_server || '',credential_kind:profile.credential_kind === 'agent' ? 'agent' : 'owner',trusted:profile.trusted === true};
        if (!document.getElementById('lockScreen').classList.contains('hidden')) {
            switchSource('remote', false);
            applyRemoteProfile(profile);
        }
    }
    updateRemoteProfileControls();
    return profile;
}

async function persistRemoteProfile(secret, trustOverride = null, profileOverride = null) {
    const profile = profileOverride ? {...profileOverride} : {server_url:normalizeRemoteServerUrl(document.getElementById('remoteServerUrl').value),vault_name:document.getElementById('remoteVaultName').value.trim(),dns_server:document.getElementById('remoteDnsServer').value.trim(),credential_kind:selectedCredentialKind()};
    const remember = Boolean(desktopClientApi && (trustOverride ?? document.getElementById('trustRemotePassword').checked));
    const generation = clientLifecycleGeneration;
    let saved = {...profile,trusted:false};
    if (desktopClientApi) {
        saved = await desktopClientApi.save_remote_profile({...profile,remember_login:remember,trust_password:remember,password:remember && profile.credential_kind === 'owner' ? secret : '',api_key:remember && profile.credential_kind === 'agent' ? secret : ''});
        assertClientLifecycle(generation);
        window.localStorage.removeItem(REMOTE_PROFILE_STORAGE_KEY);
    } else { window.localStorage.setItem(REMOTE_PROFILE_STORAGE_KEY, JSON.stringify(profile)); }
    savedRemoteProfile = {...profile,trusted:saved.trusted === true};
    updateRemoteProfileControls();
}

async function forgetRemoteProfile() {
    automaticLoginSuppressed = true;
    automaticLoginOffline = false;
    const mode = clientMode, base = API, token = remoteAccessToken;
    clientLifecycleGeneration++;
    if (mode === 'remote') bestEffortRemoteLock(base+'/lock',token);
    if (clientMode !== 'local') { useLocalApi(); exitApp(); }
    try { if (desktopClientApi) await desktopClientApi.forget_remote_profile(); }
    catch (_) { showError('lockError', 'Could not remove the saved sign-in. Try again.'); return; }
    window.localStorage.removeItem(REMOTE_PROFILE_STORAGE_KEY);
    savedRemoteProfile = null;
    ['remoteServerUrl','remoteVaultName','remoteDnsServer','unlockPassword'].forEach(id => document.getElementById(id).value = '');
    document.getElementById('trustRemotePassword').checked = false;
    updateRemoteProfileControls();
}

function disconnectInvalidCredential(message) {
    automaticLoginSuppressed = true;
    automaticLoginOffline = false;
    clientLifecycleGeneration++;
    useLocalApi(); exitApp(); switchSource('remote',false);
    showError('lockError',message);
}

async function attemptAutomaticLogin() {
    if (!desktopClientApi || automaticLoginSuppressed || nativeClientBackground || loginInProgress || document.getElementById('lockScreen').classList.contains('hidden')) return;
    if (automaticLoginPending) return automaticLoginPending;
    const loadingOwner = showSignInLoading();
    automaticLoginPending = (async () => {
        const profile = await restoreRemoteProfile(true);
        if (!profile?.trusted || automaticLoginSuppressed || nativeClientBackground) return;
        const secret = profile.credential_kind === 'agent' ? profile.api_key : profile.password;
        if (!secret) return;
        await handleUnlock({preventDefault(){}}, {automatic:true,secret});
    })().catch(error => { if (!isAbortError(error)) showError('lockError', 'Could not restore sign-in. Enter your credentials manually.'); })
        .finally(() => { hideSignInLoading(loadingOwner); automaticLoginPending = null; if (automaticLoginRequested) { automaticLoginRequested = false; queueMicrotask(attemptAutomaticLogin); } });
    return automaticLoginPending;
}

function switchTab(tab) {
    hideError('lockError');
    const uf = document.getElementById('unlockForm'), cf = document.getElementById('createForm');
    const createButton = document.getElementById('tabCreate');
    const localButton = document.getElementById('sourceLocal');
    const remoteButton = document.getElementById('sourceRemote');
    const creating = tab === 'create' && selectedSource === 'local' && !isAndroidClient;
    if (!creating) {
        uf.classList.remove('hidden'); cf.classList.add('hidden');
    } else {
        uf.classList.add('hidden'); cf.classList.remove('hidden');
    }
    const remote = selectedSource === 'remote';
    createButton.disabled = remote || isAndroidClient;
    createButton.className = creating
        ? 'w-10 shrink-0 py-2 rounded-md text-sm font-medium bg-green-600 text-white transition-colors'
        : createButton.disabled
            ? 'w-10 shrink-0 py-2 rounded-md text-sm font-medium text-gray-700 opacity-50 cursor-not-allowed transition-colors'
            : 'w-10 shrink-0 py-2 rounded-md text-sm font-medium text-gray-400 hover:text-white transition-colors';
    localButton.className = !remote && !creating
        ? 'flex-1 py-2 px-3 rounded-md text-sm font-medium bg-vault-700 text-white transition-colors'
        : 'flex-1 py-2 px-3 rounded-md text-sm font-medium text-gray-400 hover:text-white transition-colors';
    remoteButton.className = remote
        ? 'flex-1 py-2 px-3 rounded-md text-sm font-medium bg-vault-700 text-white transition-colors'
        : 'flex-1 py-2 px-3 rounded-md text-sm font-medium text-gray-400 hover:text-white transition-colors';
    createButton.setAttribute('aria-pressed', String(creating));
    localButton.setAttribute('aria-pressed', String(!remote && !creating));
    remoteButton.setAttribute('aria-pressed', String(remote));
}

function switchSource(source, invalidate = true) {
    if (invalidate) { clientLifecycleGeneration++; automaticLoginSuppressed = true; document.getElementById('unlockPassword').value = ''; }

    selectedSource = isAndroidClient || source === 'remote' ? 'remote' : 'local';
    const remote = selectedSource === 'remote';
    switchTab('unlock');
    document.getElementById('localVaultFields').classList.toggle('hidden', remote);
    document.getElementById('remoteServerFields').classList.toggle('hidden', !remote);
    document.getElementById('storageHint').innerHTML = remote
        ? '<i class="fas fa-cloud mr-1"></i> No local vault is opened in remote mode.'
        : '<i class="fas fa-hard-drive mr-1"></i> All changes are saved automatically to the encrypted vault file.';
    if (remote) {
        setTimeout(() => document.getElementById('remoteServerUrl').focus(), 0);
    } else {
        useLocalApi();
        refreshVaultList();
    }
}

function toggleRemoteAdvanced() {
    const fields = document.getElementById('remoteAdvancedFields');
    const icon = document.getElementById('remoteAdvancedIcon');
    const opening = fields.classList.contains('hidden');
    fields.classList.toggle('hidden', !opening);
    icon.className = `fas fa-chevron-${opening ? 'down' : 'right'} mr-1`;
    if (opening) setTimeout(() => document.getElementById('remoteDnsServer').focus(), 0);
}


// ── Vault operations ─────────────────────────────────────────────────

async function handleUnlock(e, options = {}) {
    e.preventDefault(); hideError('lockError');
    if (loginInProgress) return;
    loginInProgress = true;
    const lifecycleGeneration = ++clientLifecycleGeneration;
    activeLoginGeneration = lifecycleGeneration;
    const btn = document.getElementById('unlockBtn');
    btn.disabled = true; btn.textContent = 'Connecting…';
    let issuedOwner = null;
    try {
        const secret = options.secret ?? document.getElementById('unlockPassword').value;
        if (!secret) throw new Error('Enter your sign-in credential.');
        if (selectedSource === 'remote') {
            const serverUrl = normalizeRemoteServerUrl(document.getElementById('remoteServerUrl').value);
            if (isAndroidClient && !serverUrl.startsWith('https://')) throw new Error('Android requires an HTTPS Ogygia server.');
            const kind = selectedCredentialKind();
            const connectionProfile = {server_url:serverUrl,vault_name:document.getElementById('remoteVaultName').value.trim(),dns_server:document.getElementById('remoteDnsServer').value.trim(),credential_kind:kind};
            const rememberChoice = document.getElementById('trustRemotePassword').checked === true;
            const apiBase = await configureRemoteTransport(serverUrl,connectionProfile.dns_server,kind);
            assertClientLifecycle(lifecycleGeneration);
            if (kind === 'owner') {
                await checkRemoteCompatibility(serverUrl,apiBase);
                assertClientLifecycle(lifecycleGeneration);
                useRemoteApi(serverUrl,null,apiBase);
                const result = await unlockRemoteOwner(apiBase,{password:secret,vault_path:connectionProfile.vault_name || undefined,client_name:isAndroidClient ? 'Ogygia Android Client' : 'Ogygia Local Client'},lifecycleGeneration);
                issuedOwner = {url:apiBase+'/lock',token:result.access_token};
                assertClientLifecycle(lifecycleGeneration);
                remoteAccessToken = result.access_token;
            } else {
                useRemoteApi(serverUrl,secret,apiBase,'agent');
                clientCapabilities = await api('/capabilities');
                assertClientLifecycle(lifecycleGeneration);
            }
            const bootstrap = await api('/client/bootstrap');
            assertClientLifecycle(lifecycleGeneration);
            if (kind === 'agent') clientCapabilities = bootstrap.capabilities;
            let profileWarning = '';
            if (!options.automatic) {
                try { await persistRemoteProfile(secret,rememberChoice,connectionProfile); }
                catch (error) { assertClientLifecycle(lifecycleGeneration); profileWarning = 'Connected, but the protected sign-in could not be saved.'; }
            }
            assertClientLifecycle(lifecycleGeneration);
            document.getElementById('unlockPassword').value = '';
            automaticLoginSuppressed = false; automaticLoginOffline = false;
            enterApp(bootstrap);
            if (profileWarning) setStatus(profileWarning);
        } else {
            useLocalApi();
            await api('/unlock',{method:'POST',body:JSON.stringify({password:secret,vault_path:document.getElementById('vaultSelect').value || undefined})});
            assertClientLifecycle(lifecycleGeneration);
            enterApp();
        }
    } catch (error) {
        if (issuedOwner) bestEffortRemoteLock(issuedOwner.url,issuedOwner.token);
        if (lifecycleGeneration !== clientLifecycleGeneration || isAbortError(error)) return;
        useLocalApi();
        if ([400,401,403].includes(error.status)) { automaticLoginSuppressed = true; automaticLoginOffline = false; }
        else if (options.automatic) automaticLoginOffline = true;
        showError('lockError', error.status === 401 ? 'Invalid or revoked sign-in credential. Enter it again.' : error.message);
    } finally {
        if (activeLoginGeneration === lifecycleGeneration) {
            activeLoginGeneration = null;
            loginInProgress = false; btn.disabled = false; btn.innerHTML = '<i class="fas fa-lock-open"></i> Sign in';
            if (automaticLoginRequested && !automaticLoginPending) {
                automaticLoginRequested = false;
                queueMicrotask(attemptAutomaticLogin);
            }
        }
    }
}

async function handleCreate(e) {
    e.preventDefault(); hideError('lockError');
    const pw = document.getElementById('createPassword').value;
    if (pw !== document.getElementById('confirmPassword').value) { showError('lockError', 'Passwords do not match.'); return; }
    if (pw.length < 4) { showError('lockError', 'Password must be at least 4 characters.'); return; }
    const btn = document.getElementById('createBtn');
    btn.disabled = true; btn.innerHTML = '<i class="fas fa-spinner spinner"></i> Creating…';
    try {
        let vaultName = document.getElementById('newVaultPath').value.trim() || 'ogygia';
        // Strip .cbox if user typed it, server always appends it
        vaultName = vaultName.replace(/\.cbox$/i, '') || 'ogygia';
        await api('/create', { method: 'POST', body: JSON.stringify({ password: pw, vault_path: vaultName }) });
        enterApp();
        refreshVaultList();
    } catch (err) { showError('lockError', err.message); }
    finally { btn.disabled = false; btn.innerHTML = '<i class="fas fa-plus-circle"></i> Create Vault'; }
}

async function lockVault() {
    if (typeof closeComposer === 'function' && !(await closeComposer())) return;
    automaticLoginSuppressed = true; automaticLoginOffline = false;
    const mode = clientMode, base = API, token = remoteAccessToken;
    clientLifecycleGeneration++;
    if (mode === 'remote') bestEffortRemoteLock(base+'/lock',token);
    else if (mode === 'local') { try { await api('/lock',{method:'POST'}); } catch (_) {} }
    useLocalApi(); exitApp();
    if (savedRemoteProfile) await restoreRemoteProfile(true);
    else switchSource(isAndroidClient ? 'remote' : 'local',false);
}

function handleNativeBackground() {
    nativeClientBackground = true;
    const mode = clientMode, base = API, token = remoteAccessToken;
    clientLifecycleGeneration++;
    if (mode === 'remote') bestEffortRemoteLock(base+'/lock',token);
    if (mode !== 'local' || isAndroidClient) { useLocalApi(); exitApp(); }
    // Paint the reconnect surface before the WebView becomes visible again.
    if (savedRemoteProfile?.trusted && !automaticLoginSuppressed) showSignInLoading();
}

function handleNativeForeground() {
    nativeClientBackground = false;
    if (loginInProgress || automaticLoginPending) { automaticLoginRequested = true; return; }
    attemptAutomaticLogin();
}
window.ogygiaHandleNativeBackground = handleNativeBackground;
window.ogygiaHandleNativeForeground = handleNativeForeground;
window.addEventListener('online', () => { if (automaticLoginOffline) attemptAutomaticLogin(); });

function showChangePasswordDialog() {
    requireOwner();
    return showSettings('security');
}

async function handleChangePassword(e) {
    e.preventDefault();
    requireOwner();
    const generation = clientLifecycleGeneration;
    const settingsSession = typeof settingsState === 'undefined' ? null : settingsState;
    const current = () => generation === clientLifecycleGeneration && (!settingsSession || settingsSession === settingsState);
    if (typeof settingsState !== 'undefined' && settingsState) settingsState.busy = true;
    hideError('changePasswordError');
    const currentPassword = document.getElementById('currentMasterPassword').value;
    const newPassword = document.getElementById('newMasterPassword').value;
    const confirmPassword = document.getElementById('confirmMasterPassword').value;
    if (!currentPassword) {
        if (typeof settingsState !== 'undefined' && settingsState) settingsState.busy = false;
        showError('changePasswordError', 'Current password is required.');
        return;
    }
    if (newPassword !== confirmPassword) {
        if (typeof settingsState !== 'undefined' && settingsState) settingsState.busy = false;
        showError('changePasswordError', 'Passwords do not match.');
        return;
    }
    if (newPassword.length < 4) {
        if (typeof settingsState !== 'undefined' && settingsState) settingsState.busy = false;
        showError('changePasswordError', 'Password must be at least 4 characters.');
        return;
    }
    const btn = document.getElementById('changePasswordBtn');
    btn.disabled = true;
    btn.innerHTML = '<i class="fas fa-spinner spinner"></i> Changing…';
    try {
        await api('/change-password', { method: 'POST', body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }) });
        if (!current()) return;
        if (typeof settingsSaved === 'function') settingsSaved('security');
        if (typeof settingsState !== 'undefined' && settingsState) settingsState.busy = false;
        if (clientMode === 'remote' && savedRemoteProfile?.trusted) {
            try { await persistRemoteProfile(newPassword, true); }
            catch (profileError) {
                if (!current()) return;
                setStatus(`Password changed, but the trusted copy could not be updated: ${profileError.message || profileError}`);
                closeModal('changePasswordModal');
                return;
            }
        }
        if (!current()) return;
        closeModal('changePasswordModal');
        setStatus('Master password changed.');
    } catch (err) {
        if (current() && !isAbortError(err)) showError('changePasswordError', err.message);
    } finally {
        if (current() && typeof settingsState !== 'undefined' && settingsState) settingsState.busy = false;
        btn.disabled = false;
        btn.textContent = 'Change Password';
    }
}

function enterApp(bootstrap = null) {
    hideSignInLoading();
    if (typeof resetSettings === 'function') resetSettings();
    if (typeof resetOutboundSession === 'function') resetOutboundSession();
    resetWorkspaceUi();
    if (hasPermission('read')) loadSavedViews();
    document.getElementById('lockScreen').classList.add('hidden');
    document.getElementById('mainApp').classList.remove('hidden');
    perfState.unlockStartedAt = perfNow();
    perfState.firstListRendered = false;
    applyClientPermissions();
    if (typeof updateNavigationControls === 'function') updateNavigationControls();
    startCapabilityRefresh();
    setStatus(hasPermission('read') ? 'Loading mailbox...' : 'Connected with delegated permissions.');
    if (bootstrap) {
        emails = bootstrap.messages || [];
        accounts = bootstrap.accounts || [];
        labels = bootstrap.labels || [];
        totalEmails = Number(bootstrap.total || 0);
        currentFolder = bootstrap.folder || 'INBOX';
        renderEmailList();
        renderAccountFilter();
        renderFolders(bootstrap.folders || []);
        renderLabels();
        document.getElementById('emailCount').textContent = `${totalEmails} emails`;
        _renderPagination();
        setVaultFileName(bootstrap.status?.vault_name || 'remote vault');
        setStatus(hasPermission('read') ? `${totalEmails} messages in ${currentFolder}` : 'Connected. Use the permitted administration or sync panels.');
        resumeSyncIfActive(bootstrap.status);
        if (isDelegatedClient() && (hasPermission('read') || hasPermission('sync'))) pollSync();
        // The compatible bootstrap has no workspace cursor. Establish it after
        // the first paint so remote clients can reach the second page.
        if (hasPermission('read') && totalEmails > pageSize) loadEmails();
        if (!hasPermission('read') && (hasPermission('draft') || hasPermission('send'))) showOutboundList(hasPermission('draft') ? 'drafts' : 'outbox').catch(outboundFail);
    } else {
        loadEmails();
        setTimeout(() => {
            refreshVaultStatus().then(resumeSyncIfActive);
            loadAccounts();
            loadFolders();
            loadLabels();
        }, 0);
    }
}

function exitApp() {
    if (desktopClientApi?.cancel_archive_downloads) Promise.resolve(desktopClientApi.cancel_archive_downloads()).catch(() => {});
    hideSignInLoading();
    if (typeof resetSettings === 'function') resetSettings();
    if (typeof resetOutboundSession === 'function') resetOutboundSession();
    for (const id of ['moveToMenu','exportMenu']) {
        const menu = document.getElementById(id);
        menu?.classList.add('hidden');
        if (menu) menu._onSelect = null;
    }
    for (const id of ['accountList','apiKeyList','filterList','threadContent','rawHeadersContent','workspacePanelBody']) document.getElementById(id)?.replaceChildren();
    if (capabilityTimer) clearInterval(capabilityTimer);
    capabilityTimer = null;
    document.querySelectorAll('[id$=Modal]').forEach(node => node.classList.add('hidden'));
    document.getElementById('attachmentPreviewDialog')?.remove();
    document.querySelectorAll('#accountFormWrap input, #apiKeyFormWrap input').forEach(node => {
        if (node.type !== 'checkbox') node.value = '';
    });
    document.getElementById('vaultTransferDialog')?.remove();
    const issuedKey = document.getElementById('apiKeyValue');
    if (issuedKey) issuedKey.textContent = '';
    resetWorkspaceUi();
    resetSyncUi();
    emailLoadSeq++;
    if (emailLoadAbortController) emailLoadAbortController.abort();
    if (emailCountAbortController) emailCountAbortController.abort();
    emailLoadAbortController = null;
    emailCountAbortController = null;
    if (emailCountIdleHandle !== null && 'cancelIdleCallback' in window) {
        window.cancelIdleCallback(emailCountIdleHandle);
    }
    if (emailCountTimerHandle !== null) clearTimeout(emailCountTimerHandle);
    emailCountIdleHandle = null;
    emailCountTimerHandle = null;
    closeMobileSidebar();
    closeReader();
    document.getElementById('mainApp').classList.add('hidden');
    document.getElementById('lockScreen').classList.remove('hidden');
    document.getElementById('unlockPassword').value = '';
    document.getElementById('createPassword').value = '';
    document.getElementById('confirmPassword').value = '';
    currentEmailId = null; currentEmail = null; emails = []; accounts = [];
    filterAccountId = null; currentFolder = 'INBOX'; searchTerm = '';
    document.getElementById('searchInput').value = '';
    currentLabel = null; searchAllFolders = false; labels = [];
    selectedIds = new Set(); selectionActive = false;
    currentPage = 0; totalEmails = 0; parsedSearch = {};
    sortOrder = 'date_desc';
    document.getElementById('emailList').replaceChildren();
    document.getElementById('folderList').replaceChildren();
    document.getElementById('labelsList').replaceChildren();
    const sortSel = document.getElementById('sortSelect');
    if (sortSel) sortSel.value = sortOrder;
    setVaultFileName(null);
    closeModal('changePasswordModal');
}
