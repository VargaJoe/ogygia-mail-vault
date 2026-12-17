// Drafts and own SMTP submissions share the mailbox navigation and account filter.
let outboundListAbortController = null;

function invalidateMailList() {
    emailLoadSeq++;
    emailLoadAbortController?.abort();
    emailCountAbortController?.abort();
    if (emailCountIdleHandle !== null && 'cancelIdleCallback' in window) window.cancelIdleCallback(emailCountIdleHandle);
    if (emailCountTimerHandle !== null) clearTimeout(emailCountTimerHandle);
    if (searchTimeout !== null) clearTimeout(searchTimeout);
    emailCountIdleHandle = null; emailCountTimerHandle = null; searchTimeout = null;
}

function updateNavigationControls() {
    const outbound = Boolean(currentOutboundView);
    document.getElementById('mailListControls')?.classList.toggle('hidden', outbound || !hasPermission('read'));
    document.getElementById('outboundListHeader')?.classList.toggle('hidden', !outbound);
    if (outbound) {
        for (const id of ['bulkActionBar','paginationBar','workspaceNotice','exportMenu','moveToMenu','emptyTrashBtn']) document.getElementById(id)?.classList.add('hidden');
    }
}

function leaveOutboundNavigation() {
    outboundNavigationSeq++;
    currentOutboundView = null;
    outboundListToken++;
    outboundListAbortController?.abort();
    outboundListAbortController = null;
    updateNavigationControls();
    renderFolders(navigationFolders);
}

function resetOutboundNavigation() {
    navigationFolders = [];
    folderLoadSeq++; labelLoadSeq++;
    leaveOutboundNavigation();
}

function outboundNavigationSnapshot() {
    return {generation:clientLifecycleGeneration, token:outboundListToken, kind:currentOutboundView, accountId:filterAccountId};
}

function outboundNavigationCurrent(view) {
    return view.generation === clientLifecycleGeneration && view.token === outboundListToken
        && view.kind === currentOutboundView && view.accountId === filterAccountId;
}

async function showIntegratedOutboundList(kind, accountId = null) {
    if (!['drafts','outbox'].includes(kind)) throw new Error('Unknown outbound view.');
    requirePermission(kind === 'drafts' ? 'draft' : 'send');
    const id = accountId == null ? filterAccountId : requireOutboundAccount(accountId);
    if (id != null) requireOutboundAccount(id);
    const generation = clientLifecycleGeneration, request = ++outboundNavigationSeq;
    const changingView = currentOutboundView !== kind || filterAccountId !== id;
    if (changingView && outboundComposer && !await closeComposer()) return;
    if (generation !== clientLifecycleGeneration || request !== outboundNavigationSeq) return;
    requirePermission(kind === 'drafts' ? 'draft' : 'send');
    if (id != null) requireOutboundAccount(id);
    filterAccountId = id == null ? null : Number(id);
    renderAccountFilter();
    currentOutboundView = kind;
    currentLabel = null;
    invalidateMailList();
    selectedIds.clear(); selectionActive = false; emails = [];
    resetWorkspaceQuery();
    closeReader(); closeMobileSidebar();
    outboundListAbortController?.abort();
    outboundListAbortController = new AbortController();
    const signal = outboundListAbortController.signal;
    ++outboundListToken;
    const view = outboundNavigationSnapshot();
    const alive = () => outboundNavigationCurrent(view);
    const title = kind === 'drafts' ? 'Drafts' : 'Outbox';
    const scope = id == null ? 'All accounts' : accounts.find(account => Number(account.id) === Number(id))?.name || 'Account';
    updateNavigationControls(); renderFolders(navigationFolders); renderLabels();
    document.getElementById('currentFolderMobile').textContent = title;
    document.getElementById('outboundListTitle').textContent = title;
    document.getElementById('outboundListSummary').textContent = `${scope} · Loading…`;
    document.getElementById('emailCount').textContent = '';
    const list = document.getElementById('emailList');
    const rows = document.createElement('div'); rows.id = 'outboundRows'; rows.className = 'p-3 space-y-3'; rows.textContent = 'Loading…';
    list.replaceChildren(rows);
    try {
        const result = await api(`/outbound/${kind}${id == null ? '' : '?account_id=' + Number(id)}`, {signal});
        if (!alive()) return;
        const items = result[kind] || [];
        if (!Array.isArray(items)) throw new Error('Invalid outbound list.');
        // Validate the entire response before exposing any row or action.
        for (const item of items) {
            if (id != null && Number(item.account_id) !== Number(id)) throw permissionError('Unexpected outbound account.');
            requireOutboundSender(item.account_id, item.sender_id);
            if (item.id == null) throw new Error('Invalid outbound response.');
        }
        const targets = kind === 'drafts' ? outboundDraftTargets : outboundOutboxTargets;
        // A list snapshot may predate a draft save acknowledged while it was
        // loading. Keep the current composer's authority for that saved draft.
        const activeDraft = kind === 'drafts' && composerIsCurrent(outboundComposer) && outboundComposer.id != null && Number.isInteger(outboundComposer.revision)
            ? targets.get(String(outboundComposer.id)) : null;
        targets.clear();
        for (const item of items) rememberOutboundTarget(targets, item);
        if (activeDraft?.generation === clientLifecycleGeneration) {
            try { rememberOutboundTarget(targets, activeDraft); }
            catch (_) { /* A changed live scope must not retain draft authority. */ }
        }
        rows.replaceChildren();
        document.getElementById('emailCount').textContent = `${items.length} ${kind === 'drafts' ? 'drafts' : 'submissions'}`;
        document.getElementById('outboundListSummary').textContent = `${scope} · ${items.length} ${kind === 'drafts' ? 'drafts' : 'own submissions'}`;
        setStatus(`${items.length} ${kind === 'drafts' ? 'drafts' : 'own submissions'} · ${scope}`);
        if (!items.length) { rows.textContent = kind === 'drafts' ? 'No drafts.' : 'No own submissions.'; return; }
        for (const item of items) {
            const row = document.createElement('article'); row.className = 'p-3 border border-gray-700 rounded space-y-2';
            row.dataset.accountId = String(item.account_id); row.dataset.outboundId = String(item.id);
            const account = document.createElement('p'); account.className = 'text-xs text-vault-300';
            account.textContent = accounts.find(value => Number(value.id) === Number(item.account_id))?.name || 'Account'; row.append(account);
            const subject = document.createElement('div'); subject.className = 'text-sm text-white'; subject.textContent = item.subject || '(no subject)'; row.append(subject);
            const detail = document.createElement('p'); detail.className = 'text-xs text-gray-400';
            detail.textContent = kind === 'drafts' ? 'Revision ' + item.revision : `SMTP: ${item.status} · Sent filing: ${item.filing_status || 'not requested'}${item.error_code ? ' · ' + item.error_code : ''}`;
            row.append(detail);
            const actions = document.createElement('div'); actions.className = 'flex flex-wrap gap-2 text-xs';
            const action = (label, fn) => {
                const button = document.createElement('button'); button.type = 'button'; button.className = 'px-3 py-2 bg-gray-800 rounded'; button.textContent = label;
                button.onclick = () => Promise.resolve().then(() => { if (alive()) return fn(); }).catch(outboundFail); actions.append(button);
            };
            if (kind === 'drafts') {
                action('Open', async () => { requirePermission('draft'); const target = requireOutboundTarget(outboundDraftTargets, item.id); await openComposer({accountId:target.account_id, senderId:target.sender_id, draftId:item.id}); });
                action('Delete', async () => { await deleteOutboundDraft(item.id); if (alive()) await showOutboundList(kind); });
            } else {
                if (item.accepted?.length) { const accepted = document.createElement('p'); accepted.className = 'text-xs text-green-300'; accepted.textContent = 'Accepted by SMTP: ' + item.accepted.join(', '); row.append(accepted); }
                if (Object.keys(item.refused || {}).length) { const refused = document.createElement('p'); refused.className = 'text-xs text-amber-300'; refused.textContent = 'Refused: ' + Object.keys(item.refused).join(', '); row.append(refused); }
                if (['queued','preparing','awaiting_unlock'].includes(item.status)) action('Cancel before DATA', () => outboundAction(item.id, 'cancel'));
                if (['queued','awaiting_unlock'].includes(item.status)) action('Resume explicitly', () => outboundAction(item.id, 'resume'));
                if ((item.retryable || (item.status === 'accepted' && Object.keys(item.refused || {}).length)) && item.status !== 'delivery_unknown' && !item.refused_retry_id) action('Retry refused / safe recipients', () => outboundAction(item.id, 'retry'));
                if (item.status === 'delivery_unknown') {
                    const warning = document.createElement('p'); warning.className = 'text-xs text-amber-300'; warning.textContent = 'The SMTP result is unknown. A new retry can deliver duplicates.'; row.append(warning);
                    action('Assume accepted', () => outboundAction(item.id, 'resolve', {decision:'assume_accepted'}));
                    action('Retry with duplicate risk', () => outboundAction(item.id, 'resolve', {decision:'retry'}));
                }
                if (item.status === 'accepted' && ['pending','failed','filing_unknown','unknown','uncertain'].includes(item.filing_status)) action('Retry Sent filing only', () => outboundAction(item.id, 'filing/retry'));
            }
            row.append(actions); rows.append(row);
        }
    } catch (error) {
        if (alive() && !isAbortError(error)) {
            rows.replaceChildren(); rows.textContent = 'Unavailable: ' + error.message;
            document.getElementById('outboundListSummary').textContent = `${scope} · Unavailable`;
            setStatus(error.message);
        }
    }
}
