// Batch actions use a bounded preview and retain each item's result.
function bulkMarkRead(isRead) { return previewWorkspaceBulk(isRead ? 'read' : 'unread'); }
function bulkStar(flagged = true) { return previewWorkspaceBulk(flagged ? 'star' : 'unstar'); }
function bulkSpam() { return previewWorkspaceBulk('move', 'Spam'); }
function bulkLabel(remove = false) {
    requirePermission('write');
    const label = prompt(remove ? 'Label to remove:' : 'Label to add:');
    if (label?.trim()) return previewWorkspaceBulk(remove ? 'label_remove' : 'label_add', label.trim());
}

function workspaceBatchRequest(action, value = null) {
    return {
        ...(workspaceUseAllMatches ? { selector: currentWorkspaceQuery() } : { message_ids: [...selectedIds] }),
        action, value, dry_run: true,
    };
}

async function previewWorkspaceBulk(action, value = null) {
    requirePermission('write');
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    const navigation = captureWorkspaceNavigation();
    if (!workspaceUseAllMatches && !selectedIds.size) return;
    const sequence = ++workspacePreviewRequestSequence;
    const request = workspaceBatchRequest(action, value);
    try {
        const preview = await api('/bulk', { method: 'POST', body: JSON.stringify(request) });
        if (generation !== clientLifecycleGeneration || sequence !== workspacePreviewRequestSequence) return;
        workspacePreview = { request, result: preview, idempotencyKey: crypto.randomUUID() };
        workspaceResult = preview; workspaceResultVersion++;
        if (workspaceNavigationCurrent(navigation)) await showWorkspacePanel('results');
        else showWorkspaceNotice('Batch preview is ready. Open Details to review it.', preview);
    } catch (err) {
        if (generation !== clientLifecycleGeneration || sequence !== workspacePreviewRequestSequence) return;
        workspacePreview = null;
        showWorkspaceNotice('Batch preview failed: ' + err.message);
    }
}

async function applyWorkspaceBulk(expectedPreview = null) {
    requirePermission('write');
    const generation = clientLifecycleGeneration;
    const navigation = captureWorkspaceNavigation();
    if (!workspacePreview) return;
    if (expectedPreview && expectedPreview !== workspacePreview) { showWorkspaceNotice('Preview changed. Open Details and review it before applying.'); return; }
    const preview = workspacePreview;
    workspacePreviewRequestSequence++;
    const request = { ...preview.request, dry_run: false, idempotency_key: preview.idempotencyKey };
    if (preview.result.snapshot_id) request.snapshot_id = preview.result.snapshot_id;
    else if (preview.result.message_ids) { request.message_ids = preview.result.message_ids; delete request.selector; }
    try {
        const result = await api('/bulk', { method: 'POST', body: JSON.stringify(request) });
        if (generation !== clientLifecycleGeneration) return;
        workspacePreview = null;
        workspaceLastOperation = result.operation_id || null;
        workspaceResult = result; workspaceResultVersion++;
        const failures = (result.items || []).filter(item => !['applied','changed','unchanged','ok'].includes(item.status));
        showWorkspaceNotice(failures.length ? `Batch completed with ${failures.length} item problem(s). Review details.` : 'Batch applied. Undo is available.', result);
        clearSelection(); workspaceUseAllMatches = false;
        if (hasPermission('read')) await Promise.all([loadEmails(), loadFolders(), loadLabels()]);
        if (generation !== clientLifecycleGeneration) return;
        if (hasPermission('read') && workspaceNavigationCurrent(navigation)) await showWorkspacePanel('results');
    } catch (err) { if (generation === clientLifecycleGeneration) showWorkspaceNotice('Batch failed: ' + err.message); }
}

async function undoLastBulk() {
    requirePermission('write');
    const generation = clientLifecycleGeneration;
    const navigation = captureWorkspaceNavigation();
    if (!workspaceLastOperation) return;
    workspacePreviewRequestSequence++;
    try {
        const result = await api(`/bulk/${encodeURIComponent(workspaceLastOperation)}/undo`, { method: 'POST' });
        if (generation !== clientLifecycleGeneration) return;
        workspaceResult = result; workspaceResultVersion++;
        const conflicts = (result.items || []).filter(item => item.status === 'conflict');
        workspaceLastOperation = null;
        showWorkspaceNotice(conflicts.length ? `Undo: ${conflicts.length} conflict(s); newer edits were kept.` : 'Batch undone.', result);
        if (hasPermission('read')) await Promise.all([loadEmails(), loadFolders(), loadLabels()]);
        if (generation !== clientLifecycleGeneration) return;
        if (hasPermission('read') && workspaceNavigationCurrent(navigation)) await showWorkspacePanel('results');
    } catch (err) { if (generation === clientLifecycleGeneration) showWorkspaceNotice('Undo failed: ' + err.message); }
}

async function bulkDelete() {
    requirePermission(currentFolder === 'Trash' ? 'purge' : 'write');
    if (currentFolder !== 'Trash') return previewWorkspaceBulk('move', 'Trash');
    try {
        let ids = [...selectedIds];
        if (workspaceUseAllMatches) {
            requirePermission('read');
            const matches = await api('/query', { method: 'POST', body: JSON.stringify({ filters: currentWorkspaceQuery(), limit: 1000 }) });
            if (matches.count > 1000) throw new Error('Purge is limited to 1,000 messages. Narrow this query or select explicit messages.');
            ids = matches.items.map(e => e.id);
        }
        if (!ids.length) return;
        if (!await previewAndApplyPurge({ message_ids: ids })) return;
        clearSelection(); workspaceUseAllMatches = false; workspaceLastOperation = null;
        if (hasPermission('read')) await Promise.all([loadEmails(), loadFolders(), loadLabels()]);
    } catch (err) {
        showWorkspaceNotice('Purge failed: ' + err.message);
    }
}

function showBulkMoveMenu(evt) { requirePermission('write'); _openMoveMenu(evt, folder => previewWorkspaceBulk('move', folder)); }
