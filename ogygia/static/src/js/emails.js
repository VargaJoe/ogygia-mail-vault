// ── Email list ───────────────────────────────────────────────────────

function _buildMessageQueryParams() {
    const off = currentPage * pageSize;
    const params = new URLSearchParams({
        folder: currentFolder,
        limit: pageSize.toString(),
        offset: off.toString(),
    });
    params.set('sort', sortOrder);
    // General search: metadata-first; body search stays explicit.
    if (parsedSearch.meta) params.set('search', parsedSearch.meta);
    if (parsedSearch.body) params.set('search_body', parsedSearch.body);
    // Field-specific search tokens
    if (parsedSearch.from) params.set('search_from', parsedSearch.from);
    if (parsedSearch.subject) params.set('search_subject', parsedSearch.subject);
    if (parsedSearch.to) params.set('search_to', parsedSearch.to);
    if (parsedSearch.account) params.set('search_account', parsedSearch.account);
    if (parsedSearch.date) params.set('search_date', parsedSearch.date);
    if (parsedSearch.hasAttachment) params.set('has_attachment', 'true');
    if (parsedSearch.from || parsedSearch.subject || parsedSearch.to || parsedSearch.meta || parsedSearch.body || parsedSearch.account || parsedSearch.date) {
        if (searchAllFolders) params.set('all_folders', 'true');
    }
    if (filterAccountId) params.set('account_id', filterAccountId.toString());
    if (currentLabel) params.set('label', currentLabel);
    return params;
}

function _renderPagination() {
    if (currentOutboundView) { document.getElementById('paginationBar').classList.add('hidden'); return; }
    const totalPages = Math.ceil(totalEmails / pageSize);
    const pgBar = document.getElementById('paginationBar');
    pgBar.classList.toggle('hidden', totalPages <= 1);
    if (totalPages > 1) {
        const startItem = currentPage * pageSize + 1;
        const endItem = Math.min((currentPage + 1) * pageSize, totalEmails);
        document.getElementById('pageIndicator').textContent = `${startItem}\u2013${endItem} of ${totalEmails.toLocaleString('en')}`;
        document.getElementById('prevPageBtn').disabled = currentPage === 0;
        document.getElementById('nextPageBtn').disabled = !workspaceNextCursor;
    }
}

async function _loadEmailCount(params, requestSeq) {
    if (currentOutboundView || requestSeq !== emailLoadSeq) return;
    try {
        if (emailCountAbortController) emailCountAbortController.abort();
        emailCountAbortController = new AbortController();
        const countParams = new URLSearchParams(params.toString());
        countParams.delete('limit');
        countParams.delete('offset');
        countParams.delete('include_total');
        const countData = await api(`/messages/count?${countParams}`, {
            signal: emailCountAbortController.signal,
            priority: 'low',
        });
        if (requestSeq !== emailLoadSeq) return;

        totalEmails = Number(countData.total || 0);
        document.getElementById('emailCount').textContent = `${totalEmails} emails`;
        _renderPagination();

        const ctxLabel = currentLabel ? `label: ${currentLabel}` : currentFolder;
        setStatus(`${totalEmails} messages in ${ctxLabel}`);
    } catch (err) {
        if (requestSeq === emailLoadSeq && !currentOutboundView && !isAbortError(err)) {
            setStatus('Error: ' + err.message);
        }
    }
}

function _scheduleEmailCount(params, requestSeq) {
    if (emailCountIdleHandle !== null && 'cancelIdleCallback' in window) {
        window.cancelIdleCallback(emailCountIdleHandle);
        emailCountIdleHandle = null;
    }
    if (emailCountTimerHandle !== null) {
        clearTimeout(emailCountTimerHandle);
        emailCountTimerHandle = null;
    }

    const run = () => {
        _loadEmailCount(params, requestSeq);
    };

    if ('requestIdleCallback' in window) {
        emailCountIdleHandle = window.requestIdleCallback(() => {
            emailCountIdleHandle = null;
            run();
        }, { timeout: 1200 });
    } else {
        emailCountTimerHandle = setTimeout(() => {
            emailCountTimerHandle = null;
            run();
        }, 180);
    }
}

async function loadEmails(resetPage = true) {
    if (currentOutboundView) return showOutboundList(currentOutboundView);
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    let requestSeq;
    try {
        if (resetPage) { currentPage = 0; workspaceCursorPages = [null]; workspaceNextCursor = null; }
        requestSeq = ++emailLoadSeq;
        if (emailLoadAbortController) emailLoadAbortController.abort();
        emailLoadAbortController = new AbortController();
        if (emailCountAbortController) emailCountAbortController.abort();

        setStatus('Loading…');
        const data = await api('/query', {
            method: 'POST', signal: emailLoadAbortController.signal,
            body: JSON.stringify({ filters: currentWorkspaceQuery(), limit: pageSize, cursor: workspaceCursorPages[currentPage] || null }),
        });
        if (requestSeq !== emailLoadSeq || generation !== clientLifecycleGeneration || currentOutboundView) return;
        emails = data.items;
        totalEmails = Number(data.count || 0);
        workspaceNextCursor = data.next_cursor;
        workspaceCursorPages[currentPage + 1] = data.next_cursor;
        renderEmailList();
        document.getElementById('emailCount').textContent = `${totalEmails} emails`;
        _renderPagination();
        setStatus(`${totalEmails} matching messages`);
        refreshSearchIndexStatus();
    } catch (err) {
        if (requestSeq === emailLoadSeq && generation === clientLifecycleGeneration && !currentOutboundView && !isAbortError(err)) {
            setStatus('Error: ' + err.message);
        }
    }
}

function _getEmailRow(id) {
    return document.querySelector(`.email-item[data-email-id="${id}"]`);
}

function _syncEmailSelectionRow(id) {
    const row = _getEmailRow(id);
    if (!row) return;
    const checked = selectedIds.has(id);
    row.classList.toggle('bg-vault-900/20', checked);
    const checkbox = row.querySelector('.email-chk');
    if (checkbox) checkbox.checked = checked;
}

function _syncActiveEmailRow(previousId, nextId) {
    if (previousId != null) {
        const previousRow = _getEmailRow(previousId);
        if (previousRow) previousRow.classList.remove('active');
    }
    if (nextId != null) {
        const nextRow = _getEmailRow(nextId);
        if (nextRow) nextRow.classList.add('active');
    }
}

function handleSortChange(value) {
    requirePermission('read');
    sortOrder = value || 'date_desc';
    currentPage = 0;
    loadEmails();
}

function prevPage() { if (currentPage > 0) { currentPage--; loadEmails(false); } }
function nextPage() { if (workspaceNextCursor) { currentPage++; loadEmails(false); } }

function changePageSize(val) {
    requirePermission('read');
    pageSize = parseInt(val) || 50;
    currentPage = 0;
    loadEmails();
}

function handleSearch(value) {
    requirePermission('read');
    clearTimeout(searchTimeout);
    searchTimeout = setTimeout(() => {
        resetWorkspaceQuery();
        // Parse field-specific prefixes: from:, subject:, to:, account:, date:, body:, all:, has:attachment
        parsedSearch = {};
        let remainder = value;
        const tokenRe = /\b(from|subject|to|cc|account|date|body|all|has):(\S+)/gi;
        let match;
        while ((match = tokenRe.exec(value)) !== null) {
            const key = match[1].toLowerCase();
            const val = match[2];
            if (key === 'from') parsedSearch.from = val;
            else if (key === 'subject') parsedSearch.subject = val;
            else if (key === 'to' || key === 'cc') parsedSearch.to = val;
            else if (key === 'account') parsedSearch.account = val;
            else if (key === 'date') parsedSearch.date = val;
            else if (key === 'body') parsedSearch.body = val;
            else if (key === 'all') { parsedSearch.meta = val; parsedSearch.body = val; }
            else if (key === 'has' && val.toLowerCase() === 'attachment') parsedSearch.hasAttachment = true;
            remainder = remainder.replace(match[0], '').trim();
        }
        searchTerm = value;
        if (remainder.trim()) parsedSearch.meta = remainder.trim();
        loadEmails();
    }, 300);
}

function renderEmailList() {
    if (currentOutboundView) return;
    const list = document.getElementById('emailList');
    if (emails.length === 0) {
        list.innerHTML = `<div class="flex flex-col items-center justify-center h-full text-gray-600 p-4">
            <i class="fas fa-inbox text-3xl mb-2"></i>
            <p class="text-sm">No emails${searchTerm ? ' matching "'+escapeHtml(searchTerm)+'"' : ''}</p></div>`;
        return;
    }
    list.innerHTML = emails.map(em => {
        const active = em.id === currentEmailId;
        const unread = !em.is_read;
        const acctId = em.account_id || 0;
        const color = acctId ? acctColor(acctId) : '#6b7280';
        const checked = selectedIds.has(em.id);
        return `
            <div class="email-item group ${active?'active':''} ${unread?'unread':''} ${checked?'bg-vault-900/20':''} cursor-pointer px-3 py-2.5 border-b border-gray-800/50 flex items-start gap-2"
                 data-email-id="${em.id}"
                 onclick="handleEmailClick(event, ${em.id})">
                <div class="shrink-0 pt-0.5" onclick="event.stopPropagation(); toggleSelect(${em.id})">
                    <input type="checkbox" class="rounded border-gray-600 text-vault-500 bg-gray-800 email-chk pointer-events-none"
                        ${checked ? 'checked' : ''}>
                </div>
                <div class="flex-1 min-w-0">
                    <div class="flex items-center justify-between mb-0.5">
                        <span class="flex items-center gap-1.5 text-sm ${unread?'text-white':'text-gray-300'} truncate flex-1">
                            <span class="acct-dot" style="background:${color}" title="${escapeHtml(em.account_name||'')}"></span>
                            ${escapeHtml(senderName(em.sender))}
                        </span>
                        <span class="text-xs text-gray-500 ml-2 shrink-0">${formatDate(em.date||em.received_date)}</span>
                    </div>
                    <div class="text-sm ${unread?'text-gray-200':'text-gray-400'} truncate">
                        ${escapeHtml(em.subject||'(no subject)')}
                    </div>
                    <div class="flex items-center gap-1 mt-0.5">
                        ${accounts.some(account => Number(account.id) === Number(acctId) && account.source_kind === 'smtp_capture') ? '<span class="text-[10px] px-1 rounded bg-vault-900/40 text-vault-300">SMTP test</span>' : ''}
                        ${em.has_attachments ? '<i class="fas fa-paperclip text-gray-600 text-xs"></i>' : ''}
                        ${em.is_flagged ? '<i class="fas fa-star text-yellow-500 text-xs"></i>' : ''}
                        ${em.labels ? em.labels.split(',').filter(l=>l.trim()&&!l.startsWith('\\')).slice(0,2).map(l=>`<span class="text-[10px] px-1 rounded bg-vault-900/40 text-vault-400">${escapeHtml(l.trim())}</span>`).join('') : ''}
                    </div>
                </div>
            </div>`;
    }).join('');
    if (!perfState.firstListRendered && perfState.unlockStartedAt > 0) {
        perfState.firstListRendered = true;
        perfLog('unlock_to_first_list_render', perfNow() - perfState.unlockStartedAt, {
            rows: emails.length,
            folder: currentFolder,
        });
    }
    // Update bulk bar visibility
    _updateBulkBar();
}

function handleEmailClick(event, id) {
    requirePermission('read');
    // If checkbox was clicked, handled by toggleSelect already
    if (event.target.type === 'checkbox') return;
    // In selection mode, clicking row toggles selection
    if (selectionActive) { toggleSelect(id); return; }
    openEmail(id);
}

function toggleSelect(id) {
    if (selectedIds.has(id)) selectedIds.delete(id);
    else selectedIds.add(id);
    selectionActive = selectedIds.size > 0;
    _syncEmailSelectionRow(id);
    _updateBulkBar();
}

function selectAll(checked) {
    if (checked) emails.forEach(em => selectedIds.add(em.id));
    else selectedIds.clear();
    selectionActive = selectedIds.size > 0;
    emails.forEach(em => _syncEmailSelectionRow(em.id));
    _updateBulkBar();
}

function clearSelection() {
    selectedIds.clear(); selectionActive = false;
    emails.forEach(em => _syncEmailSelectionRow(em.id));
    _updateBulkBar();
}

function _updateBulkBar() {
    const bar = document.getElementById('bulkActionBar');
    const count = selectedIds.size;
    bar.classList.toggle('hidden', count === 0 || (!hasPermission('write') && !hasPermission('purge')));
    const deleteButton = bar.querySelector?.('[onclick="bulkDelete()"]');
    if (deleteButton) {
        deleteButton.dataset.permission = currentFolder === 'Trash' ? 'purge' : 'write';
        deleteButton.toggleAttribute('data-permission-denied', !hasPermission(deleteButton.dataset.permission));
        deleteButton.classList.toggle('hidden', !hasPermission(deleteButton.dataset.permission));
    }
    if (count > 0) {
        document.getElementById('selectedCount').textContent = `${count} selected`;
        document.getElementById('selectAllChk').checked = count === emails.length;
    }
}
