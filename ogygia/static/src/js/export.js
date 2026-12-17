// ── Search scope ─────────────────────────────────────────────────────

function toggleSearchScope() {
    requirePermission('read');
    searchAllFolders = !searchAllFolders;
    const btn = document.getElementById('searchScopeBtn');
    if (btn) {
        btn.classList.toggle('text-vault-400', searchAllFolders);
        btn.classList.toggle('text-gray-600', !searchAllFolders);
        btn.title = searchAllFolders ? 'Searching all folders (click to restrict to current)' : 'Search all folders';
    }
    if (searchTerm) { loadEmails(); }
}


// ── Export ───────────────────────────────────────────────────────────

let searchIndexStatusKey = '';
let searchIndexStatusAt = 0;
let searchIndexStatusTimer = null;
async function refreshSearchIndexStatus() {
    if (!hasPermission('read')) return;
    const input = document.getElementById('searchInput');
    if (!input) return;
    const key = `${API}:${filterAccountId || ''}`;
    if (key === searchIndexStatusKey && Date.now() - searchIndexStatusAt < 10000) return;
    searchIndexStatusKey = key; searchIndexStatusAt = Date.now();
    if (searchIndexStatusTimer) clearTimeout(searchIndexStatusTimer);
    let badge = document.getElementById('searchIndexStatus');
    if (!badge) {
        badge = document.createElement('p'); badge.id = 'searchIndexStatus';
        badge.className = 'mt-1 text-xs text-gray-500'; badge.setAttribute('aria-live', 'polite');
        input.parentElement.insertAdjacentElement('afterend', badge);
    }
    try {
        const result = await api('/search/status' + (filterAccountId ? `?account_id=${filterAccountId}` : ''));
        if (searchIndexStatusKey !== key) return;
        const metadataPending = result.metadata_ready === false;
        const messages = [];
        if (metadataPending) messages.push(result.metadata_phase === 'error'
            ? 'Message list preparation interrupted; mail remains available'
            : 'Preparing message lists in the background');
        messages.push(result.ready ? 'Search index ready' : result.phase === 'error'
            ? 'Search index interrupted; literal body search remains available'
            : `Building search index: ${result.indexed.toLocaleString('en')} of ${result.total.toLocaleString('en')} messages`);
        badge.textContent = messages.join(' · ');
        badge.title = 'Body searches preserve literal substring matching. Index data stays encrypted in this vault.';
        if ((metadataPending && result.metadata_phase !== 'error') || (!result.ready && result.phase !== 'error'))
            searchIndexStatusTimer = setTimeout(refreshSearchIndexStatus, 10000);
    } catch (err) { if (!isAbortError(err)) badge.textContent = 'Search status unavailable: ' + err.message; }
}

function showExportMenu(evt) {
    requirePermission('read');
    const menu = document.getElementById('exportMenu');
    const rect = evt.currentTarget.getBoundingClientRect();
    menu.style.top = (rect.bottom + 4) + 'px';
    menu.style.left = rect.left + 'px';
    menu.classList.remove('hidden');
    setTimeout(() => document.addEventListener('click', function closeExport(e) {
        if (!menu.contains(e.target)) { menu.classList.add('hidden'); document.removeEventListener('click', closeExport); }
    }), 10);
}

async function doExport(format) {
    requirePermission('read');
    document.getElementById('exportMenu').classList.add('hidden');
    const filters = { folder: currentFolder };
    if (filterAccountId) filters.account_id = Number(filterAccountId);
    setStatus(`Exporting ${currentFolder} as ${format}…`);
    try {
        const result = await api('/exports', {
            method: 'POST', body: JSON.stringify({ format, filters, max_items: 1000 }),
        });
        await apiDownload(result.download_url, result.filename);
        const reconstructed = result.messages.filter(item => item.provenance === 'reconstructed').length;
        setStatus(`Exported ${result.messages.length} messages${reconstructed ? `; ${reconstructed} reconstructed because original MIME was not retained` : '; original MIME preserved'}.`);
    } catch (err) {
        setStatus('Export failed: ' + err.message);
    }
}

async function downloadRawMessage() {
    requirePermission('read');
    if (!currentEmail) return;
    try {
        await apiDownload(`/messages/${currentEmail.id}/raw/download`, `message-${currentEmail.id}.eml`);
    } catch (err) { setStatus('EML download failed: ' + err.message); }
}

async function previewAttachment(attachmentId) {
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    if (!currentEmail) return;
    const messageId = currentEmail.id;
    const attachment = (currentEmail.attachments || []).find(item => item.id === attachmentId);
    if (!attachment) return;
    const previousFocus = document.activeElement;
    let blobUrl = null;
    try {
        const result = await apiFetch(`/messages/${messageId}/attachments/${attachmentId}/preview`);
        if (!result.ok) {
            const failure = await result.json().catch(() => ({}));
            throw new Error(failure.detail || 'Preview unavailable');
        }
        const blob = await result.blob();
        if (generation !== clientLifecycleGeneration) { const error = new Error('The vault session changed.'); error.name = 'AbortError'; throw error; }
        document.getElementById('attachmentPreviewDialog')?.close();
        blobUrl = URL.createObjectURL(blob);
        const dialog = document.createElement('dialog');
        dialog.id = 'attachmentPreviewDialog';
        dialog.setAttribute('aria-label', `Attachment preview: ${attachment.filename || 'image'}`);
        dialog.className = 'bg-gray-900 text-gray-200 rounded-xl p-4 max-w-[95vw] max-h-[95vh] border border-gray-700';
        const close = document.createElement('button');
        close.type = 'button'; close.textContent = 'Close preview';
        close.className = 'block ml-auto mb-3 px-3 py-1 bg-gray-800 rounded';
        const image = document.createElement('img');
        image.alt = attachment.filename || 'Attachment image'; image.src = blobUrl;
        image.style.cssText = 'display:block;max-width:90vw;max-height:80vh;object-fit:contain';
        close.addEventListener('click', () => dialog.close());
        dialog.addEventListener('close', () => {
            URL.revokeObjectURL(blobUrl); dialog.remove(); previousFocus?.focus();
        }, { once: true });
        dialog.append(close, image); document.body.appendChild(dialog);
        dialog.showModal(); close.focus();
    } catch (err) {
        if (blobUrl) URL.revokeObjectURL(blobUrl);
        if (generation === clientLifecycleGeneration && !isAbortError(err)) setStatus('Preview failed: ' + err.message);
    }
}
