import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const read = name => readFileSync(new URL(`../ogygia/static/src/js/${name}.js`, import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
async function until(predicate) { for (let index = 0; index < 30 && !predicate(); index++) await tick(); assert.ok(predicate(), 'Expected async boundary was not reached'); }

function harness(grants = ['read'], scope = [1], handler = () => ({})) {
    const elements = new Map(), calls = [], prompts = [], statuses = [], listeners = [];
    const nodes = [];
    const make = tag => {
        const classes = new Set(), attributes = new Map();
        const node = { tagName: tag.toUpperCase(), value: '', textContent: '', style: {}, dataset: {},
            children: [], files: [], disabled: false, checked: false,
            classList: { add: name => classes.add(name), remove: name => classes.delete(name), contains: name => classes.has(name),
                toggle(name, on) { const enabled = on ?? !classes.has(name); if (enabled) classes.add(name); else classes.delete(name); return enabled; } },
            append(...children) { for (const child of children) { child.remove(); child.parentElement = this; this.children.push(child); } },
            appendChild(child) { this.append(child); return child; },
            replaceChildren(...children) { for (const child of [...this.children]) child.remove(); this.append(...children); },
            remove() { if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(child => child !== this); this.parentElement = null; },
            addEventListener(name, callback) { this['on' + name] = callback; },
            setAttribute(name, value) { attributes.set(name, value); },
            getAttribute(name) { return attributes.get(name) ?? null; },
            removeAttribute(name) { attributes.delete(name); },
            hasAttribute(name) { return attributes.has(name) || (name === 'data-owner-only' && 'ownerOnly' in this.dataset); },
            toggleAttribute(name, on) { if (on) attributes.set(name, ''); else attributes.delete(name); },
            closest(selector) { let current = this; while (current) { if (selector.startsWith('.') ? current.classList.contains(selector.slice(1)) : current.tagName === selector.toUpperCase()) return current; current = current.parentElement; } return null; },
            focus() {}, click() {}, getBoundingClientRect: () => ({bottom: 0, left: 0, right: 0}),
            querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
            querySelectorAll(selector) { const matches = node => selector.split(',').some(part => { const value = part.trim(); return value.startsWith('#') ? node.id === value.slice(1) : node.tagName === value.toUpperCase(); }); const output = []; const walk = node => { for (const child of node.children) { if (matches(child)) output.push(child); walk(child); } }; walk(this); return output; },
            contains(candidate) { return this === candidate || this.children.some(child => child.contains?.(candidate)); },
        };
        Object.defineProperty(node, 'id', { get() { return this._id; }, set(value) { this._id = value; elements.set(value, this); } });
        Object.defineProperty(node, 'isConnected', { get() { return Boolean(this._root || this.parentElement?.isConnected); } });
        Object.defineProperty(node, 'className', { get() { return [...classes].join(' '); }, set(value) { classes.clear(); for (const name of value.split(/\s+/).filter(Boolean)) classes.add(name); } });
        Object.defineProperty(node, 'innerHTML', { get() { return this._html || ''; }, set(value) { this._html = value; this.replaceChildren(); for (const match of value.matchAll(/<(input|textarea|button|select|div|p)[^>]*\bid="([^"]+)"[^>]*>/g)) { const child = make(match[1]); child.id = match[2]; this.append(child); } } });
        nodes.push(node); return node;
    };
    const body = make('body'); body._root = true;
    const get = id => {
        if (!elements.has(id)) { const node = make('input'); node.id = id; const wrap = make('label'); wrap.append(node); body.append(wrap); }
        return elements.get(id);
    };
    for (const id of ['accountFilter', 'accountsModal', 'accountList', 'accountFormWrap', 'addAccountBtn', 'accountFormTitle', 'acctEditId', 'acctName', 'acctHost', 'acctPort', 'acctUser', 'acctPass', 'acctSsl', 'acctMarkRead', 'acctArchive', 'acctMaxMessages', 'acctSyncFolders', 'acctArchiveMailbox', 'apiKeyFormWrap', 'apiKeyList', 'apiKeyCreated', 'apiKeyValue', 'apiKeyName', 'apiKeyAccounts', 'apiKeyPermRead', 'apiKeyPermSync', 'apiKeyPermWrite', 'viewSubject', 'viewSender', 'viewDate', 'viewAvatar', 'viewRecipients', 'viewAccountBadge', 'flagBtn', 'readBtn', 'viewLabels', 'archiveBtn', 'spamBtn', 'restoreBtn', 'deleteBtn', 'attachmentsBar', 'emptyReader', 'emailViewer', 'emailListPane', 'readingPane']) get(id);
    const formHome = make('div'); formHome.id = 'accountFormHome'; body.append(formHome);
    const imapForm = make('form'); imapForm.id = 'accountImapForm';
    const saveStatus = make('p'); saveStatus.id = 'accountSaveStatus';
    const imapSave=make('button');imapSave.type='submit';imapSave.textContent='Save IMAP settings';
    const imapCancel=make('button');imapCancel.type='button';imapCancel.textContent='Cancel';
    formHome.append(get('accountFormWrap')); get('accountFormWrap').append(get('accountFormTitle'), imapForm);
    for (const id of ['acctIdle','acctIdleStatus','oauthHelp','oauthLink','oauthMode','oauthGmail','oauthOutlook','oauthDisconnect','oauthStatus']) imapForm.append(get(id));
    const policySection = make('div'); policySection.className = 'border-t';
    for (const id of ['acctEditId','acctName','acctHost','acctPort','acctUser','acctPass','acctSsl']) imapForm.append(get(id).closest('label'));
    for (const id of ['acctMarkRead','acctArchive','acctMaxMessages','acctSyncFolders','acctArchiveMailbox']) policySection.append(get(id).closest('label'));
    imapForm.append(policySection, saveStatus, imapSave, imapCancel); get('accountFormWrap').classList.add('hidden');
    for (const id of ['addLabelModal', 'addLabelInput', 'addLabelChips', 'addLabelSuggestions']) get(id);
    get('acctPort').value = '993'; get('acctMaxMessages').value = '200';
    const context = vm.createContext({
        window: { ogygiaNative: null, innerWidth: 1000, addEventListener() {} }, URL, URLSearchParams, AbortController, console,
        crypto: { randomUUID: () => 'test-key' },
        document: { body, activeElement: null, hidden: false, createElement: make, createTextNode: text => make('span'),
            getElementById: id => elements.get(id)?.isConnected ? elements.get(id) : null, querySelector: () => null,
            querySelectorAll: () => nodes.filter(node => node.dataset.permission || node.hasAttribute('data-owner-only')),
            addEventListener: (name, callback) => listeners.push({name, callback}),
        },
        setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
        api: async (path, opts = {}) => { calls.push({path, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null}); return handler(path, opts); },
        apiFetch: async (path, opts = {}) => { calls.push({path, method: opts.method || 'GET', form: opts.body}); return {ok: true, json: async () => handler(path, opts)}; },
        apiDownload: async path => calls.push({path, method: 'DOWNLOAD'}),
        mutateLocalMessage: async (message, suffix, opts = {}) => { calls.push({path: '/messages/' + message.id + suffix, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null}); return {labels: opts.body ? (JSON.parse(opts.body).tags || []).join(',') : '', workspace_revision: message.workspace_revision + 1}; },
        FormData: class { fields = []; append(name, value) { this.fields.push([name, value]); } },
        confirm: text => { prompts.push(text); return context.confirmAnswer ?? true; }, prompt: text => { prompts.push(text); return null; }, alert: text => statuses.push(text),
        isAbortError: error => error?.name === 'AbortError', setStatus: text => statuses.push(text),
        escapeHtml: text => String(text || '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
        acctColor: () => '#aaa', formatDate: value => value, senderInitials: () => 'T', formatSize: value => value,
        perfNow: () => 0, perfLog() {}, usesCompactLayout: () => false,
    });
    vm.runInContext(['state', 'client-permissions', 'workspace', 'accounts', 'outbound', 'account-settings', 'api-keys', 'archive', 'actions', 'bulk', 'folders', 'labels', 'modals', 'viewer', 'export', 'phantom', 'sync'].map(read).join('\n'), context);
    const run = source => vm.runInContext(source, context);
    run(`clientMode='agent'; clientCapabilities=${JSON.stringify({permissions: grants, account_ids: scope})}; accounts=[{id:1,name:'Allowed'}];`);
    context.mountArchiveSettings = async () => {
        const panel=make('section');body.append(panel);context.settingsState={tab:'archive'};
        context.recoveryPanel=panel;
        const view={panel,generation:run('clientLifecycleGeneration'),abort:new AbortController(),status:make('p')};
        context.recoveryView=view;run('archiveView=recoveryView');context.renderArchiveRecovery(view);
    };
    context.loadEmails = async () => {}; context.loadFolders = async () => {}; context.loadLabels = async () => {};
    context.renderEmailList = () => {}; context._renderEmailBody = () => {}; context._revokeRemoteImageUrls = () => {};
    return { context, calls, prompts, statuses, run, get, nodes, body, listeners, find: id => context.document.getElementById(id) };
}

test('forbidden direct actions and modal shortcuts stop before requests or prompts', async () => {
    const ui = harness();
    ui.run('currentEmail={id:1,folder:"INBOX",workspace_revision:2}; currentEmailId=1; selectedIds.add(1); workspaceLastOperation="operation";');
    const actions = [
        'showAccountForm()', 'editAccount(1)', 'saveAccount({preventDefault(){}})', 'confirmDeleteAccount(1)', 'toggleAccountEnabled(1,true)', 'testSavedAccountConnection()', 'detectRemoteFolders()',
        'showCreateApiKeyForm()', 'createApiKey()', 'loadApiKeys()', 'revokeApiKey(2)', 'rotateApiKey(2)', 'editApiKeyGrant(2)', 'deleteApiKey(2)',
        'acctDragStart({})', 'acctDragOver({})', 'acctDrop({})', 'showCreateFolderDialog()', 'createFolder()', 'renameLocalFolder("Work")',
        'renameOrMergeLocalLabel("Work")', 'showAddLabelDialog()', 'applyLabelToEmail()', 'removeLabelFromEmail("Work")', '_quickApplyLabel("Work")',
        'archiveCurrentEmail()', 'showMoveToMenu({})', '_selectMoveTarget("Work")', 'toggleReadStatus()', 'toggleFlag()', 'deleteCurrentEmail()', 'markSpamCurrentEmail()', 'restoreCurrentEmail()',
        'bulkMarkRead(true)', 'bulkLabel()', 'bulkDelete()', 'applyWorkspaceBulk()', 'undoLastBulk()', 'emptyTrash()', 'purgeOldTrash()', 'showPhantomEmails()',
        'showFilterForm()', 'saveFilter({preventDefault(){}})', 'toggleFilter(1,true)', 'confirmDeleteFilter(1)', 'saveCurrentView()', 'stopWorkspaceJob("job")', 'retryWorkspaceJob("job")', 'syncNow()',
        'showWorkspacePanel("remote")', 'showVaultTransferDialog()', 'downloadVaultBackup("backup")', 'refreshVaultList()',
    ];
    for (const action of actions) await assert.rejects(async () => ui.run(action), error => error.status === 403, action);
    assert.equal(ui.calls.length, 0);
    assert.equal(ui.prompts.length, 0);
    // Enter inside the modal reaches the same protected handlers.
    const enter = ui.listeners.find(listener => listener.name === 'keydown').callback;
    ui.context.document.activeElement = {id: 'newFolderName'};
    enter({key: 'Enter'});
    assert.equal(ui.calls.length, 0);
});

test('opening unread mail with read-only access never marks it read or offers edits', async () => {
    const ui = harness(['read'], [1], path => path.endsWith('/content') ? {plain_text_content: 'Fixture'} : {id: 1, account_id: 1, folder: 'INBOX', labels: 'Work', is_read: false, workspace_revision: 2});
    await ui.context.openEmail(1);
    assert.deepEqual(ui.calls.map(call => call.path), ['/messages/1?include_content=false', '/messages/1/content']);
    assert.equal(ui.run('currentEmail.is_read'), false);
    assert.equal(ui.get('flagBtn').classList.contains('hidden'), true);
    assert.equal(ui.get('readBtn').classList.contains('hidden'), true);
    assert.equal(ui.get('deleteBtn').classList.contains('hidden'), true);
    assert.doesNotMatch(ui.get('viewLabels').innerHTML, /removeLabelFromEmail/);
});

test('global keyboard actions observe current grants and Trash uses purge permission', () => {
    const ui = harness(['manage_keys']);
    ui.run('currentEmail={id:1,workspace_revision:1}; currentEmailId=1; emails=[{id:1},{id:2}];');
    let reads = 0; ui.context.loadEmails = () => { reads++; };
    const keyboard = ui.listeners.at(-1).callback;
    for (const key of ['j', 'k', 'r', 'e']) keyboard({key, target: {tagName: 'DIV'}});
    assert.equal(reads, 0);
    assert.equal(ui.calls.length, 0);
    const purge = harness(['read', 'purge']);
    purge.run('currentFolder="INBOX"; currentEmail={id:1,folder:"Trash",workspace_revision:1};');
    purge.context.renderEmailViewer(purge.run('currentEmail'));
    assert.equal(purge.get('deleteBtn').dataset.permission, 'purge');
    assert.equal(purge.get('deleteBtn').classList.contains('hidden'), false);
    assert.equal(purge.get('deleteBtn').hasAttribute('data-permission-denied'), false);
});

test('account connection feedback is visible while pending, rejects duplicate taps and ignores closed/replaced forms', async () => {
    let release;
    const ui = harness(['manage_accounts'], [1,2], () => new Promise(resolve => release = resolve));
    ui.run("accounts=[{id:1,name:'Allowed'},{id:2,name:'Other allowed'}];");
    ui.context.showAccountForm({id:1,name:'Allowed'});
    const pending = ui.context.testSavedAccountConnection();
    assert.equal(ui.get('testSavedAccountConnectionBtn').disabled, true);
    assert.match(ui.get('accountConnectionStatus').textContent, /Testing/);
    await ui.context.testSavedAccountConnection();assert.equal(ui.calls.length,1);
    ui.context.showAccountForm({id:2,name:'Other'});release({folders:['INBOX']});await pending;
    assert.match(ui.get('accountConnectionStatus').textContent, /Save edits/);
    assert.equal(ui.get('testSavedAccountConnectionBtn').disabled,false);
    const closed = ui.context.testSavedAccountConnection();ui.context.hideAccountForm();release({folders:['INBOX']});await closed;
    assert.match(ui.get('accountConnectionStatus').textContent, /Testing/);
});

test('remote owner settings support older servers and leave browser grants on the vault host', async () => {
    const ui = harness([], null, path => path === '/accounts' ? {accounts:[{id:1,name:'Allowed'}]} : {});
    ui.run("clientMode='remote'");
    await ui.context.showAccountForm({id:1,name:'Allowed'});
    assert.equal(ui.get('acctIdle').disabled, true);
    assert.equal(ui.get('oauthGmail').classList.contains('hidden'), true);
    await ui.context.changeMailAuth('gmail');
    assert.equal(ui.calls.length, 0);
    await ui.context.saveAccount({preventDefault() {}});
    assert.equal(ui.calls.find(c => c.path.endsWith('/settings')).body.idle_enabled, undefined);
    await ui.context.showAccountForm({id:1,name:'Allowed',idle_enabled:false,oauth_provider:'gmail'});
    assert.equal(ui.get('acctIdle').disabled, false);
    assert.equal(ui.get('acctPass').disabled, true);
    assert.equal(ui.get('oauthDisconnect').classList.contains('hidden'), true);
});

test('the owner can connect OAuth, save IDLE and disconnect without writing token data', async () => {
    const ui = harness([], null, path => {
        if (path.endsWith('/oauth/start')) return {url:'https://accounts.google.com/',flow:'fixture'};
        if (path.endsWith('/oauth/finish')) return {status:'connected'};
        if (path === '/accounts') return {accounts:[{id:1,name:'Allowed'}]};
        return {};
    });
    ui.run("clientMode='local'");
    ui.context.setTimeout = fn => setImmediate(fn);
    await ui.context.showAccountForm({id:1,imap_user:'owner@example.test',imap_host:'imap.gmail.com'});
    await ui.context.changeMailAuth('gmail');
    assert.match(ui.get('oauthMode').textContent, /Gmail OAuth connected/);
    assert.equal(ui.get('acctPass').disabled, true);
    assert.equal(ui.get('oauthLink').classList.contains('hidden'), true);
    ui.get('acctIdle').checked = true;
    await ui.context.saveAccount({preventDefault() {}});
    const settings = ui.calls.find(call => call.path.endsWith('/settings'));
    assert.equal(settings.body.idle_enabled, true);
    assert.equal(settings.body.imap_pass, undefined);
    await ui.context.changeMailAuth('');
    assert.equal(ui.get('acctPass').disabled, false);
    assert.equal(ui.get('acctIdle').checked, false);
    assert.equal(ui.calls.some(call => call.method === 'DELETE' && call.path.endsWith('/oauth')), true);
});

test('failed saved account test displays its error inside the form and restores its button', async () => {
    const ui = harness(['manage_accounts'], [1], () => {throw new Error('Fixture offline');});
    ui.context.showAccountForm({id:1,name:'Allowed'});await ui.context.testSavedAccountConnection();
    assert.match(ui.get('accountConnectionStatus').textContent,/IMAP connection failed: Fixture offline/);
    assert.equal(ui.get('testSavedAccountConnectionBtn').disabled,false);
    assert.equal(ui.get('testSavedAccountConnectionBtn').textContent,'Test saved connection');
});

test('account connection and import policy grants load and save independently', async () => {
    for (const grant of ['manage_accounts', 'manage_sync']) {
        const ui = harness([grant], [1], path => path.endsWith('/settings') ? {id: 1, name: 'Allowed', imap_host: 'imap.example.test', imap_user: 'fixture', imap_port: 993} : path.endsWith('/sync-policy') ? {max_messages: 70, sync_folders: 'INBOX', sync_mark_read: true, sync_archive: true} : {accounts: [{id: 1, name: 'Allowed'}]});
        await ui.context.editAccount(1);
        assert.deepEqual(ui.calls.map(call => call.path), ['/accounts/1/' + (grant === 'manage_accounts' ? 'settings' : 'sync-policy')]);
        assert.equal(ui.get('acctHost').disabled, grant !== 'manage_accounts');
        assert.equal(ui.get('acctMaxMessages').disabled, grant !== 'manage_sync');
        assert.equal(ui.get('accountTabSmtp').classList.contains('hidden'), grant !== 'manage_accounts');
        await ui.context.saveAccount({preventDefault() {}});
        const writes = ui.calls.filter(call => call.method === 'PUT');
        assert.equal(writes.length, 1);
        assert.equal(writes[0].path, '/accounts/1/' + (grant === 'manage_accounts' ? 'settings' : 'sync-policy'));
        assert.equal(writes[0].body.sync_mark_read, undefined);
        assert.equal(writes[0].body.sync_archive, undefined);
        assert.equal(writes[0].body.idle_enabled, undefined);
        assert.equal(ui.calls.some(call => call.path.endsWith('/remote-write')), false);
        assert.equal(ui.calls.some(call => /^\/(messages|labels|folders|views|events)/.test(call.path)), false);
        assert.ok(ui.find('accountSettingsDialog'));assert.equal(ui.get('accountSaveStatus').textContent,'IMAP settings saved.');
    }
});

test('the shared account dialog keeps unsaved IMAP and SMTP data while switching its ordered tabs', async () => {
    const ui = harness(['manage_accounts','manage_sync'], [1], path => path.endsWith('/settings')
        ? {id:1,name:'Allowed',imap_host:'saved-imap.example.test',imap_user:'fixture'}
        : path.endsWith('/sync-policy') ? {max_messages:70,sync_folders:'INBOX'}
        : {host:'saved-smtp.example.test',identities:[{id:'primary',address:'fixture@example.test'}]});
    await ui.context.editAccount(1);
    const state = ui.run('accountSettingsState'), dialog = ui.find('accountSettingsDialog'), form = ui.get('accountFormWrap');
    assert.deepEqual(state.tabs.imap.parentElement.children.map(node=>node.textContent),['Receive (IMAP)','Send (SMTP)']);
    assert.equal(ui.get('accountTabImap').getAttribute('aria-selected'),'true');assert.equal(form.parentElement,ui.get('accountImapPanel'));
    ui.get('acctHost').value='unsaved-imap.example.test';ui.get('acctPass').value='unsaved-imap-secret';ui.get('accountImapPanel').oninput();
    await ui.get('accountTabSmtp').onclick();
    assert.equal(ui.get('accountTabSmtp').getAttribute('aria-selected'),'true');assert.equal(ui.get('accountImapPanel').classList.contains('hidden'),true);
    ui.get('smtpHost').value='unsaved-smtp.example.test';ui.get('smtpPassword').value='unsaved-smtp-secret';ui.get('accountSmtpPanel').oninput();
    await ui.get('accountTabImap').onclick();await ui.get('accountTabSmtp').onclick();
    assert.equal(ui.find('accountSettingsDialog'),dialog);assert.equal(ui.get('accountFormWrap'),form);assert.equal(ui.find('smtpDialog'),null);
    assert.equal(ui.get('acctHost').value,'unsaved-imap.example.test');assert.equal(ui.get('acctPass').value,'unsaved-imap-secret');
    assert.equal(ui.get('smtpHost').value,'unsaved-smtp.example.test');assert.equal(ui.get('smtpPassword').value,'unsaved-smtp-secret');
    assert.equal(state.dirty.imap,true);assert.equal(state.dirty.smtp,true);
    assert.deepEqual(ui.calls.map(call=>call.path),['/accounts/1/settings','/accounts/1/sync-policy','/outbound/accounts/1/smtp']);
    assert.equal(ui.calls.every(call=>call.method==='GET'),true);assert.deepEqual(ui.prompts,[]);
});

test('account settings deny foreign accounts and retained SMTP tabs after permission narrowing before requests', async () => {
    const ui = harness(['manage_sync']);
    await assert.rejects(ui.context.editAccount(2),error=>error.status===403);
    await assert.rejects(ui.context.showAccountForm({id:2,name:'Outside scope'}),error=>error.status===403);
    assert.equal(ui.find('accountSettingsDialog'),null);assert.deepEqual(ui.calls,[]);
    await ui.context.showAccountForm({id:1,name:'Allowed'});const state=ui.run('accountSettingsState');
    await assert.rejects(ui.context.selectAccountSettingsTab(state,'smtp'),error=>error.status===403);assert.deepEqual(ui.calls,[]);
    ui.run("clientCapabilities.permissions=['manage_accounts'];");
    await ui.context.selectAccountSettingsTab(state,'smtp');const count=ui.calls.length;
    ui.run('clientCapabilities.permissions=[];');
    await assert.rejects(ui.context.selectAccountSettingsTab(state,'smtp'),error=>error.status===403);
    await assert.rejects(ui.context.saveAccount({preventDefault(){}}),error=>error.status===403);assert.equal(ui.calls.length,count);
});

test('a stale IMAP settings load cannot replace a newer legitimately scoped account dialog', async () => {
    let release;
    const ui=harness(['manage_accounts'],[1,2],async path=>{
        if(path==='/accounts/1/settings') {await new Promise(resolve=>release=resolve);return {name:'Old allowed',imap_host:'stale-imap.example.test'};}
        return {name:'Other allowed',imap_host:'current-imap.example.test'};
    });
    ui.run("accounts=[{id:1,name:'Allowed'},{id:2,name:'Other allowed'}];");
    const first=ui.context.editAccount(1);await until(()=>release);const old=ui.run('accountSettingsState');
    await ui.context.editAccount(2);release();await first;
    assert.equal(old.abort.signal.aborted,true);assert.equal(ui.run('accountSettingsState.accountId'),2);
    assert.equal(ui.get('acctHost').value,'current-imap.example.test');assert.equal(ui.get('acctName').value,'Other allowed');
    assert.deepEqual(ui.calls.map(call=>call.path),['/accounts/1/settings','/accounts/2/settings']);
});

test('dirty account close preserves both forms when declined and scrubs credentials when accepted', async () => {
    const ui=harness(['manage_accounts'],[1],()=>({host:'smtp.example.test'}));
    await ui.context.showAccountForm({id:1,name:'Allowed'});ui.get('acctPass').value='unsaved-imap-secret';ui.get('accountImapPanel').onchange();
    await ui.get('accountTabSmtp').onclick();ui.get('smtpPassword').value='unsaved-smtp-secret';ui.get('accountSmtpPanel').oninput();
    const dialog=ui.find('accountSettingsDialog'),smtpPassword=ui.get('smtpPassword');ui.context.confirmAnswer=false;
    assert.equal(ui.context.hideAccountForm(),false);assert.equal(ui.find('accountSettingsDialog'),dialog);assert.equal(smtpPassword.value,'unsaved-smtp-secret');
    assert.match(ui.prompts[0],/Discard unsaved account settings/);assert.equal(ui.get('acctPass').value,'unsaved-imap-secret');
    ui.context.confirmAnswer=true;assert.equal(ui.context.hideAccountForm(),true);assert.equal(ui.find('accountSettingsDialog'),null);
    assert.equal(ui.get('accountFormWrap').parentElement,ui.get('accountFormHome'));assert.equal(ui.get('accountFormWrap').classList.contains('hidden'),true);
    assert.equal(ui.get('acctPass').value,'');assert.equal(smtpPassword.value,'');assert.equal(ui.calls.length,1);
});

test('pending IMAP save freezes controls, rejects duplicate saves and waits before closing the shared dialog', async () => {
    let release;
    const ui=harness(['manage_accounts'],[1],async(path,opts)=>{
        if(opts.method==='PUT')await new Promise(resolve=>release=resolve);
        return {accounts:[{id:1,name:'Allowed'}]};
    });
    await ui.context.showAccountForm({id:1,name:'Allowed'});ui.get('acctPass').value='new-imap-secret';ui.get('accountImapPanel').oninput();
    const pending=ui.context.saveAccount({preventDefault(){}});await until(()=>release);
    assert.equal(ui.get('acctHost').disabled,true);assert.equal(ui.get('acctMaxMessages').disabled,true);assert.equal(ui.run('accountSettingsState.busy'),1);
    assert.equal(ui.context.closeAccountSettings(),false);assert.match(ui.get('accountSettingsStatus').textContent,/Wait for the settings save/);assert.deepEqual(ui.prompts,[]);
    await ui.context.saveAccount({preventDefault(){}});assert.equal(ui.calls.filter(call=>call.method==='PUT').length,1);
    release({});await pending;
    assert.equal(ui.run('accountSettingsState.busy'),0);assert.equal(ui.run('accountSettingsState.dirty.imap'),false);
    assert.equal(ui.get('acctHost').disabled,false);assert.equal(ui.get('acctMaxMessages').disabled,true);assert.equal(ui.get('acctPass').value,'');
    assert.equal(ui.get('accountSaveStatus').textContent,'IMAP settings saved.');assert.ok(ui.find('accountSettingsDialog'));
    assert.deepEqual(ui.calls.map(call=>call.path),['/accounts/1/settings','/client/bootstrap']);assert.equal(ui.calls[0].body.imap_pass,'new-imap-secret');
    assert.equal(ui.context.closeAccountSettings(),true);assert.deepEqual(ui.prompts,[]);
});

test('a late IMAP save after session teardown cannot refill or refresh a new account dialog', async () => {
    let release;
    const ui=harness(['manage_accounts'],[1,2],async(path,opts)=>{if(opts.method==='PUT')await new Promise(resolve=>release=resolve);return {};});
    ui.run("accounts=[{id:1,name:'Allowed'},{id:2,name:'Other allowed'}];");
    await ui.context.showAccountForm({id:1,name:'Allowed'});const old=ui.run('accountSettingsState');
    const pending=ui.context.saveAccount({preventDefault(){}});await until(()=>release);ui.run('clientLifecycleGeneration++;resetOutboundSession();');
    await ui.context.showAccountForm({id:2,name:'Other allowed',imap_host:'new-imap.example.test'});release();await pending;
    assert.equal(old.busy,0);assert.equal(old.abort.signal.aborted,true);assert.equal(ui.run('accountSettingsState.accountId'),2);
    assert.equal(ui.get('acctHost').value,'new-imap.example.test');assert.equal(ui.get('accountSaveStatus').textContent,'');
    assert.deepEqual(ui.calls.map(call=>call.path),['/accounts/1/settings']);
});

test('reopening after pending IMAP save teardown restores static buttons and each new session permission scope', async () => {
    for (const grant of ['owner','manage_accounts','manage_sync']) {
        let release;
        const ui=harness(['manage_accounts'],[1,2],async(path,opts)=>{if(opts.method==='PUT')await new Promise(resolve=>release=resolve);return {};});
        ui.run("clientMode='local';accounts=[{id:1,name:'Allowed'},{id:2,name:'Other allowed'}];");
        await ui.context.showAccountForm({id:1,name:'Allowed'});
        const buttons=ui.get('accountImapForm').querySelectorAll('button'),save=buttons.find(node=>node.textContent==='Save IMAP settings'),cancel=buttons.find(node=>node.textContent==='Cancel');
        const pending=ui.context.saveAccount({preventDefault(){}});await until(()=>release);assert.equal(save.disabled,true);assert.equal(cancel.disabled,true);
        ui.run(`clientLifecycleGeneration++;resetOutboundSession();clientMode='${grant==='owner'?'local':'agent'}';clientCapabilities.permissions=${JSON.stringify(grant==='owner'?[]:[grant])};`);
        await ui.context.showAccountForm({id:2,name:'Other allowed'});
        for (const finishing of [false,true]) {
            if (finishing) {release();await pending;}
            assert.equal(save.disabled,false,grant);assert.equal(cancel.disabled,false,grant);
            assert.equal(ui.get('acctHost').disabled,grant==='manage_sync',grant);assert.equal(ui.get('acctMaxMessages').disabled,grant==='manage_accounts',grant);
            assert.equal(ui.get('acctRemoteWrite').disabled,grant!=='owner',grant);assert.equal(ui.run('accountSettingsState.accountId'),2);
        }
    }
});

test('folder detection completed during IMAP save cannot overwrite the frozen folder snapshot or clear its pending dirty state', async () => {
    let releaseDetect,releaseSave;
    const ui=harness(['manage_accounts','manage_sync','sync'],[1],async(path,opts)=>{
        if(path.endsWith('/remote-folders')) {await new Promise(resolve=>releaseDetect=resolve);return {folders:['INBOX','DetectedFolder']};}
        if(path.endsWith('/settings') && opts.method==='PUT')await new Promise(resolve=>releaseSave=resolve);
        return {accounts:[{id:1,name:'Allowed'}]};
    });
    await ui.context.showAccountForm({id:1,name:'Allowed',sync_folders:'INBOX'});
    const detection=ui.context.detectRemoteFolders();await until(()=>releaseDetect);
    ui.get('acctSyncFolders').value='INBOX, UserEdit';ui.get('accountImapPanel').oninput();
    const save=ui.context.saveAccount({preventDefault(){}});await until(()=>releaseSave);releaseDetect();await detection;
    assert.equal(ui.get('acctSyncFolders').value,'INBOX, UserEdit');assert.equal(ui.run('accountSettingsState.dirty.imap'),true);assert.equal(ui.run('accountSettingsState.busy'),1);
    assert.equal(ui.statuses.some(status=>status.startsWith('Detected ')),false);
    releaseSave();await save;
    assert.equal(ui.calls.find(call=>call.path.endsWith('/sync-policy') && call.method==='PUT').body.sync_folders,'INBOX, UserEdit');
    assert.equal(ui.get('acctSyncFolders').value,'INBOX, UserEdit');assert.equal(ui.run('accountSettingsState.dirty.imap'),false);
});

test('IMAP Retry and tab revisits share one pending load before preserving later field edits', async () => {
    let attempts=0,releaseRetry;
    const ui=harness(['manage_accounts'],[1],async path=>{
        if(path.endsWith('/settings')) {if(++attempts===1)throw Error('Temporary IMAP failure');await new Promise(resolve=>releaseRetry=resolve);return {name:'Recovered account',imap_host:'recovered-imap.example.test'};}
        return {host:'saved-smtp.example.test'};
    });
    await ui.context.editAccount(1);const panel=ui.get('accountImapPanel'),retry=panel.children.find(node=>node.textContent==='Retry');assert.ok(retry);
    retry.onclick();await until(()=>releaseRetry);const firstPromise=ui.run('accountSettingsState.imapPromise');assert.ok(firstPromise);
    await ui.get('accountTabSmtp').onclick();const revisited=ui.get('accountTabImap').onclick();await tick();
    assert.equal(attempts,2);assert.equal(ui.run('accountSettingsState.imapPromise'),firstPromise);
    releaseRetry();await revisited;await firstPromise;
    ui.get('acctName').value='User edit after recovery';panel.oninput();
    await ui.get('accountTabSmtp').onclick();await ui.get('accountTabImap').onclick();await tick();
    assert.equal(attempts,2);assert.equal(ui.get('acctName').value,'User edit after recovery');assert.equal(ui.run('accountSettingsState.dirty.imap'),true);
});

test('automatic IMAP recovery removes its old error and retained Retry cannot detach the shared static form', async () => {
    let attempts=0;
    const ui=harness(['manage_accounts'],[1],path=>{
        if(path.endsWith('/settings')) {if(++attempts===1)throw Error('Temporary IMAP read error');return {name:'Recovered account',imap_host:'recovered-imap.example.test'};}
        return {host:'saved-smtp.example.test'};
    });
    await ui.context.editAccount(1);
    const panel=ui.get('accountImapPanel'),form=ui.get('accountFormWrap'),oldRetry=panel.children.find(node=>node.textContent==='Retry');assert.ok(oldRetry);
    assert.match(panel.children[0].textContent,/Temporary IMAP read error/);
    await ui.get('accountTabSmtp').onclick();await ui.get('accountTabImap').onclick();
    assert.equal(attempts,2);assert.equal(oldRetry.isConnected,false);assert.equal(panel.children.length,1);assert.equal(panel.children[0],form);
    assert.equal(ui.find('accountFormWrap'),form);assert.equal(form.isConnected,true);assert.equal(ui.get('acctHost').value,'recovered-imap.example.test');
    const calls=ui.calls.length;oldRetry.onclick();await tick();
    assert.equal(ui.calls.length,calls);assert.equal(ui.find('accountFormWrap'),form);assert.equal(form.parentElement,panel);
    assert.equal(ui.context.closeAccountSettings(),true);assert.equal(form.parentElement,ui.get('accountFormHome'));assert.equal(form.isConnected,true);
    await ui.context.showAccountForm({id:1,name:'Reopened account',imap_host:'reopened-imap.example.test'});oldRetry.onclick();await tick();
    assert.equal(ui.find('accountFormWrap'),form);assert.equal(form.parentElement,ui.get('accountImapPanel'));assert.equal(form.isConnected,true);
    assert.equal(ui.get('acctHost').value,'reopened-imap.example.test');assert.equal(ui.calls.length,calls);assert.equal(ui.context.closeAccountSettings(),true);
    assert.equal(form.isConnected,true);assert.deepEqual(ui.prompts,[]);
});

test('SMTP Retry recovers within the shared account dialog while preserving unsaved IMAP settings', async () => {
    let attempts=0;
    const ui=harness(['manage_accounts'],[1],path=>{if(path.endsWith('/smtp') && ++attempts===1)throw Error('Temporary SMTP failure');return {host:'recovered-smtp.example.test'};});
    await ui.context.showAccountForm({id:1,name:'Allowed'});ui.get('acctName').value='Unsaved retained name';ui.get('acctPass').value='unsaved-imap-secret';ui.get('accountImapPanel').oninput();
    await ui.get('accountTabSmtp').onclick();await ui.get('accountTabImap').onclick();await ui.get('accountTabSmtp').onclick();assert.equal(attempts,1);
    await ui.get('smtpRetry').onclick();assert.equal(attempts,2);assert.equal(ui.get('smtpHost').value,'recovered-smtp.example.test');
    await ui.get('accountTabImap').onclick();assert.equal(ui.get('acctName').value,'Unsaved retained name');assert.equal(ui.get('acctPass').value,'unsaved-imap-secret');assert.equal(ui.run('accountSettingsState.dirty.imap'),true);
    assert.equal(ui.calls.some(call=>call.method!=='GET'),false);assert.deepEqual(ui.prompts,[]);
});

test('sync operations and Settings schedule configuration issue only independently granted requests', async () => {
    for (const grants of [['sync'], ['manage_sync'], ['read'], ['sync', 'manage_sync']]) {
        const ui=harness(grants,[1],()=>({jobs:[],schedules:[]}));
        const body=ui.context.workspaceNode('div');ui.body.append(body);
        await ui.context.renderWorkspaceSync(body);
        assert.deepEqual(ui.calls.map(call=>call.path),grants.includes('read')?['/jobs']:[]);
        const operationButtons=body.querySelectorAll('button').map(node=>node.textContent);
        assert.equal(operationButtons.includes('Sync selected folders now'),grants.includes('sync'));
        assert.equal(operationButtons.includes('Save account schedule'),false);
        if(grants.includes('manage_sync')) {
            ui.calls.length=0;const settings=ui.context.workspaceNode('div');ui.body.append(settings);
            await ui.context.renderWorkspaceSync(settings,true);
            assert.deepEqual(ui.calls.map(call=>call.path),['/sync/schedules']);
            assert.ok(settings.querySelectorAll('button').some(node=>node.textContent==='Save account schedule'));
            assert.equal(settings.querySelectorAll('button').some(node=>node.textContent==='Sync selected folders now'),false);
        }
    }
});

test('delegated labels and spam use the installed agent mutation contracts', async () => {
    const ui = harness(['read', 'write']);
    ui.run('currentEmail={id:1,labels:"Work,Reviewed",workspace_revision:2}; currentEmailId=1;');
    await ui.context._quickApplyLabel('New');
    assert.deepEqual(ui.calls[0].body, {tags: ['Work', 'Reviewed', 'New']});
    await ui.context.removeLabelFromEmail('Reviewed');
    assert.equal(ui.calls[1].path, '/messages/1/labels');
    assert.equal(ui.calls[1].method, 'PATCH');
    assert.deepEqual(ui.calls[1].body, {tags: ['Work', 'New']});
    ui.context.closeReader = () => {};
    await ui.context.markSpamCurrentEmail();
    assert.equal(ui.calls[2].path, '/messages/1/spam');
    assert.equal(ui.calls[2].method, 'POST');
});

test('key issuance constrains grants and account IDs before sending a child request', async () => {
    const ui = harness(['manage_keys', 'sync'], [1], path => path === '/keys' ? {keys: [], key: 'fixture'} : {});
    ui.context.showCreateApiKeyForm();
    assert.equal(ui.get('apiKeyPermRead').disabled, true);
    assert.equal(ui.get('apiKeyPermRead').checked, false);
    ui.get('apiKeyPermSync').checked = true; ui.get('apiKeyName').value = 'Child'; ui.get('apiKeyAccounts').value = '2';
    await ui.context.createApiKey();
    assert.equal(ui.calls.length, 0);
    assert.match(ui.statuses.at(-1), /allowed accounts/);
    ui.get('apiKeyAccounts').value = '1';
    await ui.context.createApiKey();
    const created = ui.calls.find(call => call.method === 'POST');
    assert.equal(created.path, '/keys');
    assert.deepEqual(created.body.permissions, ['sync']);
    assert.deepEqual(created.body.account_ids, [1]);
    assert.throws(() => ui.context.validateKeySelection(['sync', 'manage_keys'], '1', {permissions: 'sync', account_ids: '1'}), /only be narrowed/);
});

test('backup and restore controls are independent and unavailable to scoped keys', async () => {
    for (const grant of ['backup', 'restore']) {
        const ui = harness([grant], null);
        ui.context.showSettings=ui.context.mountArchiveSettings;
        await ui.context.showVaultTransferDialog();
        const buttons = ui.nodes.filter(node => node.tagName === 'BUTTON').map(node => node.textContent);
        assert.equal(buttons.includes('Create, verify and download backup'), grant === 'backup');
        assert.equal(buttons.includes('Validate backup'), grant === 'restore');
        if (grant === 'restore') await assert.rejects(ui.context.downloadVaultBackup('fixture'), error => error.status === 403);
    }
    const scoped = harness(['backup', 'restore'], [1]);
    assert.throws(() => scoped.context.showVaultTransferDialog(), error => error.status === 403);
    assert.equal(scoped.calls.length, 0);
});

test('restore-only multipart validation waits for explicit new-vault commit', async () => {
    const ui = harness(['restore'], null, path => path.endsWith('/validate') ? {id: 'isolated'} : {vault_name: 'restored.cbox'});
    ui.context.showSettings=ui.context.mountArchiveSettings;
    await ui.context.showVaultTransferDialog();
    const passwords = ui.nodes.filter(node => node.type === 'password');
    passwords[0].value = 'backup-password-123'; passwords[1].value = 'new-vault-password-123';
    ui.nodes.find(node => node.type === 'file').files = [{name: 'fixture.zip'}];
    await ui.nodes.find(node => node.textContent === 'Validate backup').onclick();
    assert.deepEqual(ui.calls.map(call=>call.path),['/restores/validate']);
    await ui.nodes.find(node => node.textContent === 'Restore as new vault').onclick();
    assert.deepEqual(ui.calls.map(call => call.path), ['/restores/validate', '/restores/isolated/commit']);
    assert.deepEqual(ui.calls[0].form.fields.map(([name]) => name), ['file', 'backup_password']);
    assert.equal(ui.calls[1].body.vault_name, 'restored.cbox');
    assert.equal(passwords[0].value, '');
    assert.equal(passwords[1].value, '');
});

test('account metadata denial stays visible and a late account reply cannot refill an earlier UI', async () => {
    const denied = harness(['manage_accounts'], [1], () => { const error = new Error('Access denied'); error.status = 403; throw error; });
    await assert.rejects(denied.context.loadAccounts(), error => error.status === 403);
    assert.match(denied.statuses.at(-1), /Access denied/);
    let release;
    const ui = harness(['manage_accounts'], [1], () => new Promise(resolve => { release = resolve; }));
    const loading = ui.context.renderAccountList();
    ui.run('clientLifecycleGeneration++; accounts=[];');
    ui.get('accountList').innerHTML = 'New profile';
    release({accounts: [{id: 1, name: 'Old profile'}]});
    await loading;
    assert.equal(ui.get('accountList').innerHTML, 'New profile');
    assert.equal(ui.run('accounts.length'), 0);
});
