// Authenticated SMTP test sources use ordinary account-scoped mail reading.
// Listener administration and generated credentials are available only to owners.
let captureSettingsState = null;
let captureRelayPreviewState = null;
const captureRelayTargets = new Map();
const CAPTURE_DEFAULTS = Object.freeze({name:'',host:'127.0.0.1',port:1025,enabled:false,allow_network:false,max_message_bytes:10485760,max_messages:500,max_bytes:104857600,retention_hours:168});

function captureSettingsCurrent(state) {
    return Boolean(state && state === captureSettingsState && state.generation === clientLifecycleGeneration
        && (state.accountSettings ? accountSettingsIsCurrent(state.accountSettings) : state.settings === settingsState && settingsCurrent(state.settings)) && state.panel.isConnected);
}
function clearCaptureCredential(state = captureSettingsState) {
    if (!state) return;
    if (state.password) state.password.value = '';
    state.credential?.classList.add('hidden');
}
function resetCaptureSettings() {
    const state = captureSettingsState; captureSettingsState = null;
    if (!state) return;
    state.abort.abort(); clearCaptureCredential(state); state.panel.replaceChildren();
    state.items = []; state.selected = null;
}
function capturePublicMailbox(result) {
    const {password, ...mailbox} = result.mailbox || result;
    return mailbox;
}
function captureRelayReason(reason) {
    const messages = {
        relay_disabled:'Relay is disabled. Enable it in this account’s Relay settings before releasing mail.',
        capture_disabled:'Receiving is disabled for this test account. Enable receiving before relaying mail.',
        no_allowed_recipients:'No delivery targets match the recipient rules. Review the allowed addresses in this account’s Relay settings.',
        invalid_envelope_recipient:'A delivery address is invalid. Review the captured recipients and relay destinations.',
        relay_loop:'This message was already relayed. It is held to prevent a forwarding loop.',
        message_too_large:'This message exceeds the outgoing message size limit.',
        authority_changed:'Delivery access changed. Review the sender and relay settings before trying again.',
        relay_enqueue_failed:'The message could not be queued. Review the relay settings and retry the delivery preview.',
        manual_release_required:'Automatic forwarding is off. Preview this message to release it manually.',
        owner_authorization_missing:'The owner must save the relay policy before automatic forwarding can run.',
    };
    return reason ? messages[reason] || 'Review this account’s Relay settings and the delivery result in Outbox.' : '';
}
function captureRelayStatus(status) {
    return ({held:'Held',suppressed:'Held',queued:'Queued',preparing:'Preparing',sending:'Sending',accepted:'Sent',delivered:'Sent',failed:'Failed',delivery_unknown:'Delivery uncertain',cancelled:'Cancelled',canceled:'Cancelled',paused:'Waiting for review'})[status] || 'Recorded';
}
function captureRelayError(error) {
    const reason = error?.message?.match(/Capture relay is blocked: ([a-z_]+)/)?.[1];
    if (reason) return captureRelayReason(reason);
    if (error?.message) return /^[a-z_]+$/.test(error.message) ? captureRelayReason(error.message) : error.message;
    return captureRelayReason(error?.code) || 'Relay delivery is unavailable.';
}
function captureMarkDirty(state) {
    if (captureSettingsCurrent(state)) { state.dirty = true; if (state.accountSettings) state.accountSettings.dirty.imap = true; else state.settings.dirty.add('capture'); }
}
function captureForgetEdits(state) {
    state.dirty = false; if (state.accountSettings) accountSettingsSaved(state.accountSettings, 'imap'); else settingsSaved('capture');
}
function captureCanReplace(state) {
    return !state.busy && (!state.dirty || confirm('Discard unsaved SMTP test mail settings?'));
}
function captureSetStatus(state, text) {
    if (captureSettingsCurrent(state)) state.status.textContent = text;
}
function captureSelectMailbox(state, id = null, force = false) {
    if (!captureSettingsCurrent(state)) return false;
    if (!force && !captureCanReplace(state)) { state.picker.value = state.selected?.id == null ? '' : String(state.selected.id); return false; }
    const selected = id == null ? null : state.items.find(item => Number(item.id) === Number(id));
    if (id != null && !selected) return false;
    state.selected = selected; clearCaptureCredential(state); captureForgetEdits(state);
    state.picker.value = selected ? String(selected.id) : '';
    const values = {...CAPTURE_DEFAULTS,...selected};
    for (const [key, field] of Object.entries(state.fields)) {
        if (field.type === 'checkbox') field.checked = Boolean(values[key]); else field.value = values[key];
    }
    state.savedActions.classList.toggle('hidden',!selected);
    state.save.textContent = selected ? 'Save test mailbox' : 'Create test mailbox';
    state.toggle.textContent = selected?.enabled ? 'Disable listener' : 'Enable listener';
    state.run.value = ''; state.events.replaceChildren();
    captureRenderStatus(state);
    return true;
}
function captureRenderStatus(state) {
    const box = state.selected;
    state.listener.textContent = box ? `${box.status?.state || 'unknown'}${box.status?.message ? ': ' + box.status.message : ''}` : 'New test accounts are disabled and bound to this computer by default.';
    state.connection.textContent = box ? `SMTP host: ${box.host} · port: ${box.port} · username: ${box.username || 'capture-' + box.id} · authentication required` : '';
    if (box) state.toggle.textContent = box.enabled ? 'Disable listener' : 'Enable listener';
}
function captureRefreshPicker(state) {
    state.picker.replaceChildren();
    const empty = workspaceNode('option','New test mailbox'); empty.value = ''; state.picker.append(empty);
    for (const box of state.items) { const option = workspaceNode('option',box.name); option.value = String(box.id); state.picker.append(option); }
    state.picker.value = state.selected ? String(state.selected.id) : '';
}
async function captureOperation(state, action) {
    requireOwner();
    if (!captureSettingsCurrent(state) || (state.accountSettings ? state.accountSettings.tab !== 'imap' : state.settings.tab !== 'capture') || state.busy || state.accountSettings?.busy) return;
    if (state.loading) { captureSetStatus(state,'Wait for the test mailboxes to load.'); return; }
    if (state.loadFailed) { captureSetStatus(state,'Reload receiving settings before changing this account.'); return; }
    state.busy = true; if (state.accountSettings) accountSettingsBusy(state.accountSettings, true); else state.settings.busy = true;
    const disabled = [...state.panel.querySelectorAll('input,select,button')].map(node => [node,node.disabled]);
    disabled.forEach(([node]) => { node.disabled = true; });
    try { await action(); }
    catch (error) { if (!isAbortError(error)) captureSetStatus(state,'SMTP test mail: ' + error.message); }
    finally {
        state.busy = false;
        if (state.accountSettings) accountSettingsBusy(state.accountSettings, false);
        if (captureSettingsCurrent(state)) { if (!state.accountSettings) state.settings.busy = false; disabled.forEach(([node,value]) => { node.disabled = value; }); }
    }
}
async function captureRefresh(state, initial = false) {
    const request = state.refreshRequest = (state.refreshRequest || 0) + 1;
    const result = await api('/capture/mailboxes',{signal:state.abort.signal});
    if (!captureSettingsCurrent(state) || request !== state.refreshRequest) return;
    state.items = (result.items || []).map(capturePublicMailbox);
    if (initial) {
        captureRefreshPicker(state);
        if (!captureSelectMailbox(state,state.accountSettings ? state.requestedId : state.requestedId ?? state.items[0]?.id ?? null,true)) throw new Error('The selected SMTP test account is unavailable. Close this editor and refresh Accounts.');
        captureSetStatus(state,'');
    }
    else {
        const selected = state.items.find(item => Number(item.id) === Number(state.selected?.id));
        // Refreshing runtime state must not acknowledge another editor's config revision.
        if (selected) { state.selected = state.dirty ? {...state.selected,status:selected.status} : selected; captureRenderStatus(state); }
        captureRefreshPicker(state);
        captureSetStatus(state,'Listener status refreshed. Unsaved form values are kept.');
    }
}
function captureReadConfig(state) {
    const config = {};
    for (const [key,field] of Object.entries(state.fields)) {
        if (field.type === 'checkbox') config[key] = field.checked;
        else if (field.type === 'number') {
            const value = Number(field.value);
            if (!Number.isSafeInteger(value) || value < Number(field.min || 1) || (field.max && value > Number(field.max))) throw new Error('Enter a valid ' + field.dataset.caption + '.');
            config[key] = value;
        } else config[key] = field.value.trim();
    }
    if (!config.name || !config.host) throw new Error('Enter a project or environment name and a bind host.');
    if (state.selected?.revision != null) config.revision = state.selected.revision;
    return config;
}
function captureSavedConfig(box) {
    const config = Object.fromEntries(Object.keys(CAPTURE_DEFAULTS).map(key => [key,box[key] ?? CAPTURE_DEFAULTS[key]]));
    if (box.revision != null) config.revision = box.revision;
    return config;
}
function captureAcceptMailbox(state, result, showPassword = false) {
    const box = capturePublicMailbox(result), index = state.items.findIndex(item => Number(item.id) === Number(box.id));
    const password = showPassword ? result.password : Number(state.selected?.id) === Number(box.id) ? state.password.value : '';
    if (index < 0) state.items.push(box); else state.items[index] = box;
    captureRefreshPicker(state); captureSelectMailbox(state,box.id,true);
    if (typeof password === 'string' && password) { state.password.value = password; state.credential.classList.remove('hidden'); }
}
async function captureSave(state) {
    return captureOperation(state,async () => {
        const config = captureReadConfig(state), id = state.selected?.id;
        const result = await api('/capture/mailboxes' + (id == null ? '' : '/' + id),{method:id == null ? 'POST' : 'PUT',body:JSON.stringify(config),signal:state.abort.signal});
        if (!captureSettingsCurrent(state)) return;
        captureAcceptMailbox(state,result,id == null);
        captureSetStatus(state,id == null ? 'Test mailbox created. Copy the password now; it is shown once.' : 'Test mailbox saved.');
        if (state.onSaved) await state.onSaved(state.selected); else await loadAccounts();
    });
}
function captureConnectionSettings(box, password = '') {
    return {host:['0.0.0.0','::','[::]'].includes(box.host) ? 'YOUR_SERVER_HOST' : box.host,port:box.port,username:box.username || 'capture-' + box.id,password:password || 'PASTE_GENERATED_PASSWORD',starttls:box.allow_network ? 'required' : 'when advertised',run_header:'X-Ogygia-Test-Run'};
}
function capturePythonSnippet(box, password = '') {
    const config = captureConnectionSettings(box,password);
    const secret = password ? JSON.stringify(password) : 'getpass.getpass("SMTP password: ")';
    return `import smtplib, ssl${password ? '' : ', getpass'}\nfrom email.message import EmailMessage\n\nmessage = EmailMessage()\nmessage['From'] = 'sender@example.test'\nmessage['To'] = 'to@example.test'\nmessage['Subject'] = 'SMTP capture test'\nmessage['X-Ogygia-Test-Run'] = 'replace-with-unique-run-id'\nmessage.set_content('Captured locally by Ogygia.')\n\nwith smtplib.SMTP(${JSON.stringify(config.host)}, ${Number(config.port)}, timeout=15) as smtp:\n    smtp.ehlo()\n${box.allow_network ? "    smtp.starttls(context=ssl.create_default_context())\n    smtp.ehlo()\n" : "    if smtp.has_extn('starttls'):\n        smtp.starttls(context=ssl.create_default_context())\n        smtp.ehlo()\n"}    smtp.login(${JSON.stringify(config.username)}, ${secret})\n    smtp.send_message(message, to_addrs=['to@example.test', 'bcc@example.test'])\n`;
}
async function captureCopy(state, snippet = false) {
    if (!captureSettingsCurrent(state) || !state.selected) return;
    try {
        const content = snippet ? capturePythonSnippet(state.selected,state.password.value) : JSON.stringify(captureConnectionSettings(state.selected,state.password.value),null,2);
        if (!navigator.clipboard?.writeText) throw new Error('Clipboard access is unavailable. Select and copy the connection text and one-time password manually.');
        await navigator.clipboard.writeText(content);
        captureSetStatus(state,'Copied ' + (snippet ? 'Python sender example' : 'SMTP connection settings') + (state.password.value ? ' including the one-time password. Keep it private.' : snippet ? '. Python will prompt for the SMTP password you saved.' : '. Replace PASTE_GENERATED_PASSWORD with the password you saved.'));
    } catch (error) { captureSetStatus(state,error.message); }
}
async function captureOpenMessages(state) {
    requirePermission('read');
    const box = state.selected, generation = clientLifecycleGeneration;
    if (!box || !captureSettingsCurrent(state)) return false;
    if (state.accountSettings && !closeAccountSettings()) return false;
    if (!closeSettings()) return false;
    const navigation = ++outboundNavigationSeq;
    await loadAccounts();
    if (generation !== clientLifecycleGeneration || navigation !== outboundNavigationSeq || settingsState) return false;
    leaveOutboundNavigation(); resetWorkspaceQuery();
    filterAccountId = Number(box.account_id || box.id); currentFolder = 'INBOX'; currentLabel = null;
    parsedSearch = {}; searchTerm = ''; searchAllFolders = false; currentPage = 0; selectedIds.clear(); selectionActive = false;
    const search = document.getElementById('searchInput'); if (search) search.value = '';
    const folder = document.getElementById('currentFolderMobile'); if (folder) folder.textContent = 'INBOX';
    renderAccountFilter(); closeReader();
    const mailNavigation = outboundNavigationSeq;
    await Promise.all([loadEmails(),loadFolders(),loadLabels()]);
    return generation === clientLifecycleGeneration && mailNavigation === outboundNavigationSeq && !settingsState;
}
async function showCaptureMailbox(id) {
    requireOwner();
    return openAccountSettings(id == null ? null : Number(id), {kind:'smtp_capture'});
}
async function renderCaptureAccountNavigation(settings, panel) {
    requireOwner();
    panel.replaceChildren(workspaceNode('h3','SMTP test accounts','font-semibold mb-2'),workspaceNode('p','Receive and send connections are managed together in Accounts. Choose an SMTP test account or create one there.','text-sm text-gray-400 mb-3'));
    panel.append(workspaceButton('Create SMTP test account',() => openAccountSettings(null,{kind:'smtp_capture'}).catch(outboundFail)));
    const loading = workspaceNode('p','Loading accounts…','text-sm my-3'); panel.append(loading);
    try {
        await loadAccounts();
        if (!settingsCurrent(settings) || settings.tab !== 'capture') return;
        loading.remove();
        for (const account of accounts.filter(isCaptureAccount)) panel.append(workspaceButton(account.name || 'SMTP test account',() => openAccountSettings(account.id).catch(outboundFail)));
    } catch (error) { if (settingsCurrent(settings) && !isAbortError(error)) loading.textContent = 'Accounts unavailable: ' + error.message; }
}
function captureRenderEvents(state, items) {
    state.events.replaceChildren();
    state.events.append(workspaceNode('p',items.length ? `${items.length} captured message(s). Open this source to inspect MIME, attachments and HTML.` : 'No captured messages match this run.','text-xs text-gray-400 mt-3'));
    for (const event of items) {
        const item = workspaceNode('div',null,'border border-gray-700 rounded p-2 mt-2 text-xs');
        item.append(workspaceNode('p',`Run: ${event.run_id || '(none)'} · envelope from: ${event.mail_from || '<>'} · recipients: ${(event.rcpt_to || []).join(', ')}`,'break-all'));
        item.append(workspaceButton('Read captured message',async () => {
            const emailId = Number(event.email_id), generation = clientLifecycleGeneration;
            if (!Number.isSafeInteger(emailId) || emailId <= 0) return;
            const opened = await captureOpenMessages(state);
            if (opened && generation === clientLifecycleGeneration && !settingsState) await openEmail(emailId);
        }));
        state.events.append(item);
    }
}
async function renderCaptureSettings(panel, context = {}) {
    requireOwner();
    if (captureSettingsCurrent(captureSettingsState)) return captureSettingsState.loading;
    const state = {panel,settings:settingsState,accountSettings:context.accountSettings,onSaved:context.onSaved,requestedId:context.accountId ?? null,generation:clientLifecycleGeneration,items:[],selected:null,fields:{},dirty:false,busy:false,abort:new AbortController()};
    captureSettingsState = state; panel.replaceChildren(); panel.classList.add('p-3');
    panel.append(workspaceNode('h3','SMTP test mail','font-semibold mb-2'));
    panel.append(workspaceNode('p','Receive application mail in this SMTP test account. Projects can share the same host and port: the SMTP username and password select the project mailbox. New projects use 127.0.0.1:1025; existing ports are kept. Sending uses a separate outgoing SMTP connection in Send (SMTP).','text-sm text-gray-400 mb-3'));
    state.picker = workspaceSelect(panel,'captureMailbox','Project / environment',[]);
    state.picker.onchange = () => captureSelectMailbox(state,state.picker.value ? Number(state.picker.value) : null);
    if (state.accountSettings) state.picker.parentElement.classList.add('hidden');
    const form = workspaceNode('form'); form.id = 'captureForm';
    const fields = [['name','Project / environment name','text'],['host','Bind host','text'],['port','SMTP port','number'],['max_message_bytes','Maximum message bytes','number'],['max_messages','Maximum retained messages','number'],['max_bytes','Maximum retained bytes','number'],['retention_hours','Retention hours','number']];
    for (const [key,title,type] of fields) {
        const input = workspaceField(form,'capture-' + key,title,CAPTURE_DEFAULTS[key],type); input.required = true; input.dataset.caption = title.toLowerCase();
        if (key === 'name') input.maxLength = 100;
        if (type === 'number') { input.min = '1'; input.step = '1'; if (key === 'port') input.max = '65535'; }
        input.oninput = () => captureMarkDirty(state); state.fields[key] = input;
    }
    for (const [key,title] of [['enabled','Enable receiving for this test account'],['allow_network','Allow network binding (requires server TLS certificate and key)']]) {
        const label = workspaceNode('label',null,'block text-sm my-3'); const input = workspaceNode('input'); input.type = 'checkbox'; input.id = 'capture-' + key; input.className = 'mr-2'; input.onchange = () => captureMarkDirty(state); state.fields[key] = input;
        label.append(input,document.createTextNode(title)); form.append(label);
    }
    form.append(workspaceNode('p','127.0.0.1 accepts connections only from this computer. A network bind requires explicit opt-in and deployment TLS configuration. On a remote vault, loopback belongs to the server. Limits reject new mail when full; retention removes expired test messages.','text-xs text-gray-400 mb-3'));
    // Form submission owns saving, including keyboard submission.
    form.onsubmit = event => { event.preventDefault(); return captureSave(state); };
    state.save = workspaceNode('button','Create test mailbox','px-3 py-1.5 rounded bg-vault-700 text-sm'); state.save.type = 'submit'; state.save.id = 'captureSave'; form.append(state.save);
    state.listener = workspaceNode('p',null,'text-sm my-3'); state.listener.id = 'captureListenerStatus'; state.listener.setAttribute('role','status');
    state.connection = workspaceNode('p',null,'text-xs break-all text-gray-300 my-2');
    state.status = workspaceNode('p',null,'text-sm text-gray-300 my-3'); state.status.id = 'captureStatus'; state.status.setAttribute('role','status'); state.status.setAttribute('aria-live','polite');
    state.credential = workspaceNode('div',null,'hidden border border-amber-700 rounded p-3 my-3'); state.credential.id = 'captureCredential';
    state.credential.append(workspaceNode('p','Password shown once. Copy it now and keep it private. Leaving Receive, closing the account or signing out clears it. Existing passwords cannot be retrieved.','text-sm text-amber-300 mb-2'));
    state.password = workspaceField(state.credential,'capturePassword','SMTP password (shown once)'); state.password.readOnly = true; state.password.autocomplete = 'off'; state.password.spellcheck = false;
    const hidePassword = workspaceButton('Hide password',() => clearCaptureCredential(state)); state.credential.append(hidePassword);
    state.savedActions = workspaceNode('div',null,'hidden');
    const actions = workspaceNode('div',null,'flex flex-wrap gap-2 my-3');
    state.toggle = workspaceButton('Enable listener',() => captureOperation(state,async () => {
        if (state.dirty) { captureSetStatus(state,'Save or discard your mailbox edits before changing listener status.'); return; }
        const result = await api(`/capture/mailboxes/${state.selected.id}`,{method:'PUT',body:JSON.stringify({...captureSavedConfig(state.selected),enabled:!state.selected.enabled}),signal:state.abort.signal});
        if (captureSettingsCurrent(state)) { captureAcceptMailbox(state,result); captureSetStatus(state,'Listener state updated.'); }
    }));
    actions.append(state.toggle,workspaceButton('Refresh status',() => captureOperation(state,() => captureRefresh(state))),workspaceButton('Open test mail',() => captureOpenMessages(state).catch(outboundFail)),workspaceButton('Copy connection settings',() => captureCopy(state)),workspaceButton('Copy Python sender example',() => captureCopy(state,true)));
    actions.append(workspaceButton('Rotate SMTP password',() => captureOperation(state,async () => {
        if (state.dirty) { captureSetStatus(state,'Save or discard your mailbox edits before rotating its password.'); return; }
        if (!confirm(`Replace the SMTP password for "${state.selected.name}"? Existing senders must update their password.`)) return;
        const result = await api(`/capture/mailboxes/${state.selected.id}/rotate`,{method:'POST',signal:state.abort.signal});
        if (captureSettingsCurrent(state)) {
            captureAcceptMailbox(state,result,true); captureSetStatus(state,'SMTP password rotated. Copy it now; it is shown once.');
        }
    })));
    actions.append(workspaceButton('Send actual SMTP self-test',() => captureOperation(state,async () => {
        if (state.dirty) { captureSetStatus(state,'Save your mailbox edits before testing the saved listener.'); return; }
        const result = await api(`/capture/mailboxes/${state.selected.id}/self-test`,{method:'POST',signal:state.abort.signal});
        const event = result.event || result;
        if (captureSettingsCurrent(state)) { captureRenderEvents(state,[event]); captureSetStatus(state,'SMTP self-test accepted and captured. Run: ' + (event.run_id || '(none)')); }
    })));
    state.savedActions.append(actions,workspaceNode('p','The SMTP self-test is captured like application mail: enabled automatic relay rules apply to it too. The sender example sets X-Ogygia-Test-Run for targeted cleanup and includes an envelope-only Bcc recipient. STARTTLS is required for network listeners. Replace YOUR_SERVER_HOST for a wildcard bind.','text-xs text-gray-400 mb-3'));
    state.run = workspaceField(state.savedActions,'captureRunId','Test run ID (exact X-Ogygia-Test-Run value)'); state.run.dataset.settingsTransient = '';
    const cleanup = workspaceNode('div',null,'flex flex-wrap gap-2');
    cleanup.append(workspaceButton('Find run messages',() => captureOperation(state,async () => {
        const run = state.run.value.trim(); if (!run) throw new Error('Enter an exact test run ID.');
        const result = await api(`/capture/mailboxes/${state.selected.id}/messages?run_id=${encodeURIComponent(run)}&limit=100`,{signal:state.abort.signal});
        if (captureSettingsCurrent(state)) captureRenderEvents(state,result.items || []);
    })));
    const purge = all => captureOperation(state,async () => {
        const run = state.run.value.trim(); if (!all && !run) throw new Error('Enter an exact test run ID for targeted cleanup.');
        const name = state.selected.name;
        if (!confirm(all ? `Permanently clear ALL captured messages in the selected test mailbox "${name}"? This cannot be undone.` : `Permanently delete captured messages for run "${run}" in "${name}"? This cannot be undone.`)) return;
        const result = await api(`/capture/mailboxes/${state.selected.id}/messages?${all ? 'clear_all=true' : 'run_id=' + encodeURIComponent(run)}`,{method:'DELETE',signal:state.abort.signal});
        if (captureSettingsCurrent(state)) { state.events.replaceChildren(); captureSetStatus(state,`${result.deleted ?? result.deleted_count ?? 'Matching'} captured message(s) deleted from "${name}".`); }
    });
    cleanup.append(workspaceButton('Delete this test run',() => purge(false)),workspaceButton('Clear selected test mailbox…',() => purge(true)));
    state.events = workspaceNode('div'); state.events.id = 'captureEvents'; state.savedActions.append(cleanup,state.events);
    if (!state.accountSettings) panel.append(workspaceButton('Reload test mailboxes',() => captureOperation(state,() => captureRefresh(state))));
    panel.append(form,state.listener,state.connection,state.credential,state.savedActions,state.status);
    const retry = workspaceButton('Retry receiving settings',() => {
        if (captureSettingsCurrent(state) && state.loadFailed && !state.loading) return loadInitial();
    }); retry.id = 'captureRetry'; retry.classList.add('hidden'); panel.append(retry);
    const loadingControls = [...panel.querySelectorAll('input,select,button')].filter(node => node !== retry);
    const loadInitial = async () => {
        loadingControls.forEach(node => { node.disabled = true; }); retry.disabled = true; retry.classList.add('hidden'); state.loadFailed = false;
        captureSetStatus(state,'Loading SMTP test mailboxes…');
        state.loading = captureRefresh(state,true).catch(error => { state.loadFailed = true; if (!isAbortError(error)) captureSetStatus(state,'Could not load SMTP test mailboxes: ' + error.message); }).finally(() => {
            state.loading = null;
            if (captureSettingsCurrent(state)) { loadingControls.forEach(node => { node.disabled = state.loadFailed; }); retry.disabled = false; retry.classList.toggle('hidden',!state.loadFailed); }
        });
        await state.loading;
    };
    await loadInitial();
}

function renderCaptureEnvelope(envelope, anchor = document.getElementById('viewRecipients')) {
    let panel = document.getElementById('viewCaptureEnvelope');
    if (!envelope) { panel?.remove(); return; }
    if (!anchor) return;
    if (!panel) { panel = workspaceNode('details',null,'mt-3 p-3 border border-gray-700 rounded text-xs'); panel.id = 'viewCaptureEnvelope'; anchor.after(panel); }
    panel.replaceChildren(workspaceNode('summary','SMTP test · delivery envelope','cursor-pointer font-medium text-vault-300'));
    panel.append(workspaceNode('p','Delivery metadata recorded by the SMTP listener. Envelope recipients include Bcc recipients that may be absent from the MIME To/Cc headers.','text-gray-400 my-2'));
    const rows = [['Run ID',envelope.run_id || '(none)'],['MAIL FROM',envelope.mail_from || '<>'],['RCPT TO (including Bcc)',(envelope.rcpt_to || []).join(', ')],['Received',envelope.received_at],['Accepted bytes',envelope.size]];
    const list = workspaceNode('dl',null,'space-y-1 break-all');
    for (const [title,value] of rows) { list.append(workspaceNode('dt',title,'text-gray-500'),workspaceNode('dd',String(value ?? ''),'text-gray-200')); }
    panel.append(list);
    if (envelope.relay) {
        const relay = envelope.relay;
        panel.append(workspaceNode('p',`Relay: ${captureRelayStatus(relay.status || relay.state)}${relay.reason ? ' · ' + captureRelayReason(relay.reason) : ''}`,'text-gray-300 mt-2'));
    }
    if (hasPermission('read') && hasPermission('send') && Number.isSafeInteger(Number(envelope.id)) && Number.isSafeInteger(Number(envelope.account_id))) {
        const generation = clientLifecycleGeneration;
        const action = workspaceButton('Preview relay delivery',() => {
            if (generation !== clientLifecycleGeneration || !panel.isConnected || document.getElementById('viewCaptureEnvelope') !== panel) return;
            return openCaptureRelayPreview(envelope).catch(outboundFail);
        }); action.id = 'captureRelayPreview'; panel.append(action);
    }
}

function refreshCaptureRelaySenders(state, identities) {
    if (!accountSettingsIsCurrent(state)) return;
    state.smtpIdentities = identities;
    const sender = state.relaySender;
    if (!sender?.isConnected) return;
    const selected = sender.value;
    sender.replaceChildren();
    for (const [id,label] of [['','Choose a sender'],...identities.map(identity => [identity.id,`${identity.name || identity.id} <${identity.address}>`])]) {
        const option = workspaceNode('option',label); option.value = id; sender.append(option);
    }
    if (selected && !identities.some(identity => identity.id === selected)) {
        const missing = workspaceNode('option',selected + ' (not currently configured)'); missing.value = selected; missing.disabled = true; sender.append(missing);
    }
    sender.value = selected;
}

async function renderCaptureRelayPolicy(state, panel) {
    requireOwner();
    const token = state.relayLoadToken = (state.relayLoadToken || 0) + 1;
    const alive = () => accountSettingsIsCurrent(state) && state.relayLoadToken === token;
    if (!alive()) return;
    panel.replaceChildren(workspaceNode('p','Loading relay policy…','p-3 text-sm text-gray-300'));
    let policy, smtp;
    try {
        [policy,smtp] = await Promise.all([api(`/capture/mailboxes/${state.accountId}/relay`,{signal:state.abort.signal}),api(`/outbound/accounts/${state.accountId}/smtp`,{signal:state.abort.signal})]);
    } catch (error) {
        if (!alive() || isAbortError(error)) return;
        panel.replaceChildren(workspaceNode('p','Relay policy unavailable: ' + error.message,'p-3 text-sm text-gray-300'),workspaceButton('Retry relay policy',() => { if (alive()) return renderCaptureRelayPolicy(state,panel); })); return;
    }
    if (!alive()) return;
    const form = workspaceNode('form',null,'p-3 space-y-3'); form.id = 'captureRelayPolicyForm';
    form.append(workspaceNode('p','Relay releases captured mail through this account’s configured outgoing SMTP connection. Receiving mail alone does not enable relay. Preview each manual delivery to inspect the actual targets and visible headers.','text-sm text-gray-400'));
    const enabledLabel = workspaceNode('label',null,'flex gap-2 text-sm');
    const enabled = workspaceNode('input'); enabled.type = 'checkbox'; enabled.id = 'captureRelayEnabled'; enabled.checked = Boolean(policy.enabled); enabledLabel.append(enabled,document.createTextNode('Enable relay for this test account')); form.append(enabledLabel);
    const automaticLabel = workspaceNode('label',null,'flex gap-2 text-sm');
    const automatic = workspaceNode('input'); automatic.type = 'checkbox'; automatic.id = 'captureRelayAutomatic'; automatic.checked = Boolean(policy.automatic); automaticLabel.append(automatic,document.createTextNode('Automatically forward new messages')); form.append(automaticLabel);
    form.append(workspaceNode('p','Automatic forwarding is off by default and requires relay to be enabled. It applies only to new messages captured after enabling it; existing messages are not backfilled. Turning it off prevents automatic deliveries that have not started. Automatic and manual delivery use the same recipient rules.','text-xs text-gray-400'));
    const mode = workspaceSelect(form,'captureRelayMode','Delivery rule',[['fixed','Fixed QA destinations'],['original','Allowed original recipients']]); mode.value = policy.mode || 'fixed';
    const destinations = workspaceField(form,'captureRelayDestinations','Fixed QA destinations (comma separated)',(policy.destinations || []).join(', '));
    const allowed = workspaceField(form,'captureRelayAllowed','Allowed original recipients (comma separated)',(policy.allowed_recipients || []).join(', '));
    form.append(workspaceNode('p','Use an exact email address or *@example.test for one exact domain. Subdomains need a separate rule. Both modes keep the original From, To/Cc, Reply-To, subject and Message-ID. Fixed QA changes the delivery targets only. Original-recipient mode delivers only to allowed envelope recipients. The configured outgoing sender is used for SMTP delivery.','text-xs text-gray-400'));
    const warning = workspaceNode('p','Warning: * permits delivery to any original recipient. This can send real mail to arbitrary addresses.','hidden text-sm text-amber-300 border border-amber-700 rounded p-3'); warning.id = 'captureRelayAllowAllWarning'; warning.setAttribute('role','alert'); form.append(warning);
    const identities = (smtp.identities || []).map(identity => [identity.id,`${identity.name || identity.id} <${identity.address}>`]);
    const sender = workspaceSelect(form,'captureRelaySender','Outgoing sender identity',[['','Choose a sender'],...identities]); sender.value = policy.sender_id || '';
    state.relaySender = sender;
    const status = workspaceNode('p',null,'text-sm text-gray-300'); status.id = 'captureRelayPolicyStatus'; status.setAttribute('role','status'); status.setAttribute('aria-live','polite');
    const save = workspaceNode('button','Save relay policy','px-3 py-2 bg-vault-700 rounded text-sm'); save.type = 'submit'; save.id = 'captureRelayPolicySave';
    const list = field => field.value.split(/[\n,]/).map(value => value.trim()).filter(Boolean);
    const update = () => {
        const original = mode.value === 'original'; destinations.parentElement.classList.toggle('hidden',original); allowed.parentElement.classList.toggle('hidden',!original);
        warning.classList.toggle('hidden',!original || !list(allowed).includes('*'));
    };
    mode.onchange = update; allowed.oninput = update; update();
    let saving = false;
    form.onsubmit = async event => {
        event.preventDefault(); if (!alive() || saving || state.busy) return;
        let controls;
        try {
            requireOwner(); requireOutboundAccount(state.accountId);
            const payload = {enabled:enabled.checked,automatic:automatic.checked,mode:mode.value,destinations:list(destinations),allowed_recipients:list(allowed),sender_id:sender.value,revision:policy.revision};
            if (payload.enabled && !payload.sender_id) throw new Error('Configure an outgoing sender in Send (SMTP), then choose it here.');
            saving = true; accountSettingsBusy(state,true); controls = [...form.querySelectorAll('input,select,button')].map(node => [node,node.disabled]); controls.forEach(([node]) => { node.disabled = true; });
            status.textContent = 'Saving relay policy…';
            const saved = await api(`/capture/mailboxes/${state.accountId}/relay`,{method:'PUT',body:JSON.stringify(payload),signal:state.abort.signal});
            if (alive()) { policy = saved; accountSettingsSaved(state,'relay'); status.textContent = 'Relay policy saved.'; }
        } catch (error) { if (alive() && !isAbortError(error)) status.textContent = error.message; }
        finally { if (saving) { saving = false; accountSettingsBusy(state,false); if (alive()) controls.forEach(([node,disabled]) => { node.disabled = disabled; }); } }
    };
    form.append(save,status); panel.replaceChildren(form);
    if (state.smtpIdentities) refreshCaptureRelaySenders(state,state.smtpIdentities);
}

function resetCaptureRelayPreview() {
    const state = captureRelayPreviewState; captureRelayPreviewState = null;
    state?.abort.abort();
    if (state) { state.preview = null; state.idempotencyKey = null; }
    removeOutboundDialog('captureRelayDialog');
}
function validateCaptureRelayTarget(url) {
    const match = url.pathname.match(/^\/capture\/mailboxes\/(\d+)\/messages\/(\d+)\/relay(?:-preview)?$/);
    if (!match) return;
    requirePermission('read'); requirePermission('send');
    const target = captureRelayTargets.get(`${Number(match[1])}:${Number(match[2])}`);
    if (!target || target.generation !== clientLifecycleGeneration) throw permissionError('Preview the selected relay delivery before sending.');
    requireOutboundSender(Number(match[1]),target.senderId);
}
async function openCaptureRelayPreview(envelope) {
    requirePermission('read'); requirePermission('send');
    const accountId = requireOutboundAccount(envelope.account_id), eventId = Number(envelope.id);
    if (!Number.isSafeInteger(eventId) || eventId <= 0) throw new Error('This capture event is unavailable.');
    resetCaptureRelayPreview();
    const {overlay,dialog} = createOutboundDialog('captureRelayDialog','Preview relay delivery',() => { if (captureRelayPreviewState?.busy) return false; resetCaptureRelayPreview(); return true; });
    const state = {overlay,generation:clientLifecycleGeneration,accountId,eventId,abort:new AbortController(),preview:null,idempotencyKey:crypto.randomUUID(),busy:false}; captureRelayPreviewState = state;
    const alive = () => captureRelayPreviewState === state && state.generation === clientLifecycleGeneration && document.getElementById('captureRelayDialog') === overlay;
    const content = workspaceNode('div',null,'p-3 overflow-y-auto min-h-0 space-y-3'); dialog.append(content);
    const status = workspaceNode('p','Loading relay preview…','text-sm text-gray-300'); status.id = 'captureRelayPreviewStatus'; status.setAttribute('role','status'); status.setAttribute('aria-live','polite'); content.append(status);
    try {
        const policy = await api(`/capture/mailboxes/${accountId}/relay`,{signal:state.abort.signal});
        if (!alive()) return;
        if (!policy.sender_id) throw new Error('Choose an outgoing sender in this account’s Relay settings before previewing delivery.');
        requireOutboundSender(accountId,policy.sender_id);
        captureRelayTargets.set(`${accountId}:${eventId}`,{senderId:policy.sender_id,generation:state.generation});
        const preview = await api(`/capture/mailboxes/${accountId}/messages/${eventId}/relay-preview`,{method:'POST',body:'{}',signal:state.abort.signal});
        if (!alive()) return;
        requireOutboundSender(accountId,preview.sender_id);
        state.preview = preview; captureRelayTargets.set(`${accountId}:${eventId}`,{senderId:preview.sender_id,generation:state.generation});
        const list = workspaceNode('dl',null,'text-sm break-words space-y-1');
        const rows = [['Delivery rule',preview.mode === 'original' ? 'Allowed original recipients' : 'Fixed QA destinations'],['SMTP sender (MAIL FROM)',preview.from_address],['Delivery targets (SMTP envelope)',(preview.recipients || []).join(', ') || '(none)'],['Not sent to',(preview.skipped_recipients || []).join(', ') || '(none)'],['Visible From (original)',preview.headers?.from],['Visible To (original)',preview.headers?.to || '(none)'],['Visible Cc (original)',preview.headers?.cc || '(none)'],['Reply-To (original)',preview.headers?.reply_to || '(none)'],['Subject (original)',preview.subject],['Message-ID (original)',preview.headers?.message_id || '(generated only when missing)'],['Return-Path','Set by the receiving server from SMTP MAIL FROM']];
        for (const [label,value] of rows) list.append(workspaceNode('dt',label,'text-gray-400'),workspaceNode('dd',String(value ?? ''),'text-gray-200'));
        content.append(list,workspaceNode('p','Delivery targets control who receives this message. Visible To/Cc headers may include addresses that will not receive it. This action queues real SMTP delivery.','text-sm text-amber-300'));
        if (preview.previous_relay) content.append(workspaceNode('p',`Previous relay: ${captureRelayStatus(preview.previous_relay.status)}${preview.previous_relay.job_id != null ? ' · Outbox ' + preview.previous_relay.job_id : ''}${preview.previous_relay.reason ? ' · ' + captureRelayReason(preview.previous_relay.reason) : ''}`,'text-sm text-gray-300'));
        status.textContent = preview.reason ? captureRelayReason(preview.reason) : preview.can_release ? 'Review the delivery targets before sending.' : 'This message cannot be released with the current policy.';
        const send = workspaceButton('Send relay delivery',async () => {
            if (!alive() || state.busy || !state.preview?.can_release) return;
            try {
                requirePermission('read'); requirePermission('send'); requireOutboundSender(accountId,state.preview.sender_id);
                state.busy = true; send.disabled = true; status.textContent = 'Queuing relay delivery…';
                const result = await api(`/capture/mailboxes/${accountId}/messages/${eventId}/relay`,{method:'POST',body:JSON.stringify({policy_revision:state.preview.policy_revision,idempotency_key:state.idempotencyKey}),signal:state.abort.signal});
                if (!alive()) return;
                state.preview.can_release = false;
                status.textContent = `Relay queued in Outbox${result.id != null ? ' · ' + result.id : ''}. SMTP acceptance is reported there.`;
            } catch (error) {
                if (alive() && !isAbortError(error)) {
                    if ([409,412].includes(error.status)) { state.preview.can_release = false; status.textContent = captureRelayError(error) + ' Close and preview again to review the current policy.'; }
                    else status.textContent = captureRelayError(error) + ' Retry uses the same delivery request.';
                }
            }
            finally { state.busy = false; if (alive()) send.disabled = !state.preview?.can_release; }
        }); send.id = 'captureRelaySend'; send.disabled = !preview.can_release; content.append(send);
    } catch (error) { if (alive() && !isAbortError(error)) status.textContent = 'Relay preview unavailable: ' + captureRelayError(error); }
}
