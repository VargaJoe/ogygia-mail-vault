// ── Phantom Emails ─────────────────────────────────────────────────

async function showPhantomEmails() {
    requireOwner();
    const listEl = document.getElementById('phantomList');
    listEl.innerHTML = '<p class="text-gray-500 text-sm">Loading…</p>';
    document.getElementById('phantomModal').classList.remove('hidden');
    try {
        const params = filterAccountId ? `?account_id=${filterAccountId}` : '';
        const data = await api('/phantom-emails' + params);
        const items = data.emails || [];
        if (!items.length) {
            listEl.innerHTML = '<p class="text-gray-500 text-sm py-4 text-center">No hidden items.</p>';
            return;
        }
        listEl.innerHTML = items.map(e => `
            <div class="flex items-center justify-between bg-gray-800 rounded-lg px-3 py-2">
                <div class="min-w-0 flex-1 mr-3">
                    <div class="text-sm text-gray-300 truncate">${escapeHtml(e.subject || '(no subject)')}</div>
                    <div class="text-xs text-gray-500 truncate">${escapeHtml(e.sender || '')} &middot; ${escapeHtml(e.folder || '')} &middot; UID ${escapeHtml(e.uid || '?')}</div>
                </div>
                <button onclick="hardDeletePhantom(${e.id})" title="Permanently remove with source identity retained"
                    class="text-red-500 hover:text-red-400 text-xs px-2 py-1 shrink-0">
                    <i class="fas fa-trash-can mr-1"></i>Delete
                </button>
            </div>
        `).join('');
    } catch (err) {
        listEl.innerHTML = `<p class="text-red-400 text-sm">Error: ${escapeHtml(err.message)}</p>`;
    }
}

async function hardDeletePhantom(emailId) {
    requireOwner();
    requirePermission('purge');
    try {
        if (!await previewAndApplyPurge({ message_ids: [emailId] })) return;
        showPhantomEmails(); // refresh list
    } catch (err) { setStatus('Error: ' + err.message); }
}
