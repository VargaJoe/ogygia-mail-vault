// Local UI remains local for both owner and delegated API access.
const startupLoadingOwner = signInLoadingOwner;
(async function init() {
    const startupGeneration = clientLifecycleGeneration;
    let nativeInitialization = null;
    function initializeClientProfileApi(profileApi) {
        if (!profileApi) return;
        if (nativeInitialization) return nativeInitialization;
        desktopClientApi = profileApi;
        nativeInitialization = (async () => {
        // A late bridge may serve the current manual sign-in, but its old
        // saved profile must not replace fields or opt-in from that sign-in.
        if (startupGeneration !== clientLifecycleGeneration || loginInProgress) {
            updateRemoteProfileControls();
            return;
        }
        try {
            await restoreRemoteProfile(true);
            await attemptAutomaticLogin();
        } catch (error) {
            if (!isAbortError(error)) showError('lockError', 'Could not restore the saved sign-in. Enter your credentials manually.');
        }
        })();
        return nativeInitialization;
    }
    if (isAndroidClient) {
        configureAndroidClientUi();
        switchSource('remote',false);
        await initializeClientProfileApi(window.ogygiaNative);
        return;
    }
    window.addEventListener('pywebviewready', () => initializeClientProfileApi(window.pywebview?.api));
    // The desktop entry point marks its local URL so first paint can wait for
    // the native bridge without flashing the form. This grants no authority.
    if (new URLSearchParams(window.location?.search || '').get('client') === 'desktop' && !window.pywebview?.api?.load_remote_profile) {
        await new Promise(resolve => {
            const timer = setTimeout(resolve, 10000);
            window.addEventListener('pywebviewready', () => { clearTimeout(timer); resolve(); }, {once:true});
        });
        if (startupGeneration !== clientLifecycleGeneration) return;
        if (!window.pywebview?.api?.load_remote_profile) {
            invalidateLoginInput();
            showError('lockError', 'Could not load the protected sign-in. Enter your credentials manually.');
            return;
        }
    }
    if (window.pywebview?.api?.load_remote_profile) {
        await initializeClientProfileApi(window.pywebview.api);
        if (startupGeneration !== clientLifecycleGeneration) return;
        if (savedRemoteProfile) return;
    }
    try {
        const status = await api('/status?include_sync=false');
        setVaultFileName(status.vault_path || null);
        if (!status.locked) enterApp();
    } catch (_) {}
    if (startupGeneration !== clientLifecycleGeneration) return;
    await restoreRemoteProfile();
    if (startupGeneration !== clientLifecycleGeneration) return;
    refreshVaultList();
})().catch(error => {
    if (!isAbortError(error)) showError('lockError', 'Could not initialize sign-in. Enter your credentials manually.');
}).finally(() => hideSignInLoading(startupLoadingOwner));
