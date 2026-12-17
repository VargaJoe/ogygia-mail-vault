import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const read = name => readFileSync(new URL(`../ogygia/static/src/js/${name}.js`, import.meta.url), 'utf8');
const response = value => ({ok: true, status: 200, headers: {get: () => null},
    json: async () => value, blob: async () => new Blob(['private fixture'])});
const tick = () => new Promise(resolve => setImmediate(resolve));

function harness(grants = ['purge'], handler = () => undefined) {
    const elements = new Map(), nodes = [], calls = [], confirmations = [];
    const capabilities = {permissions: grants, account_ids: [1], features: [], limits: {}};
    const make = tag => {
        const classes = new Set(), attributes = new Set();
        const node = {tagName: tag.toUpperCase(), value: '', type: '', textContent: '', dataset: {}, style: {},
            children: [], parentElement: null, disabled: false, checked: false,
            classList: {add: name => classes.add(name), remove: name => classes.delete(name), contains: name => classes.has(name),
                toggle(name, enabled) {const on = enabled ?? !classes.has(name); if (on) classes.add(name); else classes.delete(name); return on;}},
            append(...children) {for (const child of children) {child.remove(); child.parentElement = this; this.children.push(child);}},
            appendChild(child) {this.append(child); return child;},
            replaceChildren(...children) {for (const child of this.children) child.parentElement = null; this.children = []; this.append(...children);},
            remove() {if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(child => child !== this); this.parentElement = null;},
            addEventListener(name, callback) {this['on' + name] = callback;},
            setAttribute(name) {attributes.add(name);}, hasAttribute: name => attributes.has(name),
            toggleAttribute(name, on) {if (on) attributes.add(name); else attributes.delete(name);},
            closest(selector) {let current = this; while (current) {if (current.tagName === selector.toUpperCase()) return current; current = current.parentElement;} return null;},
            focus() {}, click() {}, querySelector: () => null,
            querySelectorAll(selector) {const matches=[];const visit=node=>{for(const child of node.children){if(selector.split(',').some(tag=>tag.toUpperCase()===child.tagName))matches.push(child);visit(child);}};visit(this);return matches;},
        };
        Object.defineProperties(node, {
            id: {get() {return this._id;}, set(value) {this._id = value; elements.set(value, this);}},
            className: {get() {return [...classes].join(' ');}, set(value) {classes.clear(); for (const item of value.split(/\s+/).filter(Boolean)) classes.add(item);}},
            isConnected: {get() {return Boolean(this._root || this.parentElement?.isConnected);}},
            innerHTML: {get() {return '';}, set() {this.replaceChildren();}},
        });
        nodes.push(node); return node;
    };
    const body = make('body'); body._root = true;
    const get = id => {
        if (!elements.has(id)) {const node = make('div'); node.id = id; body.append(node);}
        return elements.get(id);
    };
    for (const id of ['clientAccessMode','workspaceNotice','stopSyncBtn','retrySyncBtn','savedViewsList',
        'mainApp','lockScreen','unlockPassword','createPassword','confirmPassword','searchInput','emailList',
        'folderList','labelsList','sortSelect','vaultFileName','changePasswordModal','accountList','apiKeyList',
        'filterList','threadContent','rawHeadersContent','moveToMenu','exportMenu','apiKeyValue','statusText']) get(id);
    const context = vm.createContext({
        window: {ogygiaNative: null, location: {protocol: 'https:'}, localStorage: {getItem: () => null, setItem() {}, removeItem() {}},
            matchMedia: () => ({matches: false}), addEventListener() {}},
        document: {body, hidden: false, createElement: make, getElementById: id => elements.get(id) || null,
            addEventListener() {}, querySelector: () => null, querySelectorAll: selector => nodes.filter(node => node.isConnected &&
                (selector === '[id$=Modal]' ? node.id?.endsWith('Modal') : node.dataset.permission || node.hasAttribute('data-owner-only')))},
        URL, URLSearchParams, Blob, AbortController, AbortSignal, console, setTimeout, clearTimeout, setInterval, clearInterval,
        closeMobileSidebar() {}, closeReader() {}, resetSyncUi() {}, closeModal: id => get(id).classList.add('hidden'),
        confirm: text => {confirmations.push(text); return true;},
        async fetch(url, opts = {}) {
            calls.push({url, opts, body: typeof opts.body === 'string' ? JSON.parse(opts.body) : null});
            const supplied = await handler(url, opts);
            if (supplied !== undefined) return supplied;
            if (url.endsWith('/capabilities')) return response(capabilities);
            if (url.endsWith('/purge/preview')) return response({preview_id: 'bound-fixture', count: 2, total_bytes: 1048576});
            if (url.endsWith('/purge/apply')) return response({count: 2});
            return response({subject: 'private fixture'});
        },
    });
    for (const name of ['state','client-permissions','utils','workspace','folders','vault']) vm.runInContext(read(name), context);
    // The real folders module installs its own sidebar handler.
    context.closeMobileSidebar = () => {};
    const run = source => vm.runInContext(source, context);
    run(`useRemoteApi('https://fixture.example.test','disposable-key','https://fixture.example.test/agent','agent'); clientCapabilities=${JSON.stringify(capabilities)}; accounts=[{id:1,name:'Allowed'},{id:2,name:'Outside scope'}];`);
    return {context, run, get, nodes, calls, confirmations, capabilities};
}

const submit = ui => ui.get('wsPurgeSubmit').onclick({preventDefault() {}});
const targetCalls = ui => ui.calls.filter(call => !call.url.endsWith('/capabilities'));
async function until(predicate) {
    for (let index = 0; index < 20 && !predicate(); index++) await tick();
    assert.ok(predicate(), 'Expected async boundary was not reached');
}

test('purge-only workspace exposes a scoped DOM panel and bound confirmation without mail reads', async () => {
    const ui = harness();
    await ui.context.showWorkspacePanel();
    assert.deepEqual(ui.get('workspaceTabs').children.map(node => node.textContent), ['Purge']);
    assert.deepEqual(ui.get('wsPurgeAccount').children.map(node => node.value), ['', '1']);
    assert.equal(ui.get('wsPurgeSubmit').disabled, false);
    assert.equal(ui.calls.length, 0, 'Opening purge must use bootstrap metadata without requests');
    ui.get('wsPurgeAccount').value = '1';
    ui.context.confirm = text => {ui.confirmations.push(text); ui.get('wsPurgeAccount').value = '2'; return true;};
    await submit(ui);
    assert.deepEqual(targetCalls(ui).map(call => call.url), [
        'https://fixture.example.test/agent/purge/preview', 'https://fixture.example.test/agent/purge/apply']);
    assert.deepEqual(targetCalls(ui)[0].body, {mode: 'trash', account_id: 1, max_items: 1000});
    assert.deepEqual(targetCalls(ui)[1].body, {preview_id: 'bound-fixture'});
    assert.match(ui.confirmations[0], /exactly 2 message\(s\), 1\.00 MiB/);
    assert.equal(ui.get('wsPurgeSubmit').disabled, false);
});

for (const mode of ['retention','selected']) test(`purge ${mode} DOM selection uses the installed request schema`, async () => {
    const ui = harness(); await ui.context.showWorkspacePanel('purge');
    ui.get('wsPurgeMode').value = mode; ui.get('wsPurgeMode').onchange();
    ui.get('wsPurgeAccount').value = '1';
    ui.get('wsPurgeOlderThan').value = '2020-01-02'; ui.get('wsPurgeIds').value = '11, 12, 11';
    await submit(ui);
    assert.deepEqual(targetCalls(ui)[0].body, mode === 'retention'
        ? {mode, account_id: 1, older_than: '2020-01-02T00:00:00Z', max_items: 1000}
        : {mode, message_ids: [11,12], max_items: 1000});
    assert.equal(ui.get('wsPurgeAccount').closest('label').classList.contains('hidden'), mode === 'selected');
});

test('missing purge grant denies tab and retained DOM callbacks before requests or prompts', async () => {
    const denied = harness(['read']);
    await assert.rejects(denied.context.showWorkspacePanel('purge'), error => error.status === 403);
    assert.equal(denied.calls.length, 0); assert.equal(denied.confirmations.length, 0);
    const revoked = harness(); await revoked.context.showWorkspacePanel('purge');
    revoked.run("clientCapabilities.permissions=['read'];"); revoked.context.applyClientPermissions();
    assert.equal(revoked.get('wsPurgeSubmit').disabled, true);
    await assert.rejects(async () => submit(revoked), error => error.status === 403);
    assert.equal(revoked.calls.length, 0); assert.equal(revoked.confirmations.length, 0);
});

test('invalid purge target/date/IDs are rejected before preview requests', async () => {
    const ui = harness(); await ui.context.showWorkspacePanel('purge');
    ui.get('wsPurgeAccount').value = '2'; await submit(ui);
    assert.match(ui.get('statusText').textContent, /allowed accounts/);
    ui.get('wsPurgeAccount').value = ''; ui.get('wsPurgeMode').value = 'retention'; ui.get('wsPurgeOlderThan').value = '2020-02-30'; await submit(ui);
    assert.match(ui.get('statusText').textContent, /valid UTC date/);
    ui.get('wsPurgeMode').value = 'selected';
    for (const value of ['', '0', '11,wat', '9007199254740992', Array.from({length:1001}, (_, i) => i + 1).join(',')]) {
        ui.get('wsPurgeIds').value = value; await submit(ui);
    }
    assert.equal(ui.calls.length, 0); assert.equal(ui.confirmations.length, 0);
});

test('canceling the bound purge confirmation sends no apply or mail request', async () => {
    const ui = harness(); await ui.context.showWorkspacePanel('purge'); ui.context.confirm = () => false;
    await submit(ui);
    assert.deepEqual(targetCalls(ui).map(call => call.url.split('/agent')[1]), ['/purge/preview']);
});

test('a late purge preview after native background cannot confirm, apply or refill its panel', async () => {
    let release;
    const ui = harness(['purge'], async url => {
        if (url.endsWith('/purge/preview')) {await new Promise(resolve => {release = resolve;}); return response({preview_id:'stale',count:2,total_bytes:1024});}
    });
    await ui.context.showWorkspacePanel('purge'); const pending = submit(ui);
    await until(() => release); ui.context.handleNativeBackground(); release(); await pending;
    assert.equal(ui.confirmations.length, 0);
    assert.equal(targetCalls(ui).filter(call => call.url.endsWith('/purge/apply')).length, 0);
    assert.equal(ui.get('workspacePanelBody').children.length, 0);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), false);
});

test('lock teardown hides global menus, drops callbacks and clears account/key/dialog rows', async () => {
    const ui = harness(); await ui.context.showWorkspacePanel('purge');
    const staleSubmit = ui.get('wsPurgeSubmit');
    for (const id of ['moveToMenu','exportMenu']) {ui.get(id).classList.remove('hidden'); ui.get(id)._onSelect = () => {};}
    for (const id of ['accountList','apiKeyList','filterList','threadContent','rawHeadersContent']) {
        const content = ui.context.document.createElement('p'); content.textContent = 'previous profile private fixture'; ui.get(id).append(content);
    }
    ui.get('apiKeyValue').textContent = 'one-time fixture'; ui.context.handleNativeBackground();
    for (const id of ['moveToMenu','exportMenu']) {assert.equal(ui.get(id).classList.contains('hidden'), true); assert.equal(ui.get(id)._onSelect, null);}
    for (const id of ['accountList','apiKeyList','filterList','threadContent','rawHeadersContent','workspacePanelBody']) assert.equal(ui.get(id).children.length, 0, id);
    assert.equal(ui.get('apiKeyValue').textContent, ''); assert.equal(staleSubmit.isConnected, false);
    await staleSubmit.onclick({preventDefault() {}});
    assert.equal(ui.calls.length, 0); assert.equal(ui.confirmations.length, 0);
});

test('central transport rejects scoped URL and nested selector targets before target sends', async () => {
    const ui = harness(['read','write','sync','manage_accounts','purge']);
    for (const [path, opts] of [
        ['/accounts/2/settings', {}], ['/folders?account_id=2', {}], ['/folders?account_ids=1,2', {}],
        ['/query', {method:'POST',body:JSON.stringify({filters:{account_ids:[2]}})}],
        ['/bulk', {method:'POST',body:JSON.stringify({selector:{filters:{account_ids:[2]}}})}],
        ['/purge/preview', {method:'POST',body:JSON.stringify({mode:'trash',account_id:2})}],
    ]) await assert.rejects(ui.context.api(path, opts), error => error.status === 403, path);
    assert.equal(targetCalls(ui).length, 0);
    assert.ok(ui.calls.every(call => call.url === 'https://fixture.example.test/agent/capabilities'));
    await ui.context.api('/query', {method:'POST',body:JSON.stringify({filters:{account_ids:[1]}})});
    assert.equal(targetCalls(ui).length, 1);
    assert.equal(targetCalls(ui)[0].url, 'https://fixture.example.test/agent/query');
});

test('New Rule under All accounts targets an existing delegated account rather than account zero', async () => {
    const ui = harness(['read','write']);
    for (const id of ['filterFormWrap','addFilterBtn','filterEditId','filterFormTitle','filterName','filterField','filterOp','filterValue','filterAction','filterActionValue','filterActionValueWrap']) ui.get(id);
    vm.runInContext(read('modals'), ui.context);
    ui.context.renderFilterList = () => {}; ui.context.alert = message => {throw new Error(message);};
    ui.run("accounts=[{id:1,name:'Allowed'}];filterAccountId=null;");
    ui.context.showFilterForm(); ui.get('filterValue').value = 'fixture sender'; ui.get('filterActionValue').value = 'Reviewed';
    await ui.context.saveFilter({preventDefault() {}});
    assert.equal(targetCalls(ui).length, 1);
    assert.equal(targetCalls(ui)[0].url, 'https://fixture.example.test/agent/filters');
    assert.equal(targetCalls(ui)[0].body.account_id, 1);
});

for (const kind of ['json','blob']) test(`sibling header teardown rejects ${kind} response before adoption`, async () => {
    const ui = harness(['read']);
    // Keep all promises in the VM realm. The sibling completion happens after
    // apiFetch accepts headers and before api/apiBlob resumes to consume them.
    ui.run(`refreshClientCapabilities=async()=>clientCapabilities;
        fetch=()=>{const result=Promise.resolve({ok:true,status:200,headers:{get:()=>null},json:async()=>({subject:'stale'}),blob:async()=>new Blob(['stale'])});
            result.then(()=>Promise.resolve().then(()=>{clientLifecycleGeneration++;})); return result;};`);
    await assert.rejects(kind === 'json' ? ui.context.api('/messages/1') : ui.context.apiBlob('/inline-images/1'), error => error.name === 'AbortError');
    assert.equal(ui.run('clientLifecycleGeneration'), 1);
});

for (const kind of ['json','blob']) test(`late ${kind} body cannot survive native-background generation change`, async () => {
    let release;
    const ui = harness(['read'], url => url.endsWith('/messages/1') || url.endsWith('/inline-images/1') ? {
        ok:true,status:200,headers:{get:()=>null}, [kind]:async()=>{await new Promise(resolve=>{release=resolve;}); return kind === 'json' ? {subject:'stale'} : new Blob(['stale']);},
    } : undefined);
    const pending = kind === 'json' ? ui.context.api('/messages/1') : ui.context.apiBlob('/inline-images/1');
    const outcome = pending.catch(error => error.name);
    await until(() => release); ui.context.handleNativeBackground(); release();
    assert.equal(await outcome, 'AbortError');
});

for (const kind of ['owner','agent']) test(`remote ${kind} defaults select their own API namespace`, async () => {
    const ui = harness(['read']);
    const server = 'https://fixture.example.test/nested';
    const expected = `${server}/${kind === 'agent' ? 'agent' : 'api'}`;
    assert.equal(await ui.context.configureRemoteTransport(server, '', kind), expected);
    assert.equal(ui.calls.length, 0, 'System DNS needs no desktop relay request');
    ui.context.useRemoteApi(server, 'disposable-fixture', undefined, kind);
    assert.equal(ui.run('API'), expected);
    assert.equal(ui.run('clientMode'), kind === 'agent' ? 'agent' : 'remote');
    await ui.context.api(kind === 'agent' ? '/capabilities' : '/status');
    assert.equal(ui.calls[0].url, expected + (kind === 'agent' ? '/capabilities' : '/status'));
    assert.equal(ui.calls[0].opts.credentials, 'omit');
});

test('an incomplete or owner-only custom-DNS relay cannot initiate agent API fallback', async () => {
    for (const relayReply of [
        {api_base:'/api/desktop/remote-proxy/fixture/api'}, {}, {agent_base:''},
        {agent_base:null}, {agent_base:false}, {agent_base:'/api/desktop/remote-proxy/fixture/api'},
    ]) {
        const ui = harness(['read'], url => url === '/api/desktop/remote-proxy' ? response(relayReply) : undefined);
        ui.context.useLocalApi();
        await assert.rejects(async () => {
            const base = await ui.context.configureRemoteTransport('https://fixture.example.test', '1.1.1.1', 'agent');
            ui.context.useRemoteApi('https://fixture.example.test', 'disposable-agent', base, 'agent');
            await ui.context.api('/capabilities');
        }, /does not support the selected custom-DNS sign-in mode/);
        assert.equal(ui.run('remoteAccessToken'), null, 'Failure must precede credential adoption');
        assert.deepEqual(ui.calls.map(call => call.url), ['/api/desktop/remote-proxy']);
        assert.equal(ui.calls[0].opts.redirect, 'error');
        assert.equal(ui.calls[0].opts.credentials, 'same-origin');
        assert.ok(ui.calls[0].opts.signal instanceof AbortSignal);
        assert.equal(ui.calls[0].opts.headers.Authorization, undefined);
    }
});

test('valid custom-DNS relay bases remain separated for owner and agent transport', async () => {
    const relay = {api_base:'/api/desktop/remote-proxy/fixture/api', agent_base:'/api/desktop/remote-proxy/fixture/agent'};
    for (const kind of ['owner','agent']) {
        const ui = harness(['read'], url => url === '/api/desktop/remote-proxy' ? response(relay) : undefined);
        const base = await ui.context.configureRemoteTransport('https://fixture.example.test', '1.1.1.1', kind);
        assert.equal(base, kind === 'agent' ? relay.agent_base : relay.api_base);
        ui.context.useRemoteApi('https://fixture.example.test', 'disposable-fixture', base, kind);
        await ui.context.api(kind === 'agent' ? '/capabilities' : '/status');
        assert.equal(ui.calls.at(-1).url, base + (kind === 'agent' ? '/capabilities' : '/status'));
        assert.equal(ui.calls.at(-1).opts.redirect, 'error');
    }
});

test('actual agent sign-in with an owner-only DNS relay stops before adopting or sending its key', async () => {
    const ui = harness(['read'], url => url === '/api/desktop/remote-proxy'
        ? response({api_base:'/api/desktop/remote-proxy/fixture/api'}) : undefined);
    for (const id of ['lockError','unlockBtn','remoteServerUrl','remoteVaultName','remoteDnsServer','remoteCredentialKind','trustRemotePassword']) ui.get(id);
    ui.context.useLocalApi(); ui.run("selectedSource='remote';");
    ui.get('remoteServerUrl').value = 'https://fixture.example.test'; ui.get('remoteDnsServer').value = '1.1.1.1';
    ui.get('remoteCredentialKind').value = 'agent';
    await ui.context.handleUnlock({preventDefault() {}}, {automatic:true,secret:'disposable-agent'});
    assert.match(ui.get('lockError').textContent, /does not support the selected custom-DNS sign-in mode/);
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.deepEqual(ui.calls.map(call => call.url), ['/api/desktop/remote-proxy']);
    assert.equal(ui.calls[0].opts.headers.Authorization, undefined);
    assert.equal(ui.get('unlockBtn').disabled, false);
});

test('owner compatibility discovery uses redirect rejection and an abort signal', async () => {
    const ui = harness([], url => url.endsWith('/info') ? response({product:'ogygia-mail-vault',api_version:1,
        capabilities:['remote-client','client-bootstrap','split-bootstrap','bearer-session']}) : undefined);
    await ui.context.checkRemoteCompatibility('https://fixture.example.test');
    assert.equal(ui.calls.length, 1);
    assert.equal(ui.calls[0].url, 'https://fixture.example.test/api/info');
    assert.equal(ui.calls[0].opts.redirect, 'error');
    assert.equal(ui.calls[0].opts.credentials, 'omit');
    assert.ok(ui.calls[0].opts.signal instanceof AbortSignal);
    assert.equal(ui.calls[0].opts.headers.Authorization, undefined);
});

for (const kind of ['owner','agent']) test(`forget ${kind} clears native sign-in and retires only a captured owner session`, async () => {
    const ui = harness(['read']);
    const forgotten = [], removed = [];
    for (const id of ['remoteServerUrl','remoteVaultName','remoteDnsServer','trustRemotePassword','remoteTrustFields','forgetRemoteProfileBtn','remoteProfileHint']) ui.get(id);
    const server = 'https://fixture.example.test/nested';
    const base = `${server}/${kind === 'agent' ? 'agent' : 'api'}`;
    ui.context.useRemoteApi(server, `disposable-${kind}-token`, base, kind);
    ui.context.testNativeClient = {async forget_remote_profile() {
        forgotten.push({generation:ui.run('clientLifecycleGeneration'),token:ui.run('remoteAccessToken'),mode:ui.run('clientMode')});
    }};
    ui.context.window.localStorage.removeItem = key => removed.push(key);
    ui.run("desktopClientApi=testNativeClient;automaticLoginSuppressed=false;automaticLoginOffline=true;savedRemoteProfile={server_url:'https://fixture.example.test/nested',trusted:true};");
    const oldGeneration = ui.run('clientLifecycleGeneration');
    ui.get('trustRemotePassword').checked = true;
    for (const id of ['remoteServerUrl','remoteVaultName','remoteDnsServer','unlockPassword']) ui.get(id).value = 'old private fixture';
    await ui.context.forgetRemoteProfile();
    assert.deepEqual(forgotten, [{generation:oldGeneration + 1,token:null,mode:'local'}]);
    assert.deepEqual(removed, ['ogygiaRemoteProfileV1']);
    assert.equal(ui.run('automaticLoginSuppressed'), true);
    assert.equal(ui.run('automaticLoginOffline'), false);
    assert.equal(ui.run('savedRemoteProfile'), null);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), false);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), true);
    assert.equal(ui.get('trustRemotePassword').checked, false);
    for (const id of ['remoteServerUrl','remoteVaultName','remoteDnsServer','unlockPassword']) assert.equal(ui.get(id).value, '');
    if (kind === 'owner') {
        assert.equal(ui.calls.length, 1);
        assert.equal(ui.calls[0].url, base + '/lock');
        assert.equal(ui.calls[0].opts.method, 'POST');
        assert.equal(ui.calls[0].opts.headers.Authorization, 'Bearer disposable-owner-token');
        assert.equal(ui.calls[0].opts.credentials, 'omit');
        assert.equal(ui.calls[0].opts.redirect, 'error');
        assert.equal(ui.calls[0].opts.keepalive, true);
    } else assert.equal(ui.calls.length, 0, 'Forgetting an API key must never send owner lock or key revocation');
});

function initProfileHarness() {
    const ui = harness([], url => url === '/api/status?include_sync=false' ? response({locked:true}) : undefined);
    const events = new Map();
    ui.context.useLocalApi();
    ui.context.window.addEventListener = (name, callback) => events.set(name, callback);
    // Profile application remains the production function; unrelated layout
    // switching and vault-file browsing are outside this startup race.
    ui.context.switchSource = () => {}; ui.context.refreshVaultList = () => {};
    for (const id of ['lockError','remoteServerUrl','remoteVaultName','remoteDnsServer','remoteCredentialKind','trustRemotePassword','unlockSecretLabel','remoteTrustFields','forgetRemoteProfileBtn','remoteProfileHint']) ui.get(id);
    const manual = () => {
        ui.context.invalidateLoginInput();
        ui.get('remoteServerUrl').value = 'https://manual.example.test'; ui.get('remoteVaultName').value = 'manual-vault';
        ui.get('remoteCredentialKind').value = 'agent'; ui.get('unlockPassword').value = 'manual disposable key';
    };
    const assertManual = () => {
        assert.equal(ui.get('remoteServerUrl').value, 'https://manual.example.test');
        assert.equal(ui.get('remoteVaultName').value, 'manual-vault');
        assert.equal(ui.get('remoteCredentialKind').value, 'agent');
        assert.equal(ui.get('unlockPassword').value, 'manual disposable key');
        assert.equal(ui.run('remoteAccessToken'), null);
        assert.equal(ui.run('savedRemoteProfile'), null);
        assert.equal(ui.get('lockError').textContent, '');
        assert.ok(ui.calls.every(call => call.url === '/api/status?include_sync=false'));
    };
    const oldProfile = {server_url:'https://old.example.test',vault_name:'old-vault',credential_kind:'owner',trusted:true,password:'old disposable password'};
    return {...ui, events, manual, assertManual, oldProfile};
}

test('a pending pywebviewready profile lookup absorbs stale AbortError after manual input', async () => {
    const ui = initProfileHarness();
    await assert.doesNotReject(vm.runInContext(read('init'), ui.context));
    let release;
    ui.context.window.pywebview = {api:{load_remote_profile:()=>new Promise(resolve=>{release=resolve;})}};
    const ready = ui.events.get('pywebviewready')();
    await until(()=>release); ui.manual(); release(ui.oldProfile);
    // DOM event dispatch discards returned promises. A rejection here would be
    // unhandled in the real pywebviewready listener.
    await assert.doesNotReject(ready); ui.assertManual();
});

test('preexisting native profile startup cannot restart a stale lookup over manual credentials', async () => {
    const ui = initProfileHarness();
    let release, loads = 0;
    ui.context.window.pywebview = {api:{load_remote_profile:()=>++loads === 1
        ? new Promise(resolve=>{release=resolve;}) : Promise.resolve(ui.oldProfile)}};
    const startup = vm.runInContext(read('init'), ui.context);
    await until(()=>release); ui.manual(); release(ui.oldProfile);
    await assert.doesNotReject(startup); ui.assertManual();
    assert.equal(loads, 1, 'Stale initialization must stop before starting another saved-profile load');
});

test('the final startup profile lookup catches a stale AbortError without overwriting manual input', async () => {
    const ui = initProfileHarness();
    let release;
    ui.context.pendingNativeApi = {load_remote_profile:()=>new Promise(resolve=>{release=resolve;})};
    ui.run('desktopClientApi=pendingNativeApi;');
    const startup = vm.runInContext(read('init'), ui.context);
    await until(()=>release); ui.manual(); release(ui.oldProfile);
    await assert.doesNotReject(startup); ui.assertManual();
});

test('a stale startup status response cannot initiate metadata restoration over manual input', async () => {
    const ui = initProfileHarness();
    let release;
    ui.context.fetch = async url => {
        ui.calls.push({url});
        await new Promise(resolve=>{release=resolve;});
        return response({locked:true});
    };
    ui.context.window.localStorage.getItem = () => JSON.stringify(ui.oldProfile);
    const startup = vm.runInContext(read('init'), ui.context);
    await until(()=>release); ui.manual(); release();
    await assert.doesNotReject(startup); ui.assertManual();
});
