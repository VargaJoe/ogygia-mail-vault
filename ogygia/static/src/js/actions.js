// ── Archive / Move / Spam ────────────────────────────────────────────

async function archiveCurrentEmail() {
    requirePermission('write');
    if (!currentEmail) return;
    try {
        await mutateLocalMessage(currentEmail, '/move', { method: 'PATCH', body: JSON.stringify({ folder: 'Archive' }) });
        setStatus('Email archived.');
        closeReader(); loadEmails(); loadFolders();
    } catch (err) { setStatus('Error: ' + err.message); }
}

// Move-to menu helper shared by single + bulk actions
const MOVE_EXCLUDED = new Set(['Trash', 'Spam', 'Drafts', 'Sent']);

async function _openMoveMenu(evt, onSelect) {
    requirePermission('write');
    requirePermission('read');
    const menu = document.getElementById('moveToMenu');
    const btn = evt.currentTarget;
    const rect = btn.getBoundingClientRect();
    menu.style.top = (rect.bottom + 4) + 'px';
    menu.style.right = (window.innerWidth - rect.right) + 'px';
    menu.classList.remove('hidden');

    const listEl = document.getElementById('moveToList');
    // Fetch all folders from the API to include custom-created ones
    let allFolderNames = [...SYSTEM_FOLDERS.filter(f => !MOVE_EXCLUDED.has(f))];
    try {
        const params = filterAccountId ? `?account_id=${filterAccountId}` : '';
        const data = await api('/folders' + params);
        const apiFolders = (data.folders || []).map(f => f.name).filter(f => !MOVE_EXCLUDED.has(f));
        allFolderNames = [...new Set([...allFolderNames, ...apiFolders])];
    } catch (err) { menu.classList.add('hidden'); setStatus('Folders unavailable: ' + err.message); return; }
    const available = allFolderNames.sort();
    listEl.innerHTML = available.map(f =>
        `<button data-folder-name="${escapeHtml(f)}" onclick="_selectMoveTarget(this.dataset.folderName)"
            class="w-full text-left px-4 py-1.5 text-sm text-gray-300 hover:bg-gray-700 flex items-center gap-2">
            <i class="fas fa-folder text-[10px] text-gray-500"></i> ${escapeHtml(f)}
         </button>`
    ).join('');
    menu._onSelect = onSelect;
    setTimeout(() => document.addEventListener('click', closeMoveToOnOutside, { once: true }), 10);
}

function _selectMoveTarget(folder) {
    requirePermission('write');
    const menu = document.getElementById('moveToMenu');
    menu.classList.add('hidden');
    if (menu._onSelect) menu._onSelect(folder);
}

function closeMoveToOnOutside(e) {
    const menu = document.getElementById('moveToMenu');
    if (menu && !menu.contains(e.target)) menu.classList.add('hidden');
}

function showMoveToMenu(evt) {
    requirePermission('write');
    if (!currentEmail) return;
    _openMoveMenu(evt, async (folder) => {
        try {
            await mutateLocalMessage(currentEmail, '/move', { method: 'PATCH', body: JSON.stringify({ folder }) });
            setStatus(`Moved to ${folder}.`);
            closeReader(); loadEmails(); loadFolders();
        } catch (err) { setStatus('Error: ' + err.message); }
    });
}
