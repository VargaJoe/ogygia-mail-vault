// ── Raw headers modal ─────────────────────────────────────────────────

async function showRawHeaders() {
    requirePermission('read');
    if (!currentEmail) return;
    try {
        const data = await api(`/messages/${currentEmail.id}/raw`);
        const el = document.getElementById('rawHeadersContent');
        const fields = [
            ['Message-ID', data.message_id], ['UID', data.uid], ['Folder', data.folder],
            ['Date', data.date], ['From', data.sender], ['To', data.recipients],
            ['Cc', data.cc], ['Labels', data.labels], ['Size', data.size ? formatSize(data.size) : null],
            ['In-Reply-To', data.in_reply_to], ['References', data.references_],
        ];
        let html = fields.filter(([,v]) => v).map(([k,v]) =>
            `<div class="flex gap-2"><span class="text-gray-500 shrink-0 w-24">${escapeHtml(k)}:</span><span class="text-gray-200 break-all">${escapeHtml(String(v))}</span></div>`
        ).join('');
        html += `<div class="mt-3 border-t border-gray-700 pt-3 text-xs">
            <p class="text-gray-400 mb-2">${data.provenance === 'reconstructed' ? (typeof data.raw_mime === 'string' ? 'Retained reconstructed MIME. EML download keeps the reconstructed provenance marker; original bytes were not retained.' : 'Original MIME was not retained. EML download reconstructs MIME from the stored text, HTML and attachments.') : 'Original MIME retained; EML download preserves the imported bytes.'}</p>
            <button type="button" onclick="downloadRawMessage()" class="px-3 py-1 bg-gray-800 hover:bg-gray-700 rounded">Download ${data.provenance === 'reconstructed' ? 'reconstructed' : 'original'} EML</button>
        </div>`;
        if (data.raw_headers && data.raw_headers !== '(no raw headers stored)') {
            html += `<div class="mt-3 border-t border-gray-700 pt-3">
                <button onclick="this.nextElementSibling.classList.toggle('hidden'); this.textContent = this.nextElementSibling.classList.contains('hidden') ? '\u25b6 Show full raw headers' : '\u25bc Hide raw headers'"
                    class="text-xs text-gray-500 hover:text-gray-300 mb-1 transition-colors">\u25b6 Show full raw headers</button>
                <pre class="hidden text-gray-400 text-xs whitespace-pre-wrap break-all bg-gray-800/50 rounded p-2 overflow-y-auto max-h-[60vh]">${escapeHtml(data.raw_headers)}</pre>
            </div>`;
        }
        if (data.raw_mime) {
            html += `<details class="mt-3 border-t border-gray-700 pt-3 text-xs">
                <summary class="cursor-pointer text-gray-400">${data.provenance === 'reconstructed' ? 'Retained reconstructed MIME' : 'Original MIME'}${data.raw_mime_truncated ? ' (first 256 KiB; download for full bytes)' : ''}</summary>
                <pre class="mt-2 whitespace-pre-wrap break-all bg-gray-800/50 rounded p-2 overflow-y-auto max-h-[60vh]">${escapeHtml(data.raw_mime)}</pre>
            </details>`;
        }
        el.innerHTML = html;
        document.getElementById('rawHeadersModal').classList.remove('hidden');
    } catch (err) { setStatus('Error: ' + err.message); }
}


// ── Thread view modal ─────────────────────────────────────────────────

async function showEmailThread() {
    requirePermission('read');
    if (!currentEmail) return;
    try {
        const data = await api(`/messages/${currentEmail.id}/thread`);
        const el = document.getElementById('threadContent');
        el.innerHTML = data.thread.map(em => {
            const isActive = em.id === currentEmail.id;
            return `<div class="border ${isActive ? 'border-vault-600' : 'border-gray-700'} rounded-lg p-3 cursor-pointer hover:bg-gray-800/50 transition-colors"
                onclick="closeModal('threadModal'); openEmail(${em.id})">
                <div class="flex items-center justify-between mb-1">
                    <span class="text-sm font-medium text-gray-200">${escapeHtml(senderName(em.sender))}</span>
                    <span class="text-xs text-gray-500">${formatDate(em.date || em.received_date)}</span>
                </div>
                <div class="text-xs text-gray-400 truncate">${escapeHtml(em.subject || '(no subject)')}</div>
                <div class="text-xs text-gray-600 mt-0.5">${escapeHtml(em.folder || '')}</div>
            </div>`;
        }).join('');
        document.getElementById('threadModal').classList.remove('hidden');
    } catch (err) { setStatus('Error: ' + err.message); }
}


// ── Folder creation ───────────────────────────────────────────────────

function showCreateFolderDialog() {
    requirePermission('write');
    document.getElementById('newFolderName').value = '';
    document.getElementById('newFolderModal').classList.remove('hidden');
    setTimeout(() => document.getElementById('newFolderName').focus(), 100);
}

async function createFolder() {
    requirePermission('write');
    const name = document.getElementById('newFolderName').value.trim();
    if (!name) return;
    try {
        const account_id = localOrganizationAccount();
        await api('/local-folders', { method: 'POST', body: JSON.stringify({ name, account_id }) });
        closeModal('newFolderModal');
        loadFolders();
        setStatus(`Folder "${name}" created.`);
    } catch (err) { setStatus('Error: ' + err.message); }
}

// Allow enter key in new folder input
document.addEventListener('keydown', (e) => {
    if (!hasPermission('write')) return;
    if (e.key === 'Enter' && document.activeElement?.id === 'newFolderName') createFolder();
    if (e.key === 'Enter' && document.activeElement?.id === 'addLabelInput') applyLabelToEmail();
});


// ── Filters & Rules ───────────────────────────────────────────────────

function showFiltersPanel() { requirePermission('read'); return showSettings('rules'); }

async function renderFilterList() {
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    const settings = typeof settingsState === 'undefined' ? null : settingsState;
    const data = await api('/filters' + (filterAccountId ? `?account_id=${filterAccountId}` : ''));
    if (generation !== clientLifecycleGeneration || (settings && settings !== settingsState)) return;
    const el = document.getElementById('filterList');
    if (!data.filters.length) {
        el.innerHTML = '<p class="text-sm text-gray-500 text-center py-4">No rules yet.</p>';
        return;
    }
    const actionLabels = { move:'Move to', label:'Apply label', mark_read:'Mark as read', mark_flagged:'Star' };
    el.innerHTML = data.filters.map(f => `
        <div class="bg-gray-800 rounded-lg p-3 border ${f.enabled ? 'border-gray-700' : 'border-gray-800 opacity-50'} flex items-start justify-between">
            <div class="min-w-0">
                <div class="text-sm font-medium text-white">${escapeHtml(f.name)}</div>
                <div class="text-xs text-gray-400 mt-0.5">
                    <span class="text-gray-500">if</span> ${escapeHtml(f.criteria)}
                    <span class="text-gray-500 mx-1">→</span>
                    ${escapeHtml(actionLabels[f.action] || f.action)}${f.action_value ? ' <span class="text-vault-400">'+escapeHtml(f.action_value)+'</span>' : ''}
                </div>
            </div>
            <div class="flex items-center gap-1 ml-3 shrink-0">
                <button data-permission="write" onclick="toggleFilter(${f.id}, ${f.enabled})" class="${hasPermission('write') ? '' : 'hidden'} p-1.5 text-gray-400 hover:text-${f.enabled ? 'yellow':'green'}-400 transition-colors" title="${f.enabled ? 'Disable':'Enable'}">
                    <i class="fas fa-${f.enabled ? 'pause':'play'} text-xs"></i>
                </button>
                <button data-permission="write" onclick="confirmDeleteFilter(${f.id})" class="${hasPermission('write') ? '' : 'hidden'} p-1.5 text-gray-400 hover:text-red-400 transition-colors" title="Delete">
                    <i class="fas fa-trash text-xs"></i>
                </button>
            </div>
        </div>
    `).join('');
}

let filterEditorToken = 0;
let filterFrozenControls = null;
function releaseFilterControls() { filterFrozenControls?.forEach(([node,disabled]) => { node.disabled = disabled; }); filterFrozenControls = null; }
function filterUiSnapshot() { return {generation:clientLifecycleGeneration,settings:typeof settingsState === 'undefined' ? null : settingsState}; }
function filterUiCurrent(snapshot) { return snapshot.generation === clientLifecycleGeneration && (!snapshot.settings || snapshot.settings === settingsState); }
function showFilterForm() {
    requirePermission('write');
    filterEditorToken++;
    releaseFilterControls();
    document.getElementById('filterFormWrap').classList.remove('hidden');
    document.getElementById('addFilterBtn').classList.add('hidden');
    document.getElementById('filterEditId').value = '';
    document.getElementById('filterFormTitle').textContent = 'New Rule';
    document.getElementById('filterName').value = '';
    document.getElementById('filterField').value = 'sender';
    document.getElementById('filterOp').value = 'contains';
    document.getElementById('filterValue').value = '';
    document.getElementById('filterAction').value = 'move';
    document.getElementById('filterActionValue').value = '';
    updateFilterActionValue();
}

function hideFilterForm() {
    filterEditorToken++;
    releaseFilterControls();
    document.getElementById('filterFormWrap').classList.add('hidden');
    document.getElementById('addFilterBtn').classList.toggle('hidden', !hasPermission('write'));
}

function updateFilterActionValue() {
    const action = document.getElementById('filterAction').value;
    const wrap = document.getElementById('filterActionValueWrap');
    wrap.classList.toggle('hidden', action === 'mark_read' || action === 'mark_flagged');
}

async function saveFilter(e) {
    e.preventDefault();
    requirePermission('write');
    const snapshot = filterUiSnapshot(), editorToken = filterEditorToken;
    if (snapshot.settings?.busy) return;
    const current = () => filterUiCurrent(snapshot) && editorToken === filterEditorToken;
    const field = document.getElementById('filterField').value;
    const op = document.getElementById('filterOp').value;
    const value = document.getElementById('filterValue').value.trim();
    if (!value && document.getElementById('filterAction').value !== 'mark_read' && document.getElementById('filterAction').value !== 'mark_flagged') {
        alert('Please enter a value to match.');
        return;
    }
    const criteria = JSON.stringify({ field, op, value });
    const data = {
        name: document.getElementById('filterName').value || `${field} ${op} ${value}`,
        criteria,
        action: document.getElementById('filterAction').value,
        action_value: document.getElementById('filterActionValue').value.trim() || null,
        account_id: isDelegatedClient() ? localOrganizationAccount() : (filterAccountId || 0),
    };
    const controls = [...document.getElementById('filterFormWrap').querySelectorAll('input,select,button')].map(node => [node,node.disabled]);
    filterFrozenControls = controls;
    controls.forEach(([node]) => { node.disabled = true; });
    if (snapshot.settings) snapshot.settings.busy = true;
    try {
        const editId = document.getElementById('filterEditId').value;
        if (editId) {
            await api(`/filters/${editId}`, { method: 'PUT', body: JSON.stringify(data) });
        } else {
            await api('/filters', { method: 'POST', body: JSON.stringify(data) });
        }
        if (!current()) return;
        controls.forEach(([node,disabled]) => { node.disabled = disabled; });
        if (typeof settingsSaved === 'function') settingsSaved('rules');
        hideFilterForm();
        renderFilterList();
    } catch (err) { if (current() && !isAbortError(err)) alert('Failed to save rule: ' + err.message); }
    finally {
        if (snapshot.settings) snapshot.settings.busy = false;
        if (current()) controls.forEach(([node,disabled]) => { node.disabled = disabled; });
    }
}

async function toggleFilter(id, currentEnabled) {
    requirePermission('write');
    const snapshot = filterUiSnapshot();
    await api(`/filters/${id}`, { method: 'PUT', body: JSON.stringify({ enabled: !currentEnabled }) });
    if (filterUiCurrent(snapshot)) renderFilterList();
}

async function confirmDeleteFilter(id) {
    requirePermission('write');
    const snapshot = filterUiSnapshot();
    if (!confirm('Delete this rule?')) return;
    await api(`/filters/${id}`, { method: 'DELETE' });
    if (filterUiCurrent(snapshot)) renderFilterList();
}

// ── Utility ──────────────────────────────────────────────────────────

function closeModal(id) {
    if (['accountsModal','filtersModal','changePasswordModal'].includes(id) && typeof settingsState !== 'undefined' && settingsState) return closeSettings();
    const el = document.getElementById(id);
    if (el) el.classList.add('hidden');
}


// ── Vault file browser ─────────────────────────────────────────────

async function refreshVaultList() {
    requireOwner();
    try {
        const data = await api('/vaults');
        const sel = document.getElementById('vaultSelect');
        const vaults = data.vaults || [];
        if (vaults.length === 0) {
            sel.innerHTML = '<option value="">— no vaults found —</option>';
        } else {
            sel.innerHTML = vaults.map(v =>
                `<option value="${escapeHtml(v.name)}">${escapeHtml(v.name)} (${formatSize(v.size)})</option>`
            ).join('');
            if (data.initial_vault && vaults.some(v => v.name === data.initial_vault)) {
                sel.value = data.initial_vault;
                setTimeout(() => document.getElementById('unlockPassword')?.focus(), 0);
            }
        }
        // Show vault directory path as hint
        const hint = document.getElementById('vaultDirHint');
        if (hint && data.vault_dir) hint.textContent = 'Vault directory: ' + data.vault_dir;
    } catch (_) {}
}
