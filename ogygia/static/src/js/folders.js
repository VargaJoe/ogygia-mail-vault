// ── Account drag-drop reordering ─────────────────────────────────────

let _dragAcctId = null;

function acctDragStart(e) {
    requireOwner();
    _dragAcctId = e.currentTarget.dataset.acctId;
    e.dataTransfer.effectAllowed = 'move';
}

function acctDragOver(e) {
    requireOwner();
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
}

async function acctDrop(e) {
    requireOwner();
    e.preventDefault();
    e.currentTarget.classList.remove('border-vault-500');
    const targetId = e.currentTarget.dataset.acctId;
    if (!_dragAcctId || _dragAcctId === targetId) return;
    // Build new order
    const ids = accounts.map(a => String(a.id));
    const fromIdx = ids.indexOf(_dragAcctId);
    const toIdx = ids.indexOf(targetId);
    if (fromIdx < 0 || toIdx < 0) return;
    ids.splice(fromIdx, 1);
    ids.splice(toIdx, 0, _dragAcctId);
    try {
        await api('/accounts/reorder', { method: 'POST', body: JSON.stringify({ account_ids: ids.map(Number) }) });
        await renderAccountList();
    } catch (err) { alert('Failed to reorder: ' + err.message); }
    _dragAcctId = null;
}


// ── Folders ──────────────────────────────────────────────────────────

async function loadFolders() {
    requirePermission('read');
    const generation = clientLifecycleGeneration, accountId = filterAccountId, requestSeq = ++folderLoadSeq;
    try {
        const params = filterAccountId ? `?account_id=${filterAccountId}` : '';
        const data = await api('/folders' + params);
        if (generation !== clientLifecycleGeneration || accountId !== filterAccountId || requestSeq !== folderLoadSeq) return;
        renderFolders(data.folders || []);
    } catch (err) { console.error('Failed to load folders:', err); }
}

const SYSTEM_FOLDERS = ['INBOX', 'Sent', 'Drafts', 'Trash', 'Spam', 'Archive'];

function renderFolders(folders) {
    navigationFolders = folders;
    const icons = {
        'INBOX':'fa-inbox','Sent':'fa-paper-plane','Drafts':'fa-file-pen',
        'Trash':'fa-trash-can','Spam':'fa-triangle-exclamation','Archive':'fa-box-archive'
    };
    const visibleFolders = hasPermission('read') ? folders : [];
    const sysFolders = visibleFolders.filter(f => SYSTEM_FOLDERS.includes(f.name));
    const customFolders = visibleFolders.filter(f => !SYSTEM_FOLDERS.includes(f.name));

    const renderFolderBtn = (f) => {
        const icon = icons[f.name] || 'fa-folder';
        const active = !currentOutboundView && f.name === currentFolder && !currentLabel;
        const displayName = f.name === 'Drafts' && hasPermission('draft') ? 'Imported Drafts' : f.name;
        const showTotal = (f.name === 'Trash' || f.name === 'Spam');
        const badgeCount = showTotal ? f.message_count : f.unread_count;
        return `<div class="flex items-center"><button data-folder-name="${escapeHtml(f.name)}" aria-label="${escapeHtml(displayName)}" onclick="selectFolder(this.dataset.folderName)"
            class="w-full text-left px-3 py-1.5 rounded-md text-sm flex items-center gap-2 transition-colors
                ${active ? 'bg-vault-700/30 text-vault-300' : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800'}">
            <i aria-hidden="true" class="fas ${icon} w-4 text-center text-xs"></i>
            <span class="flex-1">${escapeHtml(displayName)}</span>
            ${badgeCount ? `<span class="text-xs ${showTotal ? 'text-gray-500' : 'text-vault-400 font-semibold'}">${badgeCount}</span>` : ''}
        </button>${!SYSTEM_FOLDERS.includes(f.name) && hasPermission('write') ? `<button data-permission="write" data-folder-name="${escapeHtml(f.name)}" onclick="renameLocalFolder(this.dataset.folderName)" title="Rename local folder" aria-label="Rename local folder" class="px-2 text-gray-500 hover:text-gray-200"><i class="fas fa-pen text-xs"></i></button>` : ''}${f.name === 'Trash' && hasPermission('purge') ? '<button data-permission="purge" onclick="purgeOldTrash()" title="Purge old Trash messages" aria-label="Purge old Trash messages" class="px-2 text-gray-500 hover:text-gray-200"><i class="fas fa-calendar-minus text-xs"></i></button>' : ''}</div>`;
    };

    const list = document.getElementById('folderList');
    if (!list) return;
    const outboundButton = (kind, name, icon) => `<div class="flex items-center"><button data-outbound-view="${kind}" aria-label="${name}" onclick="showOutboundList(this.dataset.outboundView).catch(outboundFail)" aria-current="${currentOutboundView === kind ? 'page' : 'false'}" class="w-full text-left px-3 py-1.5 rounded-md text-sm flex items-center gap-2 transition-colors ${currentOutboundView === kind ? 'bg-vault-700/30 text-vault-300' : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800'}"><i aria-hidden="true" class="fas ${icon} w-4 text-center text-xs"></i><span class="flex-1">${name}</span></button></div>`;
    const main = [];
    for (const name of SYSTEM_FOLDERS) {
        if (name === 'Drafts') {
            if (hasPermission('draft')) main.push(outboundButton('drafts', 'Drafts', 'fa-file-pen'));
            if (hasPermission('send')) main.push(outboundButton('outbox', 'Outbox', 'fa-paper-plane'));
        }
        const folder = sysFolders.find(value => value.name === name);
        if (folder && !(name === 'Drafts' && hasPermission('draft') && !folder.message_count)) main.push(renderFolderBtn(folder));
    }
    list.innerHTML = main.join('')
        + (customFolders.length ? '<div class="border-t border-gray-800/60 my-1"></div>' + customFolders.map(renderFolderBtn).join('') : '');

    // Show "Empty Trash" button when Trash is selected and has items
    const trashFolder = sysFolders.find(f => f.name === 'Trash');
    const emptyTrashEl = document.getElementById('emptyTrashBtn');
    if (emptyTrashEl) {
        emptyTrashEl.classList.toggle('hidden', Boolean(currentOutboundView) || !hasPermission('purge') || !(currentFolder === 'Trash' && trashFolder && trashFolder.message_count > 0));
    }
}

async function selectFolder(folder) {
    requirePermission('read');
    const generation = clientLifecycleGeneration, request = ++outboundNavigationSeq;
    if (typeof outboundComposer !== 'undefined' && outboundComposer && !await closeComposer()) return;
    if (generation !== clientLifecycleGeneration || request !== outboundNavigationSeq) return;
    requirePermission('read');
    if (typeof leaveOutboundNavigation === 'function') leaveOutboundNavigation();
    resetWorkspaceQuery();
    currentFolder = folder; currentLabel = null; selectedIds.clear(); selectionActive = false;
    renderFolders(navigationFolders);
    if (typeof renderLabels === 'function') renderLabels();
    document.getElementById('currentFolderMobile').textContent = folder;
    closeMobileSidebar();
    loadEmails();
    setTimeout(() => { if (generation === clientLifecycleGeneration) loadFolders(); }, 0);
    closeReader();
}

async function emptyTrash() {
    requirePermission('purge');
    try {
        const body = { mode: 'trash' };
        if (filterAccountId) body.account_id = filterAccountId;
        if (!await previewAndApplyPurge(body)) return;
        if (hasPermission('read')) { loadEmails(); setTimeout(() => loadFolders(), 0); }
    } catch (err) { setStatus('Error: ' + err.message); }
}

async function purgeOldTrash() {
    requirePermission('purge');
    const date = prompt('Permanently purge Trash messages received before this date (YYYY-MM-DD):')?.trim();
    if (!date) return;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) { setStatus('Enter a date as YYYY-MM-DD.'); return; }
    try {
        const selection = { mode: 'retention', older_than: `${date}T00:00:00Z` };
        if (filterAccountId) selection.account_id = Number(filterAccountId);
        if (!await previewAndApplyPurge(selection)) return;
        if (hasPermission('read')) await Promise.all([loadEmails(), loadFolders(), loadLabels()]);
    } catch (err) { setStatus('Retention purge failed: ' + err.message); }
}

function localOrganizationAccount() {
    if (filterAccountId) return Number(filterAccountId);
    if (accounts.length === 1) return Number(accounts[0].id);
    const choices = accounts.map(a => `${a.id}: ${a.name}`).join('\n');
    const answer = prompt('Choose the account for this local change:\n' + choices);
    const accountId = Number(answer);
    if (answer === null || !accounts.some(a => Number(a.id) === accountId)) {
        throw new Error('Choose an existing account.');
    }
    return accountId;
}

function localReferencePolicy() {
    const answer = prompt('Saved views and rules:\n1 = Keep their existing names\n2 = Update references in this account (shared views must first be narrowed)\nChoose 1 or 2:', '1');
    if (answer === null) return null;
    if (!['1', '2'].includes(answer)) throw new Error('Choose reference policy 1 or 2.');
    return answer === '2' ? 'update' : 'preserve';
}

async function renameLocalFolder(old_name) {
    requirePermission('write');
    const new_name = prompt('New local folder name:', old_name)?.trim();
    if (!new_name || new_name === old_name) return;
    try {
        const account_id = localOrganizationAccount();
        const reference_policy = localReferencePolicy();
        if (!reference_policy) return;
        await api('/local-folders/rename', { method: 'POST', body: JSON.stringify({ account_id, old_name, new_name, reference_policy }) });
        if (currentFolder === old_name) currentFolder = new_name;
        await Promise.all([loadEmails(), loadFolders()]);
        setStatus(`Local folder renamed to ${new_name}.`);
    } catch (err) { setStatus('Rename failed: ' + err.message); }
}

async function previewAndApplyPurge(selection) {
    requirePermission('purge');
    const generation = clientLifecycleGeneration;
    const preview = await api('/purge/preview', { method: 'POST', body: JSON.stringify({ ...selection, max_items: 1000 }) });
    if (generation !== clientLifecycleGeneration) return false;
    if (!preview.count) {
        setStatus('No messages matched the purge selection.'); return false;
    }
    const size = (preview.total_bytes / (1024 * 1024)).toFixed(2);
    if (!confirm(`Permanently delete exactly ${preview.count} message(s), ${size} MiB of stored content?\n\nBodies, original MIME and attachments cannot be restored. Source identities are retained, so sync will not re-download these messages. This does not delete provider mail.`)) return false;
    const result = await api('/purge/apply', { method: 'POST', body: JSON.stringify({ preview_id: preview.preview_id }) });
    if (generation !== clientLifecycleGeneration) return false;
    setStatus(`Permanently deleted ${result.count} message(s).`);
    return true;
}

function toggleSidebar() {
    const sb = document.getElementById('folderSidebar');
    const ov = document.getElementById('sidebarOverlay');
    if (usesCompactLayout()) {
        sb.classList.toggle('mobile-open');
        ov.classList.toggle('active', sb.classList.contains('mobile-open'));
    } else {
        sb.classList.toggle('hidden');
    }
}
function closeMobileSidebar() {
    document.getElementById('folderSidebar').classList.remove('mobile-open');
    document.getElementById('sidebarOverlay').classList.remove('active');
}
