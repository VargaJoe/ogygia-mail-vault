// ── Labels ───────────────────────────────────────────────────────────

async function loadLabels() {
    requirePermission('read');
    const generation = clientLifecycleGeneration, accountId = filterAccountId, requestSeq = ++labelLoadSeq;
    try {
        const params = filterAccountId ? `?account_id=${filterAccountId}` : '';
        const data = await api('/labels' + params);
        if (generation !== clientLifecycleGeneration || accountId !== filterAccountId || requestSeq !== labelLoadSeq) return;
        labels = data.labels || [];
        renderLabels();
    } catch (err) { console.error('Failed to load labels:', err); }
}

function renderLabels() {
    const list = document.getElementById('labelsList');
    if (!list) return;
    // Filter out system labels (backslash-prefixed)
    const visibleLabels = labels.filter(l => l && !l.startsWith('\\'));
    if (visibleLabels.length === 0) {
        list.innerHTML = labelsOpen
            ? '<p class="text-xs text-gray-600 px-2 py-1">No labels yet</p>' : '';
        return;
    }
    if (!labelsOpen) { list.innerHTML = ''; return; }

    // Build hierarchical display: Work/ProjectA → indent under Work
    const items = [];
    const parents = new Set();
    visibleLabels.forEach(lbl => {
        const idx = lbl.indexOf('/');
        if (idx > 0) parents.add(lbl.substring(0, idx));
    });
    visibleLabels.forEach(lbl => {
        const slashIdx = lbl.indexOf('/');
        const isChild = slashIdx > 0;
        const displayName = isChild ? lbl.substring(slashIdx + 1) : lbl;
        const indent = isChild ? 'pl-6' : 'pl-0';
        const active = !currentOutboundView && currentLabel === lbl;
        // Add parent header if first child
        if (isChild) {
            const parent = lbl.substring(0, slashIdx);
            if (!items.find(i => i._parentLabel === parent)) {
                items.push({
                    _parentLabel: parent,
                    html: `<div class="px-3 py-1 text-xs text-gray-500 font-semibold flex items-center gap-1.5 mt-1">
                        <i class="fas fa-folder-open text-[9px]"></i>${escapeHtml(parent)}
                    </div>`
                });
            }
        }
        items.push({ html: `<div class="flex items-center"><button data-label-name="${escapeHtml(lbl)}" onclick="selectLabel(this.dataset.labelName)"
            class="w-full text-left px-3 py-1.5 rounded-md text-sm flex items-center gap-2 transition-colors ${indent}
                ${active ? 'bg-vault-700/30 text-vault-300' : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800'}">
            <i class="fas fa-tag w-4 text-center text-xs shrink-0"></i>
            <span class="flex-1 truncate">${escapeHtml(displayName)}</span>
        </button>${hasPermission('write') ? `<button data-permission="write" data-label-name="${escapeHtml(lbl)}" onclick="renameOrMergeLocalLabel(this.dataset.labelName)" title="Rename or merge label" aria-label="Rename or merge label" class="px-2 text-gray-500 hover:text-gray-200"><i class="fas fa-pen text-xs"></i></button>` : ''}</div>` });
    });
    list.innerHTML = items.map(i => i.html).join('');
}

function toggleLabelsSection() {
    labelsOpen = !labelsOpen;
    const chevron = document.getElementById('labelsChevron');
    if (chevron) chevron.style.transform = labelsOpen ? '' : 'rotate(-90deg)';
    renderLabels();
}

async function selectLabel(lbl) {
    requirePermission('read');
    const generation = clientLifecycleGeneration, request = ++outboundNavigationSeq;
    if (typeof outboundComposer !== 'undefined' && outboundComposer && !await closeComposer()) return;
    if (generation !== clientLifecycleGeneration || request !== outboundNavigationSeq) return;
    requirePermission('read');
    if (typeof leaveOutboundNavigation === 'function') leaveOutboundNavigation();
    resetWorkspaceQuery();
    currentLabel = lbl; currentFolder = 'INBOX'; selectedIds.clear(); selectionActive = false;
    document.getElementById('currentFolderMobile').textContent = lbl;
    renderLabels(); loadEmails(); closeReader(); closeMobileSidebar();
}

async function renameOrMergeLocalLabel(old_name) {
    requirePermission('write');
    requirePermission('read');
    const new_name = prompt('New label name (an existing label will be merged):', old_name)?.trim();
    if (!new_name || new_name === old_name) return;
    try {
        const account_id = localOrganizationAccount();
        const reference_policy = localReferencePolicy();
        if (!reference_policy) return;
        const scopedLabels = await api(`/labels?account_id=${account_id}`);
        const merge = (scopedLabels.labels || []).includes(new_name);
        const change = { account_id, old_name, new_name, reference_policy };
        const preview = await api('/labels/preview', { method: 'POST', body: JSON.stringify({ ...change, merge }) });
        if (!confirm(`${merge ? 'Merge' : 'Rename'} ${old_name} into ${new_name} on exactly ${preview.count} message(s)?${merge ? '\nDuplicate labels become one label.' : ''}`)) return;
        await api(`/labels/${merge ? 'merge' : 'rename'}`, { method: 'POST', body: JSON.stringify({ ...change, preview_id: preview.preview_id }) });
        if (currentLabel === old_name) currentLabel = new_name;
        await Promise.all([loadEmails(), loadLabels()]);
        setStatus(merge ? 'Labels merged.' : 'Label renamed.');
    } catch (err) { setStatus('Label change failed: ' + err.message); }
}


// ── Label management (add / remove labels from an email) ─────────────

function showOpenLabelDialog() {
    requirePermission('write');
    if (!currentEmail) return;
    showAddLabelDialog();
}

function showAddLabelDialog() {
    requirePermission('write');
    const modal = document.getElementById('addLabelModal');
    const input = document.getElementById('addLabelInput');
    input.value = '';

    const appliedLabels = currentEmail
        ? (currentEmail.labels || '').split(',').map(l => l.trim()).filter(l => l && !l.startsWith('\\'))
        : [];

    const chipsEl = document.getElementById('addLabelChips');
    chipsEl.innerHTML = appliedLabels.map(l =>
        `<span class="inline-flex items-center gap-1 px-2 py-0.5 bg-vault-700/40 text-vault-300 rounded-full text-xs">
            ${escapeHtml(l)}
            <button data-label-name="${escapeHtml(l)}" onclick="removeLabelFromEmail(this.dataset.labelName)" class="text-vault-500 hover:text-red-400 leading-none">&times;</button>
        </span>`
    ).join('');

    const sugEl = document.getElementById('addLabelSuggestions');
    const available = labels.filter(l => !appliedLabels.includes(l));
    if (available.length > 0) {
        sugEl.innerHTML = '<p class="text-xs text-gray-500 w-full mb-1">Existing labels:</p>' +
            available.map(l =>
                `<button data-label-name="${escapeHtml(l)}" onclick="_quickApplyLabel(this.dataset.labelName)"
                    class="px-2 py-0.5 bg-gray-800 hover:bg-vault-800/40 text-gray-400 hover:text-vault-300 rounded-full text-xs transition-colors">${escapeHtml(l)}</button>`
            ).join('');
    } else {
        sugEl.innerHTML = '';
    }

    modal.classList.remove('hidden');
    setTimeout(() => input.focus(), 100);
}

async function _quickApplyLabel(label) {
    requirePermission('write');
    if (!currentEmail) return;
    try {
        const tags = (currentEmail.labels || '').split(',').map(value => value.trim()).filter(Boolean);
        const payload = isDelegatedClient() ? { tags: [...new Set([...tags, label])] } : { label };
        const data = await mutateLocalMessage(currentEmail, '/labels', { method: 'PATCH', body: JSON.stringify(payload) });
        currentEmail.labels = data.labels;
        const idx = emails.findIndex(e => e.id === currentEmail.id);
        if (idx >= 0) emails[idx].labels = data.labels;
        renderEmailViewer(currentEmail);
        loadLabels();
        showAddLabelDialog(); // refresh dialog
    } catch (err) { setStatus('Error: ' + err.message); }
}

async function applyLabelToEmail() {
    requirePermission('write');
    const label = document.getElementById('addLabelInput').value.trim();
    if (!label) return;
    if (currentEmail) {
        await _quickApplyLabel(label);
    }
    document.getElementById('addLabelInput').value = '';
}

async function removeLabelFromEmail(label) {
    requirePermission('write');
    if (!currentEmail) return;
    try {
        const data = isDelegatedClient()
            ? await mutateLocalMessage(currentEmail, '/labels', { method: 'PATCH', body: JSON.stringify({ tags: (currentEmail.labels || '').split(',').map(value => value.trim()).filter(value => value && value !== label) }) })
            : await mutateLocalMessage(currentEmail, `/labels/${encodeURIComponent(label)}`, { method: 'DELETE' });
        currentEmail.labels = data.labels;
        const idx = emails.findIndex(e => e.id === currentEmail.id);
        if (idx >= 0) emails[idx].labels = data.labels;
        renderEmailViewer(currentEmail);
        loadLabels();
        if (!document.getElementById('addLabelModal').classList.contains('hidden')) {
            showAddLabelDialog(); // refresh if dialog still open
        }
    } catch (err) { setStatus('Error: ' + err.message); }
}
