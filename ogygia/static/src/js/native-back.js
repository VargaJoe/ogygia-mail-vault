// Android Back dismisses the current UI layer before backgrounding the task.
// The native bridge needs an immediate boolean, even when saving a draft is async.
let nativeBackClosePending = false;
window.ogygiaHandleNativeBack = function () {
    if (nativeBackClosePending || outboundHistoryCleanup || (typeof settingsHistoryCleanup !== 'undefined' && settingsHistoryCleanup)) return true;
    const layers = [...document.querySelectorAll('[id$="Modal"], [id$="Dialog"], [id$="Menu"]')].filter(node => !node.closest('.hidden'));
    const layer = layers.at(-1);
    if (layer) {
        if (typeof layer._close === 'function') {
            nativeBackClosePending = true;
            Promise.resolve().then(() => layer._close()).catch(outboundFail).finally(() => { nativeBackClosePending = false; });
        } else if (layer.tagName === 'DIALOG') layer.close();
        else if (layer.id === 'accountsModal') closeAccountsModal();
        else closeModal(layer.id);
        return true;
    }
    if (document.getElementById('folderSidebar')?.classList.contains('mobile-open')) {
        closeMobileSidebar(); return true;
    }
    if (currentEmailId != null) { closeReader(); return true; }
    return false;
};
