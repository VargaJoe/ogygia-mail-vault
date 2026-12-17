// Mail workspace: one shared query, durable job history and reversible batches.
let workspaceFilters = null;
let workspaceViewId = null;
let workspaceCursorPages = [null];
let workspaceNextCursor = null;
let workspaceActiveJob = null;
let workspaceJobs = [];
let workspaceLastOperation = null;
let workspaceResult = null;
let workspacePreview = null;
let workspaceUseAllMatches = false;
let workspaceEventCursor = null;
let workspaceRefreshActive = false;
let workspaceCurrentTab = 'search';
let workspaceNavigationGeneration = 0;
let workspaceResultVersion = 0;
let workspacePreviewRequestSequence = 0;

function captureWorkspaceNavigation() {
    const settings = typeof settingsState === 'undefined' ? null : settingsState;
    return {generation:clientLifecycleGeneration,navigation:workspaceNavigationGeneration,mailNavigation:typeof outboundNavigationSeq === 'undefined' ? 0 : outboundNavigationSeq,settings,tab:settings?.tab,section:workspaceCurrentTab,body:document.getElementById('workspacePanelBody')};
}
function workspaceNavigationCurrent(view) {
    const settings = typeof settingsState === 'undefined' ? null : settingsState;
    return view.generation === clientLifecycleGeneration && view.navigation === workspaceNavigationGeneration
        && view.mailNavigation === (typeof outboundNavigationSeq === 'undefined' ? 0 : outboundNavigationSeq)
        && view.settings === settings && view.tab === settings?.tab
        && (view.tab !== 'workspace' || (view.section === workspaceCurrentTab && view.body === document.getElementById('workspacePanelBody')));
}

function currentWorkspaceQuery() {
    if (workspaceFilters) return { ...workspaceFilters, sort: sortOrder };
    const filters = { folder: currentFolder, all_folders: searchAllFolders || !!currentLabel, sort: sortOrder };
    if (filterAccountId) filters.account_ids = [filterAccountId];
    if (currentLabel) filters.labels = [currentLabel];
    for (const [token, field] of Object.entries({ meta: 'search', body: 'body', from: 'sender', to: 'recipient', subject: 'subject', account: 'search_account', date: 'search_date' })) {
        if (parsedSearch[token]) filters[field] = parsedSearch[token];
    }
    if (parsedSearch.hasAttachment) filters.has_attachment = true;
    return filters;
}

function resetWorkspaceQuery() {
    workspaceFilters = null;
    workspaceViewId = null;
    workspaceCursorPages = [null];
    workspaceNextCursor = null;
    workspaceUseAllMatches = false;
}

function workspaceNode(tag, text, className = '') {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    node.className = className;
    return node;
}

function workspaceButton(text, fn, permission = null) {
    const node = workspaceNode('button', text, 'px-3 py-1.5 rounded bg-gray-800 hover:bg-gray-700 text-sm');
    node.type = 'button';
    if (permission) { node.dataset.permission = permission; node.classList.toggle('hidden', !hasPermission(permission)); }
    node.addEventListener('click', event => { if (permission) requirePermission(permission); return fn(event); });
    return node;
}

function workspaceField(form, id, title, value = '', type = 'text') {
    const label = workspaceNode('label', title, 'block text-xs text-gray-400');
    const input = workspaceNode('input');
    input.id = id; input.type = type; input.value = value ?? '';
    input.className = 'block mt-1 mb-3 w-full px-2 py-1.5 rounded bg-gray-800 border border-gray-700 text-white text-sm';
    label.append(input); form.append(label);
    return input;
}

function workspaceSelect(form, id, title, choices, value = '') {
    const label = workspaceNode('label', title, 'block text-xs text-gray-400');
    const select = workspaceNode('select'); select.id = id;
    select.className = 'block mt-1 mb-3 w-full px-2 py-1.5 rounded bg-gray-800 text-white text-sm';
    for (const [key, text] of choices) { const opt = workspaceNode('option', text); opt.value = key; select.append(opt); }
    select.value = String(value ?? ''); label.append(select); form.append(label); return select;
}

function ensureWorkspacePanel() {
    let modal = document.getElementById('workspaceModal');
    if (modal?.isConnected) { renderWorkspaceTabs(document.getElementById('workspaceTabs')); return modal; }
    modal = workspaceNode('section', null, 'hidden');
    modal.id = 'workspaceModal';
    const tabs = workspaceNode('nav', null, 'flex flex-wrap gap-2 mb-4');
    tabs.setAttribute('aria-label','Mail operations');
    tabs.id = 'workspaceTabs'; renderWorkspaceTabs(tabs);
    const body = workspaceNode('div'); body.id = 'workspacePanelBody';
    modal.append(tabs, body);
    const host = document.getElementById('settingsPanel-workspace') || document.body;
    host.append(modal);
    modal._close = closeWorkspacePanel;
    modal.addEventListener('keydown', event => {
        if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeWorkspacePanel(); return; }
    });
    return modal;
}

function renderWorkspaceTabs(tabs) {
    tabs.replaceChildren();
    for (const [key, name, grant] of [['search', 'Search', 'read'], ['sync', 'Sync jobs', 'read sync manage_sync'], ['remote', 'Provider actions', 'remote_write'], ['purge', 'Purge', 'purge'], ['results', 'Batch results', 'read']]) {
        if (!grant.split(' ').some(hasPermission)) continue;
        const button = workspaceButton(name, () => showWorkspacePanel(key)); button.dataset.permission = grant;
        button.setAttribute('aria-pressed',String(key === workspaceCurrentTab)); tabs.append(button);
    }
}

function closeWorkspacePanel() {
    if (typeof settingsState !== 'undefined' && settingsState?.tab === 'workspace') return closeSettings();
    document.getElementById('workspaceModal')?.classList.add('hidden');
}

async function showWorkspacePanel(tab = 'search', embedded = false) {
    if (tab === 'search' && !hasPermission('read')) tab = ['sync', 'manage_sync'].some(hasPermission) ? 'sync' : hasPermission('remote_write') ? 'remote' : hasPermission('purge') ? 'purge' : tab;
    if (tab === 'search' || tab === 'results') requirePermission('read');
    else if (tab === 'remote') requirePermission('remote_write');
    else if (tab === 'purge') requirePermission('purge');
    else if (!['read', 'sync', 'manage_sync'].some(hasPermission)) requirePermission('sync');
    const generation = clientLifecycleGeneration;
    if (workspaceCurrentTab !== tab) workspaceNavigationGeneration++;
    workspaceCurrentTab = tab;
    if (!embedded && typeof showSettings === 'function') {
        const previous = settingsState;
        const target = previous && previous.tab !== 'workspace' ? {tab:previous.tab,focus:document.activeElement} : null;
        if (previous) previous.workspaceRendered = false;
        const body = await showSettings('workspace');
        if (body && target && settingsCurrent(previous) && previous.tab === 'workspace') previous.workspaceReturn = target;
        return body;
    }
    const modal = ensureWorkspacePanel();
    modal.classList.remove('hidden');
    modal.querySelector('button')?.focus();
    // Detach the old result body so a delayed response cannot populate another tab/session.
    document.getElementById('workspacePanelBody')?.remove();
    const body = workspaceNode('div'); body.id = 'workspacePanelBody'; modal.append(body);
    const settings = typeof settingsState === 'undefined' ? null : settingsState;
    if (tab === 'search') renderWorkspaceSearch(body);
    else if (tab === 'results') await renderWorkspaceResults(body);
    else if (tab === 'remote') await renderWorkspaceRemote(body);
    else if (tab === 'purge') renderWorkspacePurge(body);
    else await renderWorkspaceSync(body);
    if (generation !== clientLifecycleGeneration || !body.isConnected || body !== document.getElementById('workspacePanelBody')
        || workspaceCurrentTab !== tab || (settings && (!settingsCurrent(settings) || settings.tab !== 'workspace'))) return null;
    applyClientPermissions();
    return body;
}

function renderWorkspacePurge(body) {
    requirePermission('purge');
    const generation = clientLifecycleGeneration;
    body.append(workspaceNode('p', 'Permanently remove stored message bodies, original MIME and attachments. Source identities remain, so sync will not download them again. Provider mail is unchanged.', 'mb-3 text-sm text-gray-300'));
    const form = workspaceNode('form');
    const mode = workspaceSelect(form, 'wsPurgeMode', 'Selection', [['trash', 'Empty Trash'], ['retention', 'Trash older than a date'], ['selected', 'Explicit message IDs']], 'trash');
    const allowedAccounts = accounts.filter(account => !isDelegatedClient() || clientCapabilities?.account_ids === null || clientCapabilities?.account_ids?.includes(account.id));
    const account = workspaceSelect(form, 'wsPurgeAccount', 'Account', [['', 'All allowed accounts'], ...allowedAccounts.map(item => [String(item.id), `${item.name} (${item.id})`])]);
    const olderThan = workspaceField(form, 'wsPurgeOlderThan', 'Older than (UTC date)', '', 'date');
    const ids = workspaceField(form, 'wsPurgeIds', 'Message IDs (comma-separated; maximum 1,000)', Array.from(selectedIds).join(','));
    const updateSelection = () => {
        account.closest('label').classList.toggle('hidden', mode.value === 'selected');
        olderThan.closest('label').classList.toggle('hidden', mode.value !== 'retention');
        ids.closest('label').classList.toggle('hidden', mode.value !== 'selected');
        account.disabled = mode.value === 'selected'; olderThan.disabled = mode.value !== 'retention'; ids.disabled = mode.value !== 'selected';
    };
    mode.addEventListener('change', updateSelection); updateSelection();
    const outcome = workspaceNode('p', '', 'mt-3 text-sm text-gray-300'); outcome.setAttribute('role', 'status');
    let pending = false;
    const submit = async event => {
        event.preventDefault();
        requirePermission('purge');
        if (pending || generation !== clientLifecycleGeneration || !form.isConnected) return;
        const selection = {mode: mode.value};
        if (!['trash', 'retention', 'selected'].includes(selection.mode)) { setStatus('Choose a purge selection.'); return; }
        if (selection.mode !== 'selected' && account.value !== '') {
            const accountId = Number(account.value);
            if (!allowedAccounts.some(item => item.id === accountId) || (isDelegatedClient() && clientCapabilities?.account_ids !== null && !clientCapabilities?.account_ids?.includes(accountId))) {
                setStatus('Choose one of your allowed accounts.'); return;
            }
            selection.account_id = accountId;
        }
        if (selection.mode === 'retention') {
            const date = olderThan.value.trim(), parsed = new Date(`${date}T00:00:00Z`);
            if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== date) { setStatus('Choose a valid UTC date.'); return; }
            if (parsed.getTime() > Date.now()) { setStatus('Choose a date that is not in the future.'); return; }
            selection.older_than = `${date}T00:00:00Z`;
        } else if (selection.mode === 'selected') {
            const raw = ids.value.trim();
            if (!/^[1-9]\d*(\s*,\s*[1-9]\d*)*$/.test(raw)) { setStatus('Use comma-separated positive message IDs.'); return; }
            selection.message_ids = [...new Set(raw.split(',').map(Number))];
            if (selection.message_ids.length > 1000 || selection.message_ids.some(id => !Number.isSafeInteger(id))) { setStatus('Choose at most 1,000 valid message IDs.'); return; }
        }
        pending = true; button.disabled = true; outcome.textContent = 'Preparing bounded purge preview…';
        try {
            const applied = await previewAndApplyPurge(selection);
            if (generation !== clientLifecycleGeneration || !form.isConnected) return;
            outcome.textContent = applied ? 'Purge completed.' : 'No deletion applied.';
        } catch (err) {
            if (generation === clientLifecycleGeneration && form.isConnected) { outcome.textContent = 'Purge failed: ' + err.message; setStatus(outcome.textContent); }
        } finally {
            pending = false;
            if (generation === clientLifecycleGeneration && form.isConnected) button.disabled = !hasPermission('purge');
        }
    };
    const button = workspaceButton('Preview and confirm permanent deletion', submit, 'purge'); button.id = 'wsPurgeSubmit';
    form.addEventListener('submit', submit); form.append(button, outcome); body.append(form);
}

function renderWorkspaceSearch(body) {
    requirePermission('read');
    const filters = currentWorkspaceQuery();
    const form = workspaceNode('form');
    workspaceField(form, 'wsAccounts', 'Accounts (comma-separated IDs; empty uses all)', (filters.account_ids || []).join(','));
    workspaceField(form, 'wsFolders', 'Folders (comma-separated; empty searches all)', (filters.folders || (!filters.all_folders && filters.folder ? [filters.folder] : [])).join(','));
    for (const [key, name] of [['search', 'Any metadata'], ['sender', 'Sender'], ['recipient', 'Recipient or Cc'], ['subject', 'Subject'], ['body', 'Message body']]) workspaceField(form, `ws_${key}`, name, filters[key]);
    const row = workspaceNode('div', null, 'grid grid-cols-2 gap-3');
    workspaceField(row, 'wsDateFrom', 'From date', filters.date_from, 'date'); workspaceField(row, 'wsDateTo', 'Through date', filters.date_to, 'date'); form.append(row);
    workspaceSelect(form, 'wsRead', 'Read status', [['', 'Any'], ['true', 'Read'], ['false', 'Unread']], filters.is_read);
    workspaceSelect(form, 'wsStar', 'Star status', [['', 'Any'], ['true', 'Starred'], ['false', 'Unstarred']], filters.is_flagged);
    workspaceSelect(form, 'wsAttachment', 'Attachment', [['', 'Any'], ['true', 'Has attachment'], ['false', 'No attachment']], filters.has_attachment);
    workspaceField(form, 'wsLabels', 'Required labels (comma-separated)', (filters.labels || []).join(','));
    const buttons = workspaceNode('div', null, 'flex flex-wrap gap-2');
    buttons.append(workspaceButton('Search', () => applyWorkspaceSearch()), workspaceButton('Save smart folder', () => { if (readWorkspaceSearch()) saveCurrentView(); }, 'write'), workspaceButton('Clear advanced filters', () => { resetWorkspaceQuery(); loadEmails(); closeWorkspacePanel(); }));
    if (hasPermission('write')) {
    const action = workspaceSelect(form, 'wsBatchAction', 'Organize all matching messages (maximum 1,000)', [['read','Mark read'],['unread','Mark unread'],['star','Star'],['unstar','Unstar'],['move','Move'],['label_add','Add label'],['label_remove','Remove label']]);
    workspaceField(form, 'wsBatchValue', 'Destination folder or label (when needed)');
    buttons.append(workspaceButton('Preview all matches', () => {
        if (!readWorkspaceSearch()) return;
        workspaceUseAllMatches = true;
        previewWorkspaceBulk(action.value, document.getElementById('wsBatchValue').value.trim() || null);
    }, 'write'));
    }
    form.addEventListener('submit', event => { event.preventDefault(); applyWorkspaceSearch(); });
    form.append(buttons); body.append(form);
}

function readWorkspaceSearch() {
    requirePermission('read');
    const value = id => document.getElementById(id).value.trim();
    const accountsRaw = value('wsAccounts');
    if (accountsRaw && !/^\d+(\s*,\s*\d+)*$/.test(accountsRaw)) { setStatus('Use comma-separated account IDs.'); return false; }
    const folders = value('wsFolders').split(/[\n,]/).map(s => s.trim()).filter(Boolean);
    const filters = { all_folders: !folders.length, sort: sortOrder };
    if (folders.length) filters.folders = folders;
    if (accountsRaw) filters.account_ids = accountsRaw.split(',').map(Number);
    for (const key of ['search','sender','recipient','subject','body']) if (value(`ws_${key}`)) filters[key] = value(`ws_${key}`);
    if (value('wsDateFrom')) filters.date_from = value('wsDateFrom');
    if (value('wsDateTo')) filters.date_to = value('wsDateTo');
    for (const [id, key] of [['wsRead','is_read'],['wsStar','is_flagged'],['wsAttachment','has_attachment']]) if (value(id)) filters[key] = value(id) === 'true';
    if (value('wsLabels')) filters.labels = value('wsLabels').split(',').map(s => s.trim()).filter(Boolean);
    workspaceFilters = filters; workspaceViewId = null; workspaceCursorPages = [null]; workspaceUseAllMatches = false;
    return true;
}

async function applyWorkspaceSearch() {
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    if (typeof outboundComposer !== 'undefined' && outboundComposer && !await closeComposer()) return;
    if (generation !== clientLifecycleGeneration) return;
    if (readWorkspaceSearch()) {
        if (typeof leaveOutboundNavigation === 'function') leaveOutboundNavigation();
        clearSelection(); loadEmails(); closeWorkspacePanel();
    }
}

async function loadSavedViews() {
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    try {
        const data = await api('/views');
        const list = document.getElementById('savedViewsList'); list.replaceChildren();
        for (const view of data.views || []) {
            const row = workspaceNode('div', null, 'flex items-center gap-1');
            const select = workspaceButton(view.name, async () => {
                requirePermission('read');
                const generation = clientLifecycleGeneration;
                if (typeof outboundComposer !== 'undefined' && outboundComposer && !await closeComposer()) return;
                if (generation !== clientLifecycleGeneration) return;
                if (typeof leaveOutboundNavigation === 'function') leaveOutboundNavigation();
                workspaceFilters = { ...view.filters }; workspaceViewId = view.id;
                workspaceUseAllMatches = false; sortOrder = view.filters.sort || 'date_desc';
                document.getElementById('sortSelect').value = sortOrder;
                clearSelection(); closeMobileSidebar(); loadEmails();
            });
            select.className = 'flex-1 text-left px-2 py-1 text-xs text-vault-300 truncate';
            const remove = workspaceButton('×', async () => {
                if (!confirm(`Delete smart folder "${view.name}"?`)) return;
                try { await api(`/views/${encodeURIComponent(view.id)}`, { method: 'DELETE' }); if (workspaceViewId === view.id) { resetWorkspaceQuery(); loadEmails(); } await loadSavedViews(); }
                catch (err) { setStatus('Smart folder error: ' + err.message); }
            }, 'write'); remove.setAttribute('aria-label', `Delete ${view.name}`); row.append(select, remove); list.append(row);
        }
    } catch (err) { if (generation === clientLifecycleGeneration) setStatus('Smart folders unavailable: ' + err.message); }
}

async function saveCurrentView() {
    requirePermission('write');
    const generation = clientLifecycleGeneration;
    const name = prompt('Name for this smart folder:'); if (!name?.trim()) return;
    try { await api('/views', { method: 'POST', body: JSON.stringify({ name: name.trim(), filters: currentWorkspaceQuery() }) }); await loadSavedViews(); setStatus('Smart folder saved.'); }
    catch (err) { if (generation === clientLifecycleGeneration) setStatus('Save failed: ' + err.message); }
}

function showWorkspaceNotice(message, result = null) {
    document.getElementById('workspaceNotice').classList.remove('hidden');
    document.getElementById('workspaceNoticeText').textContent = message;
    document.getElementById('workspaceUndoBtn').classList.toggle('hidden', !workspaceLastOperation || !hasPermission('write'));
    if (result) workspaceResult = result;
    setStatus(message);
}

async function renderWorkspaceResults(body) {
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    if (!workspaceResult) body.append(workspaceNode('p', 'No batch result yet.', 'text-gray-400'));
    else body.append(workspaceNode('pre', JSON.stringify(workspaceResult, null, 2), 'whitespace-pre-wrap break-words text-xs text-gray-300'));
    const preview = workspacePreview;
    if (preview && hasPermission('write')) body.append(workspaceButton('Apply this preview', () => applyWorkspaceBulk(preview), 'write'));
    if (workspaceLastOperation && hasPermission('write')) body.append(workspaceButton('Undo last batch', undoLastBulk, 'write'));
    try {
        const data = await api('/operations');
        body.append(workspaceNode('h3', 'Saved operation history', 'mt-4 mb-2 text-gray-200'));
        for (const operation of data.operations || []) {
            const row = workspaceNode('div', null, 'py-2 border-t border-gray-800 text-xs text-gray-400');
            row.append(workspaceNode('p', `${operation.created_at} · ${operation.result?.changed || 0} changed · ${operation.undone_at ? 'Undo already requested' : 'Undo available'}`));
            row.append(workspaceButton('Details', () => { workspaceResult = operation.result; showWorkspacePanel('results'); }));
            if (!operation.undone_at && hasPermission('write')) row.append(workspaceButton('Undo', () => { workspaceLastOperation = operation.operation_id; undoLastBulk(); }, 'write'));
            body.append(row);
        }
    } catch (err) { if (generation === clientLifecycleGeneration) body.append(workspaceNode('p', 'Operation history unavailable: ' + err.message, 'text-red-300')); }
}

async function renderWorkspaceSync(body, configuration = false) {
    if (configuration) requirePermission('manage_sync');
    body.replaceChildren();
    const generation = clientLifecycleGeneration;
    const settingsSession = typeof settingsState === 'undefined' ? null : settingsState;
    const renderToken = {};
    body._syncSettingsRender = renderToken;
    const current = () => generation === clientLifecycleGeneration && body.isConnected
        && body._syncSettingsRender === renderToken && (!configuration || !settingsSession || settingsSession === settingsState);
    const rerender = () => current() ? (configuration ? renderWorkspaceSync(body,true) : showWorkspacePanel('sync')) : undefined;
    let saving = false;
    const saveConfiguration = async (action,message) => {
        if (!current() || saving) return;
        requirePermission('manage_sync'); saving = true;
        const controls = [...body.querySelectorAll('input,select,button')].map(node => [node,node.disabled]);
        controls.forEach(([node]) => { node.disabled = true; });
        if (settingsSession) settingsSession.busy = true;
        try {
            await action();
            if (!current()) return;
            if (typeof settingsSaved === 'function') settingsSaved('accounts');
            setStatus(message); await rerender();
        } catch (err) { if (current() && !isAbortError(err)) setStatus('Schedule error: ' + err.message); }
        finally {
            saving = false;
            if (settingsSession) settingsSession.busy = false;
            if (current()) controls.forEach(([node,disabled]) => { node.disabled = disabled; });
        }
    };
    try {
        if (!['read', 'sync', 'manage_sync'].some(hasPermission)) requirePermission('sync');
        const [schedule, history, managed] = await Promise.all([
            configuration && !isDelegatedClient() ? api('/autosync') : Promise.resolve({}),
            !configuration && hasPermission('read') ? api('/jobs') : Promise.resolve({jobs: []}),
            configuration && hasPermission('manage_sync') ? api('/sync/schedules') : Promise.resolve({schedules: []}),
        ]);
        if (!current()) return;
        workspaceJobs = history.jobs || [];
        const settings = schedule.settings || schedule;
        // Import selection is independent of schedule administration. A scoped
        // bootstrap supplies IDs/names even when the caller cannot read mail.
        const scope = workspaceField(body, 'wsSyncAccounts', 'Account IDs (comma-separated; empty uses your allowed accounts)', (settings.account_ids || []).join(','));
        const folders = workspaceField(body, 'wsSyncFolders', 'Selected remote folders (comma-separated; empty uses account settings)', (settings.folders || []).join(','));
        const selectedScope = () => {
            const raw = scope.value.trim();
            if (raw && !/^\d+(\s*,\s*\d+)*$/.test(raw)) throw new Error('Use comma-separated account IDs.');
            const ids = raw ? raw.split(',').map(Number) : accounts.map(account => Number(account.id));
            if (ids.some(id => !accounts.some(account => Number(account.id) === id))) throw new Error('Select existing allowed accounts.');
            return ids;
        };
        const selectedFolders = () => folders.value.split(',').map(value => value.trim()).filter(Boolean);
        if (!configuration && hasPermission('sync')) body.append(workspaceButton('Sync selected folders now', async () => {
            try {
                requirePermission('sync');
                const selected = selectedFolders();
                workspaceActiveJob = await api('/jobs', { method: 'POST', body: JSON.stringify({ account_ids: selectedScope(), folders: selected.length ? selected : null }) });
                pollSync(); await rerender();
            } catch (err) { setStatus('Sync error: ' + err.message); }
        }, 'sync'));
        if (configuration && hasPermission('manage_sync')) {
        const enabled = workspaceSelect(body, 'wsAutosync', 'Automatic sync', [['false','Off'], ...(hasPermission('sync') ? [['true','On while an owner session is available']] : [])], settings.enabled || false);
        const interval = workspaceField(body, 'wsInterval', 'Interval (seconds, minimum 30)', settings.interval_seconds || 300, 'number'); interval.min = '30';
        if (!isDelegatedClient()) {
        body.append(workspaceNode('p', `Next run: ${schedule.paused ? 'Paused' : schedule.next_run_at || 'Waiting'} · Last result: ${schedule.last_job?.status || 'No result'}`, 'text-xs text-gray-400 mb-3'));
        body.append(workspaceButton('Save schedule', () => saveConfiguration(() => {
            requireOwner();
            const selected = selectedFolders();
            return api('/autosync', { method: 'PUT', body: JSON.stringify({ enabled: enabled.value === 'true', interval_seconds: Number(interval.value), account_ids: scope.value.trim() ? selectedScope() : null, folders: selected.length ? selected : null }) });
        },'Schedule saved.')));
        }
        let managedId = null;
        const managedTitle = workspaceNode('h3', 'Account schedules', 'mt-4 mb-2 text-white'); body.append(managedTitle);
        body.append(workspaceNode('p', 'Approved schedules continue after sign-out while this host is running and service access is available. Delegated schedules also recheck their issuer grants and accounts before each run.', 'text-xs text-gray-400'));
        body.append(workspaceButton('Save account schedule', () => saveConfiguration(() => {
            requirePermission('manage_sync');
            if (enabled.value === 'true') requirePermission('sync');
            const selected = selectedFolders();
            const data = { enabled: enabled.value === 'true', interval_seconds: Number(interval.value), account_ids: selectedScope(), folders: selected.length ? selected : null };
            return api(managedId ? `/sync/schedules/${encodeURIComponent(managedId)}` : '/sync/schedules', { method: managedId ? 'PUT' : 'POST', body: JSON.stringify(data) });
        },'Account schedule saved.'),'manage_sync'));
        for (const item of managed.schedules || []) {
            const row = workspaceNode('div', null, 'border-t border-gray-800 py-2 text-xs');
            row.append(workspaceNode('p', `Accounts ${item.account_ids.join(', ')} · ${item.interval_seconds}s · ${item.paused ? item.pause_reason : 'Scheduled'} · issuer ${item.issuer.type}`, 'text-gray-300'));
            row.append(workspaceButton('Edit', () => { if (!current() || saving) return; managedId = item.id; enabled.value = String(item.enabled && hasPermission('sync')); interval.value = item.interval_seconds; scope.value = item.account_ids.join(','); folders.value = (item.folders || []).join(','); managedTitle.textContent = 'Editing account schedule'; }, 'manage_sync'));
            row.append(workspaceButton('Delete', async () => { if (!current() || saving) return; try { await api(`/sync/schedules/${encodeURIComponent(item.id)}`, { method: 'DELETE' }); if (current()) row.remove(); } catch (err) { if (current() && !isAbortError(err)) setStatus('Schedule error: ' + err.message); } }, 'manage_sync'));
            body.append(row);
        }
        }
        if (!configuration && hasPermission('read')) {
        body.append(workspaceNode('h3', 'History', 'mt-4 mb-2 text-white'));
        for (const job of workspaceJobs) {
            const row = workspaceNode('div', null, 'border-t border-gray-800 py-2 text-xs');
            row.append(workspaceNode('p', `${job.state || job.status} · ${job.created_at || job.started_at || ''}`, 'text-gray-200'));
            if (job.result) row.append(workspaceNode('p', `${countSyncDownloads(job.result)} new message(s)`, 'text-vault-300'));
            for (const warning of job.warnings || []) row.append(workspaceNode('p', warning.warning || warning.error || warning.warning_code || JSON.stringify(warning), 'text-yellow-400'));
            const pre = workspaceNode('details'); pre.append(workspaceNode('summary', 'Details'), workspaceNode('pre', JSON.stringify(job, null, 2), 'whitespace-pre-wrap break-words text-gray-400')); row.append(pre);
            const running = ['queued','running','stopping'].includes(job.state || job.status);
            if (hasPermission('sync')) row.append(workspaceButton(running ? 'Stop' : 'Retry', () => running ? stopWorkspaceJob(job.id) : retryWorkspaceJob(job.id), 'sync'));
            body.append(row);
        }
        }
    } catch (err) { if (current()) body.append(workspaceNode('p', 'Sync workspace unavailable: ' + err.message, 'text-red-300')); }
}

async function renderWorkspaceRemote(body) {
    requirePermission('remote_write');
    body.append(workspaceNode('p', 'Provider changes require the account owner opt-in. Preview binds each message to its imported mailbox identity and UID. Local copies remain in the vault.', 'text-sm text-gray-300'));
    const ids = workspaceField(body, 'wsRemoteIds', 'Selected message IDs (maximum 100)', Array.from(selectedIds).join(','));
    const operation = workspaceSelect(body, 'wsRemoteOperation', 'Provider operation', [['seen', 'Set read flag'], ['flagged', 'Set starred flag'], ['move', 'Move to provider mailbox'], ['delete', 'Delete selected provider messages']], 'seen');
    const value = workspaceSelect(body, 'wsRemoteValue', 'Flag value', [['true', 'On'], ['false', 'Off']], 'true');
    const destination = workspaceField(body, 'wsRemoteDestination', 'Move destination mailbox', '');
    const results = workspaceNode('div', null, 'mt-3');
    const render = action => {
        results.replaceChildren();
        results.append(workspaceNode('p', `${action.status} · ${action.items.length} message(s)`, 'text-gray-200'));
        for (const item of action.items) {
            results.append(workspaceNode('p', `Message ${item.message_id} · account ${item.account_id} · ${item.mailbox} / ${item.uid} · ${item.outcome}${item.error ? ' · ' + item.error.message : ''}`, 'text-xs text-gray-400 py-1'));
        }
        if (action.status === 'preview') {
            results.append(workspaceButton('Apply this provider preview', async () => {
                try { render(await api('/remote-actions/apply', { method: 'POST', body: JSON.stringify({ preview_id: action.id }) })); }
                catch (err) { setStatus('Provider action error: ' + err.message); }
            }, 'remote_write'));
        } else if (['partial', 'failed', 'unknown'].includes(action.status)) {
            results.append(workspaceButton('Reconcile provider outcome', async () => {
                try { render(await api(`/remote-actions/${encodeURIComponent(action.id)}/reconcile`, { method: 'POST' })); }
                catch (err) { setStatus('Provider reconciliation error: ' + err.message); }
            }, 'remote_write'));
            results.append(workspaceButton('Retry safe remaining items', async () => {
                try { render(await api(`/remote-actions/${encodeURIComponent(action.id)}/retry`, { method: 'POST' })); }
                catch (err) { setStatus('Provider retry error: ' + err.message); }
            }, 'remote_write'));
        }
    };
    body.append(workspaceButton('Preview provider changes', async () => {
        try {
            const rawIds = ids.value.trim();
            if (!/^\d+(\s*,\s*\d+)*$/.test(rawIds)) throw new Error('Select messages or enter comma-separated message IDs.');
            const data = { message_ids: rawIds.split(',').map(Number), operation: operation.value };
            if (['seen', 'flagged'].includes(operation.value)) data.value = value.value === 'true';
            if (operation.value === 'move') data.destination = destination.value.trim();
            render(await api('/remote-actions/preview', { method: 'POST', body: JSON.stringify(data) }));
        } catch (err) { setStatus('Provider preview error: ' + err.message); }
    }, 'remote_write'));
    body.append(results);
    try {
        const history = await api('/remote-actions');
        if (!body.contains(results)) return;
        body.append(workspaceNode('h3', 'Recent provider outcomes', 'mt-4 mb-2 text-white'));
        for (const action of history.actions || []) {
            const row = workspaceNode('div', null, 'border-t border-gray-800 py-2 text-xs');
            row.append(workspaceNode('p', `${action.operation} · ${action.status} · ${action.created_at} · ${action.items.length} message(s)`, 'text-gray-300'));
            row.append(workspaceButton('Open saved outcome', () => render(action))); body.append(row);
        }
    } catch (err) { if (!isAbortError(err)) setStatus('Provider history unavailable: ' + err.message); }
}

function renderWorkspaceJobControls(job) {
    if (!job) return;
    workspaceActiveJob = job;
    const running = ['queued','running','stopping'].includes(job.state || job.status);
    document.getElementById('stopSyncBtn').classList.toggle('hidden', !running || !hasPermission('sync'));
    document.getElementById('stopSyncBtn').disabled = (job.state || job.status) === 'stopping';
    document.getElementById('retrySyncBtn').classList.toggle('hidden', running || !hasPermission('sync'));
}

async function stopWorkspaceJob(id = workspaceActiveJob?.id) {
    requirePermission('sync');
    const generation = clientLifecycleGeneration;
    if (!id) return;
    try { renderWorkspaceJobControls(await api(`/jobs/${encodeURIComponent(id)}/stop`, { method: 'POST' })); setStatus('Stopping after the current message is safely stored.'); pollSync(); }
    catch (err) { if (generation === clientLifecycleGeneration) setStatus('Stop failed: ' + err.message); }
}

async function retryWorkspaceJob(id = workspaceActiveJob?.id) {
    requirePermission('sync');
    const generation = clientLifecycleGeneration;
    if (!id) return;
    try { renderWorkspaceJobControls(await api(`/jobs/${encodeURIComponent(id)}/retry`, { method: 'POST' })); setStatus('Retry started.'); pollSync(); }
    catch (err) { if (generation === clientLifecycleGeneration) setStatus('Retry failed: ' + err.message); }
}

async function refreshWorkspaceActivity() {
    if (!hasPermission('read')) return;
    if (workspaceRefreshActive) return;
    workspaceRefreshActive = true;
    const generation = clientLifecycleGeneration;
    try {
        const initializing = !workspaceEventCursor;
        let data = await api('/events' + (workspaceEventCursor ? `?cursor=${encodeURIComponent(workspaceEventCursor)}&limit=1000` : '?limit=1000'));
        // Retained history is bounded to 10,000 events. Anchor the first poll
        // at its end so historical imports cannot masquerade as new arrivals.
        if (initializing) {
            for (let page = 0; page < 10 && data.events?.length === 1000; page++) {
                data = await api(`/events?cursor=${encodeURIComponent(data.next_cursor)}&limit=1000`);
            }
        }
        if (generation !== clientLifecycleGeneration) return;
        const imported = (data.events || []).filter(event => ['message.imported','message_imported','import','message.created'].includes(event.kind));
        if (!initializing && imported.length) showWorkspaceNotice(`${imported.length} new message(s). Refresh to view.`);
        workspaceEventCursor = data.next_cursor;
        if (data.resync_required) { loadEmails(); loadFolders(); loadLabels(); }
    } catch (err) { if (generation === clientLifecycleGeneration) setStatus('Change feed unavailable: ' + err.message); }
    finally { if (generation === clientLifecycleGeneration) workspaceRefreshActive = false; }
}

async function previewExistingRules() {
    requirePermission('read');
    const generation = clientLifecycleGeneration;
    const navigation = captureWorkspaceNavigation();
    const sequence = ++workspacePreviewRequestSequence;
    const settings = typeof settingsState === 'undefined' ? null : settingsState;
    try {
        const request = { selector: currentWorkspaceQuery() };
        const result = await api('/rules/preview', { method: 'POST', body: JSON.stringify(request) });
        if (!workspaceNavigationCurrent(navigation) || sequence !== workspacePreviewRequestSequence) return;
        workspacePreview = null; workspaceResult = result; workspaceResultVersion++;
        const body = await showWorkspacePanel('results');
        const current = () => generation === clientLifecycleGeneration && body?.isConnected
            && body === document.getElementById('workspacePanelBody') && workspaceCurrentTab === 'results'
            && (!settings || (settingsCurrent(settings) && settings.tab === 'workspace'));
        if (!current()) return;
        if (hasPermission('write')) body.append(workspaceButton('Apply rules to this preview', async () => {
            if (!current()) return;
            workspacePreviewRequestSequence++;
            try {
                const applied = await api('/rules/apply-existing', { method: 'POST', body: JSON.stringify({ ...request, message_ids: result.message_ids, selector: result.message_ids ? null : request.selector }) });
                if (generation !== clientLifecycleGeneration) return;
                workspaceResult = applied; workspaceLastOperation = applied.operation_id || null; workspaceResultVersion++;
                showWorkspaceNotice('Rules applied. Review item results.', applied);
                if (current()) await showWorkspacePanel('results');
                loadEmails(); loadFolders(); loadLabels();
            } catch (err) { setStatus('Rule apply failed: ' + err.message); }
        }, 'write'));
    } catch (err) { if (generation === clientLifecycleGeneration) setStatus('Rule preview failed: ' + err.message); }
}

function resetWorkspaceUi() {
    workspacePreviewRequestSequence++; workspaceResultVersion++;
    workspaceRefreshActive = false;
    resetWorkspaceQuery(); workspaceActiveJob = null; workspaceJobs = [];
    workspaceLastOperation = null; workspaceResult = null; workspacePreview = null; workspaceEventCursor = null;
    document.getElementById('workspaceNotice').classList.add('hidden');
    document.getElementById('stopSyncBtn').classList.add('hidden');
    document.getElementById('retrySyncBtn').classList.add('hidden');
    const panel = document.getElementById('workspaceModal'); if (panel) panel.classList.add('hidden');
    document.getElementById('savedViewsList').replaceChildren();
}
