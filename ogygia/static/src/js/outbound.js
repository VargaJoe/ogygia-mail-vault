// Outbound content lives only in this session and in acknowledged encrypted drafts.
let outboundComposer = null;
let outboundToken = 0;
let outboundListToken = 0;
let outboundSmtpToken = 0;
let outboundOpenToken = 0;
let outboundHistoryCleanup = null;
const outboundDraftTargets = new Map();
const outboundOutboxTargets = new Map();
const OUTBOUND_MAX_ATTACHMENT = 5 * 1024 * 1024;
const OUTBOUND_MAX_TOTAL = 10 * 1024 * 1024;

function requireComposePermission() {
    if (!hasPermission('draft') && !hasPermission('send')) throw permissionError('Draft or send permission is required.');
}
function requireOutboundAccount(accountId) {
    const id = Number(accountId);
    if (!Number.isInteger(id) || !accounts.some(account => Number(account.id) === id)) throw permissionError('Choose an available account.');
    if (isDelegatedClient() && clientCapabilities?.account_ids !== null && !clientCapabilities?.account_ids?.includes(id)) throw permissionError('This account is outside the current key scope.');
    return id;
}
function requireOutboundSender(accountId, senderId) {
    requireOutboundAccount(accountId);
    if (!senderId) throw permissionError('Choose an allowed sender identity.');
    const scope = isDelegatedClient() ? clientCapabilities?.sender_ids : null;
    if (scope !== null && (!Array.isArray(scope) || !scope.includes(`${Number(accountId)}:${senderId}`))) throw permissionError('This sender is outside the current key scope.');
}
function rememberOutboundTarget(map, row) {
    if (!row || row.id == null) throw new Error('Invalid outbound response.');
    requireOutboundSender(row.account_id, row.sender_id);
    map.set(String(row.id), {id:row.id, account_id:Number(row.account_id), sender_id:row.sender_id, revision:row.revision, status:row.status, retryable:row.retryable, refused:row.refused, refused_retry_id:row.refused_retry_id, resolution:row.resolution, generation:clientLifecycleGeneration});
}
function requireOutboundTarget(map, id) {
    const row = map.get(String(id));
    if (!row || row.generation !== clientLifecycleGeneration) throw permissionError('Refresh this outbound list before opening the item.');
    requireOutboundSender(row.account_id, row.sender_id);
    return row;
}
// The central transport calls this after live capability refresh and before fetch.
function validateOutboundRequestTarget(url, body) {
    if (['/outbound/drafts','/outbound/context'].includes(url.pathname) && body) requireOutboundSender(body.account_id, body.sender_id);
    if (body?.account_id != null && body.sender_id != null) requireOutboundSender(body.account_id, body.sender_id);
    if (body?.message) requireOutboundSender(body.message.account_id, body.message.sender_id);
    const draft = url.pathname.match(/^\/outbound\/drafts\/([^/]+)/);
    const submission = url.pathname.match(/^\/outbound\/outbox\/([^/]+)/);
    if (draft) requireOutboundTarget(outboundDraftTargets, decodeURIComponent(draft[1]));
    if (submission) requireOutboundTarget(outboundOutboxTargets, decodeURIComponent(submission[1]));
    if (body?.draft_id != null) requireOutboundTarget(outboundDraftTargets, body.draft_id);
}
function composerIsCurrent(state) {
    return Boolean(state && outboundComposer === state && state.token === outboundToken && state.generation === clientLifecycleGeneration);
}
function assertComposerCurrent(state) {
    if (!composerIsCurrent(state)) { const error = new Error('Composer session changed.'); error.name = 'AbortError'; throw error; }
    requireComposePermission();
    requireOutboundSender(state.accountId, state.message.sender_id);
}
function outboundNotice(message) { document.getElementById('composerStatus')?.replaceChildren(document.createTextNode(message)); }
function outboundFail(error) {
    if (isAbortError(error) || error.outboundPresented) return;
    setStatus(error.message);
    const {dialog} = createOutboundDialog('outboundFeedbackDialog', 'Action unavailable', () => removeOutboundDialog('outboundFeedbackDialog'));
    const text = document.createElement('p'); text.className = 'p-4 text-sm text-gray-300'; text.setAttribute('role', 'status'); text.textContent = error.message; dialog.append(text);
}
function resetOutboundSession() {
    if (typeof resetCaptureRelayPreview === 'function') { resetCaptureRelayPreview(); captureRelayTargets.clear(); }
    if (typeof resetAccountSettings === 'function') resetAccountSettings();
    outboundToken++;
    outboundListToken++;
    if (typeof resetOutboundNavigation === 'function') resetOutboundNavigation();
    outboundSmtpToken++;
    outboundOpenToken++;
    if (outboundComposer?.timer) clearTimeout(outboundComposer.timer);
    if (outboundComposer) {
        if (outboundComposer.historyGuard && window.history?.state?.ogygiaComposerToken === outboundComposer.token) window.history.replaceState(outboundComposer.historyBase, '');
        outboundComposer.abort.abort();
        outboundComposer.message = null;
        outboundComposer.attachments = [];
        outboundComposer.pendingSubmission = null;
    }
    outboundComposer = null;
    outboundDraftTargets.clear(); outboundOutboxTargets.clear();
    for (const id of ['composerDialog', 'composerOpeningDialog', 'outboundFeedbackDialog', 'outboundListDialog', 'smtpDialog']) removeOutboundDialog(id);
}

function createOutboundDialog(id, title, close) {
    removeOutboundDialog(id);
    const previousFocus = document.activeElement;
    const overlay = document.createElement('div'); overlay.id = id;
    overlay.className = 'fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-2 sm:p-4';
    const dialog = document.createElement('section'); dialog.className = 'outbound-dialog bg-gray-900 border border-gray-700 rounded-xl w-full max-w-3xl max-h-full flex flex-col overflow-hidden';
    dialog.setAttribute('role', 'dialog'); dialog.setAttribute('aria-modal', 'true'); dialog.setAttribute('aria-label', title);
    const header = document.createElement('header'); header.className = 'flex items-center justify-between p-3 border-b border-gray-700 shrink-0';
    const heading = document.createElement('h2'); heading.className = 'font-semibold text-white'; heading.textContent = title;
    const button = document.createElement('button'); button.type = 'button'; button.className = 'px-3 py-2 text-gray-300'; button.textContent = 'Close'; button.onclick = () => Promise.resolve().then(close).catch(outboundFail);
    header.append(heading, button); dialog.append(header); overlay.append(dialog); document.body.append(overlay);
    overlay.addEventListener('keydown', event => {
        if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation?.(); Promise.resolve().then(close).catch(outboundFail); }
        if (event.key !== 'Tab') return;
        const focusable = [...dialog.querySelectorAll('button,input,textarea,select,a[href]')].filter(node => !node.disabled && !node.closest('.hidden'));
        const first = focusable[0], last = focusable.at(-1);
        if (!first) return;
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
    overlay._previousFocus = previousFocus;
    overlay._close = close;
    button.focus();
    return {overlay, dialog};
}
function removeOutboundDialog(id, restoreFocus = true) {
    const node = document.getElementById(id), previous = node?._previousFocus;
    node?.querySelectorAll('input,textarea').forEach(input => {input.value='';});
    node?.replaceChildren(); node?.remove(); if (restoreFocus) previous?.focus();
}
function outboundAccountOptions(selected) {
    return accounts.map(account => `<option value="${Number(account.id)}" ${Number(account.id) === Number(selected) ? 'selected' : ''}>${escapeHtml(account.name || account.imap_user || 'Account ' + account.id)}</option>`).join('');
}
function outboundField(label, id, type = 'text') {
    return `<label class="block text-sm text-gray-300">${label}<input id="${id}" type="${type}" class="mt-1 w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white" autocomplete="off"></label>`;
}
function outboundHtmlToPlainText(html) {
    // Template contents stay inert and are never attached to the live document.
    // Retain only text; source markup, remote resources and active content are
    // never previewed or carried into the edited message.
    const template = document.createElement('template');
    template.innerHTML = String(html || '');
    const root = template.content;
    root.querySelectorAll('script,style,noscript,template,head,title,meta,link,base,iframe,frame,frameset,object,embed,svg,math,input,select,button,[hidden],[aria-hidden="true"]').forEach(node => node.remove());
    root.querySelectorAll('[style]').forEach(node => {if (node.style.display === 'none' || node.style.visibility === 'hidden') node.remove();});
    const blocks = new Set(['ADDRESS','ARTICLE','ASIDE','BLOCKQUOTE','DIV','DL','DT','DD','FIGCAPTION','FIGURE','FOOTER','H1','H2','H3','H4','H5','H6','HEADER','HR','LI','MAIN','NAV','OL','P','PRE','SECTION','TABLE','TR','UL']);
    const text = [];
    const visit = node => {
        if (node.nodeType === 3) {text.push(node.textContent.replace(/\s+/g,' '));return;}
        if (node.nodeType !== 1 && node.nodeType !== 11) return;
        const tag = node.tagName;
        if (tag === 'BR') {text.push('\n');return;}
        if (tag === 'IMG') {text.push(node.getAttribute('alt') || '');return;}
        if (blocks.has(tag)) text.push('\n');
        if (tag === 'PRE') text.push(node.textContent);
        else node.childNodes.forEach(visit);
        if (blocks.has(tag)) text.push('\n');
        if (tag === 'TD' || tag === 'TH') text.push('\t');
    };
    visit(root);
    return text.join('').replace(/[ \t]*\n[ \t]*/g,'\n').replace(/\n{3,}/g,'\n\n').trim();
}
function prepareComposerMessage(message) {
    const htmlConverted = Boolean(String(message.html_body || '').trim());
    const body = message.body || '';
    return {message:composeMessagePayload({...message,body:htmlConverted && !body.trim() ? outboundHtmlToPlainText(message.html_body) : body}),htmlConverted,conversionUnedited:htmlConverted};
}
function renderComposer(state) {
    const {dialog} = createOutboundDialog('composerDialog', hasPermission('draft') ? 'Message draft' : 'New message · memory only', () => closeComposer());
    const body = document.createElement('div'); body.className = 'p-3 space-y-3 overflow-y-auto flex-1';
    body.innerHTML = `<p class="text-xs text-gray-400">${hasPermission('draft') ? 'Saved only when the server acknowledges a revision. Offline changes remain in memory.' : 'Send-only access: this message is held in memory. Closing or signing out discards it.'}</p>
        <p id="composerHtmlNotice" class="${state.htmlConverted ? '' : 'hidden'} text-xs text-amber-200">HTML draft converted to plain text in this editor. Review the message before saving or sending. Formatting and embedded content are removed; drafts with no readable text need a message entered here.</p>
        <div class="grid sm:grid-cols-2 gap-3"><label class="text-sm text-gray-300">Account<select id="composerAccount" class="mt-1 w-full bg-gray-800 border border-gray-700 rounded px-3 py-2">${outboundAccountOptions(state.accountId)}</select></label>
        <label class="text-sm text-gray-300">From<select id="composerSender" class="mt-1 w-full bg-gray-800 border border-gray-700 rounded px-3 py-2">${state.identities.map(identity => `<option value="${escapeHtml(identity.id)}">${escapeHtml(identity.name ? identity.name + ' <' + identity.address + '>' : identity.address)}</option>`).join('')}</select></label></div>
        ${outboundField('To (comma separated)', 'composerTo')}
        <div class="grid sm:grid-cols-2 gap-3">${outboundField('Cc', 'composerCc')}${outboundField('Bcc', 'composerBcc')}</div>
        ${outboundField('Subject', 'composerSubject')}
        <label class="block text-sm text-gray-300">Message<textarea id="composerBody" rows="10" class="mt-1 w-full bg-gray-800 border border-gray-700 rounded px-3 py-2 text-white" spellcheck="true"></textarea></label>
        <div id="composerAttachments" class="space-y-1 text-xs"></div>
        <label class="block text-sm text-vault-300">Add attachments (5 MiB each, 10 MiB total, 10 files)<input id="composerFiles" type="file" multiple class="block mt-1 w-full text-xs"></label>
        <p id="composerStatus" class="text-xs text-gray-300" role="status" aria-live="polite"></p>
        <button id="composerReload" type="button" class="hidden px-3 py-2 bg-amber-900 text-amber-200 rounded">Reload server draft and review</button>`;
    const footer = document.createElement('footer'); footer.className = 'flex flex-wrap gap-2 p-3 border-t border-gray-700 shrink-0';
    footer.innerHTML = `<button id="composerSave" type="button" class="${hasPermission('draft') ? '' : 'hidden'} px-3 py-2 bg-gray-800 rounded">Save draft</button><button id="composerSend" type="button" class="${hasPermission('send') ? '' : 'hidden'} px-3 py-2 bg-vault-700 rounded">Send</button>`;
    dialog.append(body, footer);
    writeComposerFields(state);
    for (const id of ['composerTo','composerCc','composerBcc','composerSubject','composerBody','composerSender']) document.getElementById(id).addEventListener('input', () => {try {composerChanged(state);} catch (error) {composerError(state,error);}});
    document.getElementById('composerAccount').addEventListener('change', event => changeComposerAccount(event.target.value).catch(outboundFail));
    document.getElementById('composerFiles').addEventListener('change', event => addComposerAttachments(event.target.files).catch(error => composerError(state,error)));
    document.getElementById('composerSave').onclick = () => flushComposer(state).catch(error => composerError(state, error));
    document.getElementById('composerSend').onclick = () => submitComposer().catch(error => composerError(state, error));
    document.getElementById('composerReload').onclick = () => reloadComposerDraft().catch(error => composerError(state, error));
    renderComposerAttachments(state);
    outboundNotice(state.htmlConverted ? 'Converted text is not saved yet. Review before saving or sending.' : (state.id ? 'Loaded server revision ' + state.revision + '.' : (hasPermission('draft') ? 'Not saved yet.' : 'Memory only; no autosave.')));
    if (!state.smtpConfigured) outboundNotice('SMTP is not configured. An account manager must configure it before sending.');
    document.getElementById('composerTo').focus();
}
function writeComposerFields(state) {
    for (const [field, id] of [['to','composerTo'],['cc','composerCc'],['bcc','composerBcc']]) document.getElementById(id).value = (state.message[field] || []).join(', ');
    document.getElementById('composerSubject').value = state.message.subject || '';
    document.getElementById('composerBody').value = state.message.body || '';
    document.getElementById('composerSender').value = state.message.sender_id;
    updateComposerControls(state);
}
function updateComposerControls(state) {
    const frozen = Boolean(state.pendingSubmission || state.submitting || state.uploading);
    for (const id of ['composerTo','composerCc','composerBcc','composerSubject','composerBody','composerSender','composerAccount','composerFiles','composerSave']) {
        const node = document.getElementById(id); if (node) node.disabled = frozen;
    }
    const send = document.getElementById('composerSend');
    if (send) { send.disabled = Boolean(state.submitting || state.uploading || state.conflict || !state.smtpConfigured || (state.htmlConverted && !state.message.body.trim())); send.textContent = state.pendingSubmission ? 'Retry submission safely' : 'Send'; }
    document.getElementById('composerHtmlNotice')?.classList.toggle('hidden', !state.htmlConverted);
    document.getElementById('composerReload')?.classList.toggle('hidden', !state.conflict);
}
function parseComposerRecipients(value) {
    const result=[];let start=0,quoted=false,escaped=false,angle=0;
    for (let index=0;index<value.length;index++) {
        const character=value[index];
        if (escaped) {escaped=false;continue;}
        if (quoted && character==='\\') {escaped=true;continue;}
        if (character==='"') quoted=!quoted;
        else if (!quoted && character==='<') angle++;
        else if (!quoted && character==='>') angle=Math.max(0,angle-1);
        else if (!quoted && !angle && character===',') {result.push(value.slice(start,index).trim());start=index+1;}
    }
    result.push(value.slice(start).trim());
    return result.filter(Boolean);
}
function composerChanged(state = outboundComposer) {
    assertComposerCurrent(state);
    if (state.pendingSubmission || state.submitting || state.uploading) throw new Error('Resolve the pending submission or attachment before editing.');
    const sender = document.getElementById('composerSender').value;
    if (!state.identities.some(identity => identity.id === sender)) throw permissionError('Unknown sender identity.');
    requireOutboundSender(state.accountId, sender);
    for (const [field,id] of [['to','composerTo'],['cc','composerCc'],['bcc','composerBcc']]) state.message[field] = parseComposerRecipients(document.getElementById(id).value);
    state.message.sender_id = sender;
    state.message.subject = document.getElementById('composerSubject').value;
    state.message.body = document.getElementById('composerBody').value;
    updateComposerControls(state);
    state.version++; state.dirty = true; state.conversionUnedited = false;
    outboundNotice(hasPermission('draft') ? 'Unsaved changes.' : 'Memory only; no autosave.');
    if (state.timer) clearTimeout(state.timer);
    if (hasPermission('draft') && !state.conflict) state.timer = setTimeout(() => { state.timer = null; flushComposer(state).catch(error => composerError(state,error)); }, 700);
}
function composerError(state, error) {
    if (!composerIsCurrent(state) || isAbortError(error)) return;
    if (error.status === 409) { state.conflict = true; updateComposerControls(state); outboundNotice('This draft changed elsewhere. Your unsaved text is kept here. Reload the server draft and review; nothing was overwritten.'); }
    else outboundNotice('Not saved or submitted: ' + error.message);
}
async function openComposer(options = {}) {
    requireComposePermission();
    if (outboundHistoryCleanup) await outboundHistoryCleanup.promise;
    if (outboundComposer && !(await closeComposer())) return;
    const token = ++outboundOpenToken, generation = clientLifecycleGeneration;
    let accountId;
    try {
        accountId = requireOutboundAccount(options.accountId || filterAccountId || accounts[0]?.id);
        const {overlay, dialog} = createOutboundDialog('composerOpeningDialog', 'New message', () => { outboundOpenToken++; outboundToken++; removeOutboundDialog('composerOpeningDialog'); });
        const loading = document.createElement('p'); loading.className = 'p-4 text-sm text-gray-300'; loading.setAttribute('role', 'status'); loading.textContent = 'Loading sender identities…'; dialog.append(loading);
        await loadComposer({...options, accountId});
        if (token === outboundOpenToken && generation === clientLifecycleGeneration) {
            const composerDialog = document.getElementById('composerDialog');
            if (composerDialog) composerDialog._previousFocus = overlay._previousFocus;
            removeOutboundDialog('composerOpeningDialog', false);
        }
    } catch (error) {
        if (token !== outboundOpenToken || generation !== clientLifecycleGeneration || isAbortError(error)) return;
        removeOutboundDialog('composerOpeningDialog');
        const {dialog} = createOutboundDialog('outboundFeedbackDialog', 'New message', () => removeOutboundDialog('outboundFeedbackDialog'));
        const text = document.createElement('p'); text.className = 'p-4 text-sm text-gray-300'; text.setAttribute('role', 'status');
        text.textContent = error.senderSetupRequired ? (hasPermission('manage_accounts') ? 'Set up a sender identity for this account before composing. SMTP settings are required for sending.' : 'No sender identity is available to this API key. Ask the vault owner to configure a sender and grant access to it.') : 'Could not open the message: ' + error.message;
        dialog.append(text);
        if (error.senderSetupRequired && hasPermission('manage_accounts')) {
            const setup = document.createElement('button'); setup.type = 'button'; setup.id = 'composerSetupSender'; setup.className = 'm-4 mt-0 px-3 py-2 bg-vault-700 rounded'; setup.textContent = 'Set up sender';
            setup.onclick = () => { removeOutboundDialog('outboundFeedbackDialog'); showSmtpSettings(accountId, {...options, accountId}).catch(outboundFail); }; dialog.append(setup);
        }
        error.outboundPresented = true;
        throw error;
    }
}
async function loadComposer(options = {}) {
    requireComposePermission();
    if (outboundHistoryCleanup) await outboundHistoryCleanup.promise;
    const accountId = requireOutboundAccount(options.accountId || filterAccountId || accounts[0]?.id);
    if (outboundComposer && !(await closeComposer())) return;
    const generation = clientLifecycleGeneration, token = ++outboundToken;
    const identities = await api('/outbound/identities?account_id=' + accountId);
    if (generation !== clientLifecycleGeneration || token !== outboundToken) return;
    const allowed = (identities.identities || []).filter(identity => {
        try { requireOutboundSender(accountId,identity.id); return true; } catch (_) { return false; }
    });
    if (!allowed.length) { const error = permissionError('No allowed sender identity is configured for this account.'); error.senderSetupRequired = true; throw error; }
    const senderId = options.senderId || allowed[0].id;
    requireOutboundSender(accountId, senderId);
    if (!allowed.some(identity => identity.id === senderId)) throw permissionError('The draft sender is no longer available.');
    let message = {account_id:accountId,sender_id:senderId,to:[],cc:[],bcc:[],subject:'',body:allowed.find(identity => identity.id === senderId).signature || '',html_body:'',origin_email_id:null,mode:'new'};
    if (options.originEmailId != null) {
        requirePermission('read');
        const context = await api('/outbound/context', {method:'POST',body:JSON.stringify({account_id:accountId,sender_id:senderId,origin_email_id:options.originEmailId,mode:options.mode})});
        if (generation !== clientLifecycleGeneration || token !== outboundToken) return;
        message = {...message,...context,account_id:accountId,sender_id:senderId,html_body:''};
    }
    let draft = null;
    if (options.draftId != null) {
        requirePermission('draft'); requireOutboundTarget(outboundDraftTargets,options.draftId);
        draft = await api('/outbound/drafts/' + encodeURIComponent(options.draftId));
        if (generation !== clientLifecycleGeneration || token !== outboundToken) return;
        requireOutboundSender(accountId,draft.sender_id);
        if (Number(draft.account_id) !== accountId) throw permissionError('Draft account changed.');
        rememberOutboundTarget(outboundDraftTargets,draft); message = {...message,...draft};
    }
    const attachments = draft?.attachments || (!hasPermission('draft') ? (message.attachments || []) : []);
    const prepared = prepareComposerMessage(message);
    outboundComposer = {token,generation,accountId,identities:allowed,smtpConfigured:Boolean(identities.smtp_configured),...prepared,attachments,id:draft?.id || null,revision:draft?.revision || null,version:0,dirty:!draft || prepared.htmlConverted,timer:null,task:Promise.resolve(),conflict:false,pendingSubmission:null,submitting:false,uploading:false,abort:new AbortController()};
    renderComposer(outboundComposer);
    armComposerHistory(outboundComposer);
    if (hasPermission('draft') && outboundComposer.dirty && !outboundComposer.htmlConverted) {
        const state = outboundComposer;
        state.timer = setTimeout(() => { state.timer = null; flushComposer(state).catch(error => composerError(state,error)); }, 700);
    }
}
function composeMessagePayload(message) {
    return {account_id:Number(message.account_id),sender_id:message.sender_id,to:[...(message.to || [])],cc:[...(message.cc || [])],bcc:[...(message.bcc || [])],subject:message.subject || '',body:message.body || '',html_body:'',origin_email_id:message.origin_email_id ?? null,mode:message.mode || 'new'};
}
async function composeFromCurrent(mode) {
    requirePermission('read'); requireComposePermission();
    if (!['reply','reply_all','forward'].includes(mode) || !currentEmail) throw new Error('Select a message first.');
    const source = currentEmail;
    requireOutboundAccount(source.account_id);
    return openComposer({accountId:source.account_id,originEmailId:source.id,mode});
}
function queueComposerTask(state, operation) {
    state.pendingTasks=(state.pendingTasks || 0)+1;
    const next = state.task.catch(() => {}).then(() => { assertComposerCurrent(state); return operation(); }).finally(() => {state.pendingTasks--;});
    state.task = next;
    return next;
}
async function persistComposer(state) {
    assertComposerCurrent(state); requirePermission('draft');
    if (state.conflict) throw new Error('Reload and review the conflicting server revision before saving.');
    if (state.htmlConverted && !state.message.body.trim()) throw new Error('This HTML draft has no readable plain text. Enter a message before saving or sending.');
    while (state.dirty) {
        assertComposerCurrent(state);
        const version = state.version;
        const message = composeMessagePayload(state.message);
        const creating = !state.id;
        const result = await api('/outbound/drafts' + (creating ? '' : '/' + encodeURIComponent(state.id)), {method:creating ? 'POST' : 'PUT',body:JSON.stringify(creating ? message : {...message,revision:state.revision}),signal:state.abort.signal});
        assertComposerCurrent(state);
        if (!Number.isInteger(result.revision)) throw new Error('The server did not acknowledge a draft revision.');
        rememberOutboundTarget(outboundDraftTargets,result);
        state.id = result.id; state.revision = result.revision; state.attachments = result.attachments || [];
        state.dirty = state.version !== version; state.conversionUnedited = false;
        renderComposerAttachments(state);
        outboundNotice(state.dirty ? 'Saving newer changes…' : 'Saved revision ' + state.revision + '.');
    }
}
function flushComposer(state = outboundComposer, {preserveUneditedConversion = false} = {}) {
    assertComposerCurrent(state); requirePermission('draft');
    if (state.timer) { clearTimeout(state.timer); state.timer = null; }
    return queueComposerTask(state, () => {
        if (preserveUneditedConversion && state.conversionUnedited) return;
        return persistComposer(state);
    });
}
async function closeComposer() {
    const state = outboundComposer;
    if (!state) return true;
    if (state.uploading) {outboundNotice('Wait for the selected attachment to finish before closing or switching accounts.');return false;}
    if (state.submitting) { outboundNotice('Wait for the submission response before closing.'); return false; }
    if (state.pendingSubmission) {
        if (!confirm('Submission acknowledgement is missing. The server may already have queued this message. Close and check Outbox before composing or sending it again?')) return false;
    } else if (hasPermission('draft') && ((state.dirty && !state.conversionUnedited) || state.timer || state.pendingTasks)) {
        let timeout;
        try {
            await Promise.race([flushComposer(state,{preserveUneditedConversion:true}), new Promise((_,reject) => {timeout=setTimeout(() => reject(new Error('Draft save is still pending.')),4000);})]);
        } catch (error) {
            composerError(state,error);
            if (!confirm('The latest changes have not been acknowledged. Discard the unsaved changes and close?')) return false;
        } finally { if (timeout) clearTimeout(timeout); }
    } else if (!hasPermission('draft') && state.dirty && !confirm('Discard this message held only in memory?')) return false;
    if (!composerIsCurrent(state)) return true;
    if (state.timer) clearTimeout(state.timer);
    state.abort.abort();
    state.message = null; state.attachments = []; state.pendingSubmission = null;
    outboundComposer = null; outboundToken++;
    removeOutboundDialog('composerDialog');
    await releaseComposerHistory(state);
    return true;
}
function armComposerHistory(state) {
    if (!window.history?.pushState || state.historyGuard) return;
    state.historyBase = window.history.state;
    window.history.pushState({ogygiaComposerToken:state.token}, '');
    state.historyGuard = true;
}
async function releaseComposerHistory(state) {
    if (!state.historyGuard) return;
    state.historyGuard = false;
    if (window.history?.state?.ogygiaComposerToken !== state.token) return;
    const cleanup = {resolve:null,promise:null};
    cleanup.promise = new Promise(resolve => {
        // The next same-document Back event belongs to the dialog being closed.
        // Open/account changes wait for it, so it cannot close a newer composer.
        cleanup.resolve=resolve;
    });
    outboundHistoryCleanup = cleanup;
    window.history.back();
    await cleanup.promise;
}
async function changeComposerAccount(accountId) {
    const state = outboundComposer;
    assertComposerCurrent(state);
    const nextId = requireOutboundAccount(accountId);
    if (!(await closeComposer())) { document.getElementById('composerAccount').value = state.accountId; return; }
    return openComposer({accountId:nextId});
}
async function reloadComposerDraft() {
    const state = outboundComposer;
    assertComposerCurrent(state); requirePermission('draft');
    if (!state.id || !confirm('Replace the local unsaved text with the current server draft, then review it?')) return;
    if (state.timer) {clearTimeout(state.timer);state.timer=null;}
    const version = state.version;
    return queueComposerTask(state, async () => {
        const result = await api('/outbound/drafts/' + encodeURIComponent(state.id),{signal:state.abort.signal});
        assertComposerCurrent(state); requireOutboundSender(result.account_id,result.sender_id);
        if (Number(result.account_id) !== state.accountId) throw permissionError('Draft account changed.');
        if (state.version !== version) {
            outboundNotice('Your newer local edits were kept. Reload again to replace them with the server draft.');
            return;
        }
        rememberOutboundTarget(outboundDraftTargets,result);
        Object.assign(state,prepareComposerMessage(result)); state.revision = result.revision; state.attachments = result.attachments || []; state.dirty = state.htmlConverted; state.conflict = false; state.version++;
        writeComposerFields(state); renderComposerAttachments(state); outboundNotice(state.htmlConverted ? 'HTML converted to plain text. Review before saving or sending.' : 'Loaded server revision ' + state.revision + '. Review before saving or sending.');
    });
}

function renderComposerAttachments(state) {
    if (!composerIsCurrent(state)) return;
    const list = document.getElementById('composerAttachments'); if (!list) return;
    list.replaceChildren();
    for (const [index,attachment] of state.attachments.entries()) {
        const row = document.createElement('div'); row.className = 'flex flex-wrap gap-2 items-center p-2 bg-gray-800 rounded';
        const name = document.createElement('span'); name.className = 'flex-1'; name.textContent = attachment.filename + ' (' + formatSize(attachment.size ?? Math.floor((attachment.data_base64?.length || 0) * 3 / 4)) + ')';
        const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = 'Remove'; remove.disabled = Boolean(state.pendingSubmission || state.submitting || state.uploading); remove.onclick = () => removeComposerAttachment(index).catch(error => composerError(state,error));
        row.append(name,remove);
        if (attachment.id != null && hasPermission('draft')) {
            const download = document.createElement('button'); download.type = 'button'; download.textContent = 'Download'; download.onclick = () => downloadComposerAttachment(attachment.id).catch(error => composerError(state,error)); row.append(download);
        }
        list.append(row);
    }
}
async function fileAsBase64(file) {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let value = '';
    for (let offset=0; offset<bytes.length; offset+=32768) value += String.fromCharCode(...bytes.subarray(offset,offset+32768));
    return btoa(value);
}
async function addComposerAttachments(files) {
    const state = outboundComposer;
    assertComposerCurrent(state);
    if (state.pendingSubmission || state.submitting || state.uploading) throw new Error('Wait for the pending submission or attachment before changing attachments.');
    const selected = Array.from(files || []);
    const existingSize = state.attachments.reduce((sum,item) => sum + (item.size ?? Math.floor((item.data_base64?.length || 0)*3/4)),0);
    if (state.attachments.length + selected.length > 10 || selected.some(file => file.size > OUTBOUND_MAX_ATTACHMENT) || existingSize + selected.reduce((sum,file) => sum + file.size,0) > OUTBOUND_MAX_TOTAL) throw new Error('Attachment limit exceeded (5 MiB each, 10 MiB total, 10 files).');
    state.uploading=true;updateComposerControls(state);
    try {
        await queueComposerTask(state, async () => {for (const file of selected) {
            assertComposerCurrent(state);
            const attachment = {filename:file.name,content_type:file.type || 'application/octet-stream',data_base64:await fileAsBase64(file)};
            assertComposerCurrent(state);
            if (hasPermission('draft')) {
                    await persistComposer(state); assertComposerCurrent(state);
                    const result = await api(`/outbound/drafts/${encodeURIComponent(state.id)}/attachments`, {method:'POST',body:JSON.stringify({...attachment,revision:state.revision}),signal:state.abort.signal});
                    assertComposerCurrent(state); rememberOutboundTarget(outboundDraftTargets,result);
                    state.revision = result.revision; state.attachments = result.attachments || []; renderComposerAttachments(state); outboundNotice('Attachment saved in revision ' + state.revision + '.');
            } else { state.attachments.push({...attachment,size:file.size}); state.dirty = true; state.version++; renderComposerAttachments(state); }
        }});
    } catch (error) { composerError(state,error); }
    finally { state.uploading=false;if (composerIsCurrent(state)) {document.getElementById('composerFiles').value = '';updateComposerControls(state);} }
}
async function removeComposerAttachment(index) {
    const state = outboundComposer;
    assertComposerCurrent(state);
    if (state.pendingSubmission || state.submitting || state.uploading) throw new Error('Wait for the pending submission or attachment before changing attachments.');
    const attachment = state.attachments[index]; if (!attachment) return;
    if (hasPermission('draft')) {
        requirePermission('draft');
        await queueComposerTask(state, async () => {
            await persistComposer(state);
            const result = await api(`/outbound/drafts/${encodeURIComponent(state.id)}/attachments/${encodeURIComponent(attachment.id)}?revision=${state.revision}`,{method:'DELETE',signal:state.abort.signal});
            assertComposerCurrent(state); rememberOutboundTarget(outboundDraftTargets,result); state.revision=result.revision; state.attachments=result.attachments || []; renderComposerAttachments(state);
        });
    } else { state.attachments.splice(index,1); state.dirty=true; state.version++; renderComposerAttachments(state); }
}
async function downloadComposerAttachment(id) {
    const state = outboundComposer;
    assertComposerCurrent(state); requirePermission('draft');
    const attachment = state.attachments.find(item => String(item.id) === String(id));
    if (!attachment) throw permissionError('Select an attachment in this draft.');
    const {blob} = await apiBlob(`/outbound/drafts/${encodeURIComponent(state.id)}/attachments/${encodeURIComponent(id)}`,{signal:state.abort.signal});
    assertComposerCurrent(state);
    const url = URL.createObjectURL(blob), link = document.createElement('a'); link.href=url; link.download=attachment.filename; document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url),1000);
}
async function submitComposer() {
    const state = outboundComposer;
    requirePermission('send'); assertComposerCurrent(state);
    if (state.uploading) throw new Error('Wait for the selected attachment to finish before sending.');
    if (state.submitting) return;
    if (!state.smtpConfigured) throw new Error('Configure SMTP for this account before sending.');
    if (state.conflict) throw new Error('Reload and review the draft conflict before sending.');
    if (state.htmlConverted && !state.message.body.trim()) throw new Error('This HTML draft has no readable plain text. Enter a message before saving or sending.');
    state.submitting=true; updateComposerControls(state); renderComposerAttachments(state);
    try {
        if (!state.pendingSubmission) {
            if (!(state.message.to.length || state.message.cc.length || state.message.bcc.length)) throw new Error('Add at least one recipient.');
            if (hasPermission('draft')) await flushComposer(state);
            assertComposerCurrent(state);
            const payload = hasPermission('draft') ? {draft_id:state.id,revision:state.revision} : {message:{...composeMessagePayload(state.message),attachments:state.attachments.map(item => ({filename:item.filename,content_type:item.content_type,data_base64:item.data_base64}))}};
            state.pendingSubmission={idempotency_key:crypto.randomUUID(),...payload};
        }
        outboundNotice('Submitting the exact saved snapshot…');
        const result = await api('/outbound/submissions',{method:'POST',body:JSON.stringify(state.pendingSubmission),signal:state.abort.signal});
        assertComposerCurrent(state); rememberOutboundTarget(outboundOutboxTargets,result);
        state.pendingSubmission=null; state.dirty=false; state.submitting=false;
        setStatus('Message queued. SMTP acceptance and Sent filing are shown separately in Outbox.');
        await closeComposer(); await showOutboundList('outbox');
    } catch (error) {
        if (composerIsCurrent(state) && state.pendingSubmission && error.status && error.status < 500) state.pendingSubmission=null;
        if (composerIsCurrent(state) && state.pendingSubmission) outboundNotice('Submission acknowledgement is missing. Retry uses the same key and exact snapshot; check Outbox before sending a new message.');
        else composerError(state,error);
    } finally { if (composerIsCurrent(state)) { state.submitting=false; updateComposerControls(state); renderComposerAttachments(state); } }
}

async function showOutboundList(kind, accountId = null) {
    return showIntegratedOutboundList(kind, accountId);
}
async function deleteOutboundDraft(id) {
    requirePermission('draft');const row=requireOutboundTarget(outboundDraftTargets,id);
    if (!confirm('Delete this draft and its attachments?')) return;
    await api(`/outbound/drafts/${encodeURIComponent(id)}?revision=${row.revision}`,{method:'DELETE'});outboundDraftTargets.delete(String(id));
}
async function outboundAction(id,action,options={}) {
    requirePermission('send');const row=requireOutboundTarget(outboundOutboxTargets,id);
    const actions=['cancel','retry','resume','resolve','filing/retry'];
    if (!actions.includes(action)) throw new Error('Unknown outbox operation.');
    let body={};
    if (action==='resolve') {
        if (row.status!=='delivery_unknown' || !['assume_accepted','retry'].includes(options.decision)) throw new Error('Refresh the unknown submission first.');
        if (!confirm(options.decision==='retry' ? 'The original SMTP attempt may have been accepted. Explicitly queue a new attempt despite the duplicate-delivery risk?' : 'Assume the original SMTP attempt was accepted? Verify with the provider if possible.')) return;
        body={decision:options.decision,acknowledge_duplicate_risk:true};
    }
    if (action==='retry') {
        if ((!row.retryable && !(row.status==='accepted' && Object.keys(row.refused || {}).length)) || row.status==='delivery_unknown' || row.refused_retry_id) throw new Error('This result cannot be safely retried.');
        const refused=Object.keys(row.refused || {});
        if (refused.length) {
            const choice=prompt('Retry only these refused recipients (comma separated):',refused.join(', '));if (choice===null) return;
            body.recipients=parseComposerRecipients(choice);
            if (!body.recipients.length || body.recipients.some(recipient => !refused.includes(recipient))) throw new Error('Only refused recipients can be selected.');
        }
    }
    const navigation=outboundNavigationSnapshot();
    await api(`/outbound/outbox/${encodeURIComponent(id)}/${action}`,{method:'POST',body:JSON.stringify(body)});
    if (navigation.kind==='outbox' && outboundNavigationCurrent(navigation)) await showOutboundList('outbox');
}

async function showSmtpSettings(accountId, composeOptions = null) {
    requirePermission('manage_accounts');const id=requireOutboundAccount(accountId);
    return openAccountSettings(id,{tab:'smtp',composeOptions});
}

async function renderSmtpSettingsPanel(accountId, panel, context) {
    requirePermission('manage_accounts');const id=requireOutboundAccount(accountId),generation=clientLifecycleGeneration;
    const capture=accounts.find(account => Number(account.id)===id)?.source_kind==='smtp_capture';
    if (!context.isCurrent()) return;
    const token=++outboundSmtpToken;
    const alive=() => generation===clientLifecycleGeneration && token===outboundSmtpToken && context.isCurrent();
    const loading = document.createElement('p'); loading.className = 'p-4 text-sm text-gray-300'; loading.setAttribute('role', 'status'); loading.textContent = 'Loading saved settings…'; panel.replaceChildren(loading);
    let settings;
    try { settings=await api(`/outbound/accounts/${id}/smtp`); }
    catch (error) {
        if (!alive() || isAbortError(error)) return;
        loading.textContent = 'Settings unavailable: ' + error.message;
        const retry=document.createElement('button');retry.id='smtpRetry';retry.type='button';retry.className='m-4 px-3 py-2 bg-gray-800 rounded';retry.textContent='Retry';
        retry.onclick=()=>{if (alive()) return renderSmtpSettingsPanel(id,panel,context).catch(error=>{if (alive() && !isAbortError(error)) loading.textContent='Settings unavailable: '+error.message;});};
        panel.append(retry);return;
    }
    if (!alive()) return;
    loading.remove();
    const form=document.createElement('form');form.className='p-3 space-y-3 overflow-y-auto';
    form.innerHTML=`${outboundField('SMTP host','smtpHost')}<div class="grid sm:grid-cols-2 gap-3">${outboundField('Port','smtpPort','number')}<label class="text-sm">Transport<select id="smtpTls" class="block w-full bg-gray-800 rounded px-3 py-2"><option value="ssl">TLS from connection (SSL)</option><option value="starttls">Require STARTTLS</option><option value="loopback">Loopback test server only</option></select></label></div>
        <label class="text-sm">Authentication<select id="smtpAuth" class="block w-full bg-gray-800 rounded px-3 py-2"><option value="password">Separate SMTP password</option><option value="none">No authentication</option>${capture ? '' : '<option value="imap">Reuse IMAP authentication (OAuth or password)</option>'}</select></label>
        ${outboundField('Username','smtpUsername')}${outboundField('SMTP password (blank keeps saved secret)','smtpPassword','password')}${outboundField('Timeout in seconds','smtpTimeout','number')}
        <p id="smtpCredentialStatus" class="text-xs text-gray-400"></p><fieldset class="space-y-2"><legend class="text-sm">Sender identities</legend><p class="text-xs text-gray-400">The identity ID is used in API-key sender scopes. Each identity has its own address, display name and plain-text signature.</p><div id="smtpIdentityRows" class="space-y-3"></div><button id="smtpAddIdentity" type="button" class="px-3 py-2 bg-gray-800 rounded text-sm">Add sender identity</button></fieldset>
        ${capture ? '<p class="text-xs text-gray-400">Outgoing SMTP uses its own credentials. This test account has no IMAP connection or remote Sent filing. Delivery results are available in Outbox.</p>' : `<label class="flex gap-2 text-sm"><input id="smtpSentEnabled" type="checkbox">File accepted messages into Sent</label>${outboundField('Exact Sent mailbox name','smtpSentFolder')}
        <label class="block text-sm">Sent IMAP transport<select id="smtpSentTls" class="block w-full bg-gray-800 rounded px-3 py-2"><option value="ssl">TLS from connection (SSL)</option><option value="starttls">Require STARTTLS</option><option value="loopback">Loopback test server only</option></select></label>`}
        <p class="text-xs text-gray-400">Connection test sends no message.</p><p id="smtpStatus" role="status" class="text-xs text-gray-300"></p>
        <div class="flex gap-2"><button id="smtpSave" type="submit" class="px-3 py-2 bg-vault-700 rounded">Save settings</button><button id="smtpTest" type="button" class="px-3 py-2 bg-gray-800 rounded">Test saved connection</button></div>`;
    panel.append(form);
    const field=nodeId=>form.querySelector('#'+nodeId);
    let saving=false,testing=false;
    let composeButton = null;
    if (context.composeOptions) {
        composeButton = document.createElement('button'); composeButton.type = 'button'; composeButton.id = 'smtpCompose'; composeButton.className = 'hidden px-3 py-2 bg-vault-700 rounded'; composeButton.textContent = 'Open new message';
        composeButton.onclick = () => {if (alive() && !saving) context.openComposer().catch(outboundFail);}; form.append(composeButton);
    }
    const defaults={host:'',port:465,tls:'ssl',auth:'password',username:'',timeout:30,sent_folder:'Sent',sent_tls:'ssl',...settings};
    for (const [key,node] of [['host','smtpHost'],['port','smtpPort'],['tls','smtpTls'],['auth','smtpAuth'],['username','smtpUsername'],['timeout','smtpTimeout'],['sent_folder','smtpSentFolder'],['sent_tls','smtpSentTls']]) if (field(node)) field(node).value=defaults[key];
    const identityRows=[];let identitySequence=0;
    const addIdentity = identity => {
        if (identityRows.length>=20) return;
        const sequence=identitySequence++,row=document.createElement('fieldset');row.className='p-3 border border-gray-700 rounded space-y-2';
        row.innerHTML=`<div class="grid sm:grid-cols-2 gap-3">${outboundField('Identity ID',`smtpIdentityId_${sequence}`)}${outboundField('Sender address',`smtpIdentityAddress_${sequence}`,'email')}</div>${outboundField('Display name',`smtpIdentityName_${sequence}`)}<label class="block text-sm">Plain-text signature<textarea id="smtpIdentitySignature_${sequence}" rows="2" class="mt-1 w-full bg-gray-800 border border-gray-700 rounded px-3 py-2"></textarea></label><button id="smtpIdentityRemove_${sequence}" type="button" class="px-3 py-2 text-sm text-gray-300">Remove identity</button>`;
        field('smtpIdentityRows').append(row);
        const fields={id:field(`smtpIdentityId_${sequence}`),address:field(`smtpIdentityAddress_${sequence}`),name:field(`smtpIdentityName_${sequence}`),signature:field(`smtpIdentitySignature_${sequence}`)};
        for (const [key,input] of Object.entries(fields)) input.value=identity?.[key] || (key==='id'?'sender'+(sequence+1):'');
        identityRows.push(fields);
        field(`smtpIdentityRemove_${sequence}`).onclick=()=>{if (!alive() || saving || !identityRows.includes(fields)) return;identityRows.splice(identityRows.indexOf(fields),1);row.querySelectorAll('input,textarea').forEach(input=>input.value='');row.remove();field('smtpAddIdentity').disabled=identityRows.length>=20;context.onDirty();};
        field('smtpAddIdentity').disabled=identityRows.length>=20;
    };
    for (const identity of settings.identities?.length ? settings.identities : [{id:'primary',address:capture ? '' : accounts.find(account => Number(account.id)===id)?.imap_user || '',name:'',signature:''}]) addIdentity(identity);
    field('smtpAddIdentity').onclick=()=>{if (!alive() || saving || identityRows.length>=20) return;addIdentity();context.onDirty();};
    if (field('smtpSentEnabled')) field('smtpSentEnabled').checked=Boolean(settings.sent_enabled);
    field('smtpCredentialStatus').textContent=settings.credential_configured ? 'A separate SMTP credential is configured.' : 'No separate SMTP credential is configured.';
    form.onsubmit=async event => {
        event.preventDefault();if (!alive() || saving || testing) return;
        let disabledControls;
        try {
            requirePermission('manage_accounts');requireOutboundAccount(id);
            const auth=field('smtpAuth').value;
            if (capture && auth==='imap') throw new Error('SMTP test accounts require separate outgoing authentication.');
            if (auth==='imap' && !confirm('Explicitly authorize SMTP to reuse this account’s IMAP authentication (OAuth or password)?')) return;
            if (!identityRows.length) throw new Error('Add at least one sender identity.');
            const payload={host:field('smtpHost').value.trim(),port:Number(field('smtpPort').value),tls:field('smtpTls').value,auth,username:field('smtpUsername').value.trim(),timeout:Number(field('smtpTimeout').value),identities:identityRows.map(fields=>Object.fromEntries(Object.entries(fields).map(([key,input])=>[key,key==='signature'?input.value:input.value.trim()]))),sent_enabled:capture ? false : field('smtpSentEnabled').checked};
            if (!capture) Object.assign(payload,{sent_folder:field('smtpSentFolder').value,sent_tls:field('smtpSentTls').value});
            const password=field('smtpPassword').value;if (password) payload.password=password;
            saving=true;disabledControls=[...form.querySelectorAll('input,textarea,select,button')].map(node=>[node,node.disabled]);
            for (const [node] of disabledControls) node.disabled=true;
            context.setBusy(true);field('smtpStatus').textContent='Saving settings…';
            await api(`/outbound/accounts/${id}/smtp`,{method:'PUT',body:JSON.stringify(payload)});
            if (alive()) {field('smtpPassword').value='';field('smtpStatus').textContent='Settings saved. Use Test saved connection to verify the server.';context.onSaved(payload);composeButton?.classList.remove('hidden');}
        } catch (error) {if (alive() && !isAbortError(error)) field('smtpStatus').textContent=error.message;}
        finally {if (saving) {saving=false;context.setBusy(false);if (alive()) for (const [node,disabled] of disabledControls) node.disabled=disabled;}}
    };
    field('smtpTest').onclick=async () => {
        if (!alive() || saving || testing) return;
        const button = field('smtpTest'),saveButton=field('smtpSave'),saveDisabled=saveButton.disabled;testing=true;saveButton.disabled=true;
        button.disabled = true; button.setAttribute('aria-busy', 'true'); button.textContent = 'Testing…'; field('smtpStatus').textContent = 'Testing the saved SMTP connection…';
        try {requirePermission('manage_accounts');requireOutboundAccount(id);const result=await api(`/outbound/accounts/${id}/smtp/test`,{method:'POST'});if (alive()) field('smtpStatus').textContent=result.message || 'Saved SMTP connection verified; no message was sent.';}
        catch (error) {if (alive() && !isAbortError(error)) field('smtpStatus').textContent=error.message;}
        finally {testing=false;if (alive()) {button.disabled = false;button.removeAttribute('aria-busy');button.textContent = 'Test saved connection';saveButton.disabled=saveDisabled;}}
    };
}

window.addEventListener('beforeunload',event => {
    if (outboundComposer?.dirty || outboundComposer?.uploading || outboundComposer?.pendingTasks || outboundComposer?.pendingSubmission || outboundComposer?.submitting) {event.preventDefault();event.returnValue='';}
});
window.addEventListener('popstate',() => {
    if (outboundHistoryCleanup) {const cleanup=outboundHistoryCleanup;outboundHistoryCleanup=null;cleanup.resolve();return;}
    const state=outboundComposer;
    if (!state?.historyGuard) return;
    state.historyGuard=false;
    closeComposer().then(closed => {if (!closed && composerIsCurrent(state)) armComposerHistory(state);}).catch(error => {composerError(state,error);if (composerIsCurrent(state)) armComposerHistory(state);});
});
