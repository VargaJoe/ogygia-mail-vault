import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const read = name => readFileSync(new URL(`../ogygia/static/src/js/${name}.js`, import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const response = (value, status = 200) => ({ok: status >= 200 && status < 300, status,
    headers: {get: () => null}, json: async () => value, blob: async () => new Blob(['fixture'])});
const capabilities = (scope = [1]) => ({permissions: ['read'], account_ids: scope, features: [], limits: {}});
const bootstrap = scope => ({messages: [], accounts: [], folders: [], labels: [], total: 0, folder: 'INBOX',
    status: {locked: false, vault_name: 'fixture', sync_in_progress: false}, capabilities: capabilities(scope)});

function harness(handler = () => undefined) {
    const elements = new Map(), calls = [], timers = new Map(), storage = new Map();
    let nextTimer = 1;
    const node = tag => {
        const classes = new Set(), attributes = new Set();
        const value = {tagName: (tag || 'div').toUpperCase(), value: '', type: '', textContent: '', innerHTML: '',
            dataset: {}, style: {}, children: [], disabled: false, checked: false,
            classList: {add: name => classes.add(name), remove: name => classes.delete(name),
                contains: name => classes.has(name), toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); }},
            append(...children) { this.children.push(...children); }, replaceChildren(...children) { this.children = children; },
            closest() {return this;}, setAttribute(name) {attributes.add(name);}, hasAttribute: name => attributes.has(name),
            toggleAttribute(name, enabled) {if (enabled) attributes.add(name); else attributes.delete(name);},
            addEventListener() {}, focus() {}, remove() {}, click() {}};
        return value;
    };
    const get = id => {if (!elements.has(id)) elements.set(id, node()); return elements.get(id);};
    const context = vm.createContext({
        window: {ogygiaNative: null, location: {protocol: 'http:'}, addEventListener() {},
            matchMedia: () => ({matches: false}), localStorage: {getItem: key => storage.get(key) || null,
                setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)}},
        document: {body: node(), hidden: false, getElementById: get, createElement: node,
            querySelectorAll: () => [], querySelector: () => null, addEventListener() {}},
        URL, URLSearchParams, Blob, AbortController, AbortSignal, queueMicrotask, console,
        setTimeout(fn, ms) {const id = nextTimer++; timers.set(id, {fn, ms}); return id;},
        clearTimeout: id => timers.delete(id), setInterval: () => nextTimer++, clearInterval() {},
        isAbortError: error => error?.name === 'AbortError', perfNow: () => 0,
        closeReader() {}, closeMobileSidebar() {}, closeModal(id) {get(id).classList.add('hidden');}, renderEmailList() {}, renderAccountFilter() {},
        renderFolders() {}, renderLabels() {}, _renderPagination() {}, refreshVaultList() {},
        async fetch(url, opts = {}) {
            calls.push({url, opts});
            const supplied = await handler(url, opts);
            if (supplied !== undefined) return supplied;
            if (url.endsWith('/capabilities')) return response(capabilities());
            if (url.endsWith('/client/bootstrap')) return response(bootstrap([1]));
            if (url.endsWith('/views')) return response({views: []});
            if (url.endsWith('/sync/status')) return response({in_progress: false, progress: null, last_result: null});
            if (url.endsWith('/lock')) return response({status: 'ok'});
            if (url.endsWith('/info')) return response({product: 'ogygia-mail-vault', api_version: 1,
                capabilities: ['remote-client', 'client-bootstrap', 'split-bootstrap', 'bearer-session']});
            throw new Error('Unexpected request: ' + url);
        },
    });
    for (const name of ['state', 'client-permissions', 'utils', 'workspace', 'sync', 'vault']) vm.runInContext(read(name), context);
    context.refreshWorkspaceActivity = () => {};
    const run = source => vm.runInContext(source, context);
    get('remoteServerUrl').value = 'https://ogygia.example.test';
    get('remoteCredentialKind').value = 'agent';
    get('lockScreen').classList.remove('hidden');
    return {context, run, get, calls, timers, storage};
}

async function until(condition) {
    for (let index = 0; index < 20 && !condition(); index++) await tick();
    assert.ok(condition(), 'Expected async boundary was not reached');
}

function signInAgent(ui, server = 'https://ogygia.example.test', scope = [1]) {
    ui.run(`useRemoteApi(${JSON.stringify(server)},'disposable-key',${JSON.stringify(server + '/agent')},'agent'); clientCapabilities=${JSON.stringify(capabilities(scope))};`);
}

function rememberedProfile(ui, kind = 'agent') {
    ui.get('mainApp').classList.add('hidden');
    const profile = {server_url:'https://ogygia.example.test',vault_name:'fixture',credential_kind:kind,
        trusted:true,[kind === 'agent' ? 'api_key' : 'password']:'disposable-saved-credential'};
    ui.context.testProfileApi = {async load_remote_profile() {return profile;}, async save_remote_profile() {return {trusted:true};}};
    ui.run('desktopClientApi=testProfileApi;useLocalApi();automaticLoginSuppressed=false;');
    return profile;
}

test('remembered login covers the form while bootstrap is pending and shows a slow-connection hint', async () => {
    let release;
    const ui = harness(async url => {
        if (url.endsWith('/client/bootstrap')) {await new Promise(resolve => {release=resolve;}); return response(bootstrap([1]));}
    });
    rememberedProfile(ui);
    const pending = ui.context.attemptAutomaticLogin(); await until(() => release);
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), false);
    assert.equal(ui.get('lockScreen').inert, true);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), true);
    [...ui.timers.values()].find(t => t.ms === 8000).fn();
    assert.match(ui.get('signInLoadingHint').textContent, /taking longer than usual/);
    release(); await pending;
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), true);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), true);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), false);
    assert.equal([...ui.timers.values()].some(t => t.ms === 8000), false);
});

test('no saved credential and failed restoration reveal an editable form without deleting the profile', async () => {
    const empty = harness();
    empty.context.testProfileApi = {async load_remote_profile() {return null;}};
    empty.run('desktopClientApi=testProfileApi;');
    await empty.context.attemptAutomaticLogin();
    assert.equal(empty.get('signInLoading').classList.contains('hidden'), true);
    assert.equal(empty.get('lockScreen').inert, false);
    assert.equal(empty.calls.length, 0);
    const rejected = harness(async url => url.endsWith('/capabilities') ? response({detail:'revoked'},401) : undefined);
    rememberedProfile(rejected); await rejected.context.attemptAutomaticLogin();
    assert.equal(rejected.get('signInLoading').classList.contains('hidden'), true);
    assert.equal(rejected.get('lockScreen').inert, false);
    assert.match(rejected.get('lockError').textContent, /Invalid or revoked/);
    assert.equal(rejected.run('automaticLoginSuppressed'), true);
    assert.equal(rejected.run('savedRemoteProfile.trusted'), true);
});

test('cancelled owner restoration retires its late token without resetting a newer pending manual key login', async () => {
    let releaseOwner, releaseKey;
    const ui = harness(async url => {
        if (url.endsWith('/client/unlock')) {await new Promise(resolve => {releaseOwner=resolve;}); return response({access_token:'stale-owner-session'});}
        if (url.endsWith('/client/bootstrap')) {await new Promise(resolve => {releaseKey=resolve;}); return response(bootstrap([1]));}
    });
    rememberedProfile(ui,'owner');
    const old = ui.context.attemptAutomaticLogin(); await until(() => releaseOwner);
    ui.context.cancelAutomaticLogin();
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), true);
    assert.equal(ui.get('lockScreen').inert, false);
    assert.equal(ui.get('unlockBtn').disabled, false);
    ui.get('remoteCredentialKind').value='agent'; ui.context.updateCredentialKind();
    ui.get('unlockPassword').value='new-manual-key';
    const newer=ui.context.handleUnlock({preventDefault() {}}); await until(() => releaseKey);
    releaseOwner(); await old;
    assert.equal(ui.run('loginInProgress'), true, 'Old completion must not release the newer attempt');
    assert.equal(ui.get('unlockBtn').disabled, true);
    assert.equal(ui.calls.filter(c=>c.url.endsWith('/lock') && c.opts.headers.Authorization==='Bearer stale-owner-session').length,1);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), true);
    releaseKey(); await newer;
    assert.equal(ui.get('mainApp').classList.contains('hidden'), false);
    assert.equal(ui.run('clientMode'),'agent');
});

test('normal native return uses the reconnect surface but explicit lock keeps the form', async () => {
    const ui=harness(); rememberedProfile(ui);
    await ui.context.attemptAutomaticLogin();
    ui.context.handleNativeBackground();
    assert.equal(ui.get('signInLoading').classList.contains('hidden'),false);
    assert.equal(ui.get('lockScreen').inert,true);
    ui.context.handleNativeForeground(); await until(()=>ui.get('mainApp').classList.contains('hidden')===false);
    await ui.context.lockVault();
    assert.equal(ui.get('signInLoading').classList.contains('hidden'),true);
    ui.context.handleNativeBackground(); ui.context.handleNativeForeground(); await tick();
    assert.equal(ui.get('lockScreen').inert,false);
    assert.equal(ui.get('mainApp').classList.contains('hidden'),true);
});

test('live narrowing refreshes scoped mailbox and allows actual secondary view and sync requests', async () => {
    const ui = harness();
    signInAgent(ui, 'https://ogygia.example.test', [1, 2]);
    await assert.rejects(ui.context.refreshClientCapabilities(), error => error.name === 'AbortError');
    await until(() => ui.calls.some(call => call.url.endsWith('/views')) && ui.calls.some(call => call.url.endsWith('/sync/status')));
    assert.deepEqual(Array.from(ui.run('clientCapabilities.account_ids')), [1]);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), true);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), false);
    assert.ok(ui.calls.every(call => call.url.startsWith('https://ogygia.example.test/agent/')));
});

test('an old capability request cannot poison a new session or clear its pending refresh', async () => {
    let releaseOld, releaseNew;
    const ui = harness(async url => {
        if (url === 'https://first.example.test/agent/capabilities') await new Promise(resolve => {releaseOld = resolve;});
        if (url === 'https://second.example.test/agent/capabilities') {
            await new Promise(resolve => {releaseNew = resolve;});
            return response(capabilities([2]));
        }
        if (url === 'https://second.example.test/agent/client/bootstrap') return response(bootstrap([2]));
    });
    signInAgent(ui, 'https://first.example.test');
    const old = ui.context.refreshClientCapabilities().catch(error => error.name);
    await until(() => releaseOld);
    ui.run('clientLifecycleGeneration++; useLocalApi();');
    signInAgent(ui, 'https://second.example.test', [2]);
    const next = ui.context.api('/client/bootstrap');
    await until(() => releaseNew);
    releaseOld();
    assert.equal(await old, 'AbortError');
    assert.equal(ui.run('capabilityRefreshPromise.base'), 'https://second.example.test/agent');
    releaseNew();
    assert.deepEqual((await next).capabilities.account_ids, [2]);
    assert.ok(ui.calls.some(call => call.url === 'https://second.example.test/agent/client/bootstrap'));
    assert.equal(ui.run('remoteServerUrl'), 'https://second.example.test');
});

test('a write awaiting capability refresh cannot move to another session before transport', async () => {
    const ui = harness(async url => {
        if (url.endsWith('/capabilities')) return response({...capabilities(), permissions:['read','write']});
        if (url.endsWith('/bulk')) return response({accepted:true});
    });
    signInAgent(ui, 'https://first.example.test');
    ui.run("clientCapabilities.permissions.push('write');");
    const pending = ui.context.refreshClientCapabilities();
    const operation = ui.context.api('/bulk', {method:'POST', body:JSON.stringify({operation:'flag', ids:[111]})});
    pending.then(() => {
        ui.context.handleNativeBackground();
        ui.context.useRemoteApi('https://second.example.test', 'second-key', 'https://second.example.test/agent', 'agent');
        ui.run("clientCapabilities={permissions:['read','write'],account_ids:[1],features:[]};");
    });
    await assert.rejects(operation, error => error.name === 'AbortError');
    assert.equal(ui.calls.filter(call => call.url.endsWith('/bulk')).length, 0);
    assert.ok(ui.calls.every(call => call.url.startsWith('https://first.example.test/agent/')));
});

for (const remember of [false, true]) {
    test(`late native readiness preserves a pending manual key target and remember choice (${remember})`, async () => {
        let releaseLogin, held = false, persisted, oldProfileLoads = 0;
        const server = 'https://manual.example.test', secret = 'manual-fixture-key';
        const ui = harness(async url => {
            if (url === server+'/agent/capabilities' && !held) {
                held = true;
                await new Promise(resolve => {releaseLogin = resolve;});
            }
        });
        const events = new Map();
        ui.context.window.addEventListener = (name, callback) => events.set(name, callback);
        await vm.runInContext(read('init'), ui.context);
        ui.context.switchSource('remote', false);
        ui.get('remoteServerUrl').value = server;
        ui.get('remoteVaultName').value = 'manual-vault';
        ui.get('remoteCredentialKind').value = 'agent';
        ui.get('trustRemotePassword').checked = remember;
        ui.get('unlockPassword').value = secret;
        const beforeLogin = ui.calls.length;
        const login = ui.context.handleUnlock({preventDefault(){}});
        await until(() => releaseLogin);
        ui.context.window.pywebview = {api:{
            async load_remote_profile() {
                oldProfileLoads++;
                return {server_url:'https://old.example.test', vault_name:'old-vault',
                    credential_kind:'owner', trusted:true, password:'old-fixture-password'};
            },
            async save_remote_profile(values) {persisted = values; return {trusted:values.remember_login};},
        }};
        await assert.doesNotReject(events.get('pywebviewready')());
        assert.equal(oldProfileLoads, 0);
        assert.equal(ui.get('remoteServerUrl').value, server);
        assert.equal(ui.get('remoteVaultName').value, 'manual-vault');
        assert.equal(ui.get('remoteCredentialKind').value, 'agent');
        assert.equal(ui.get('trustRemotePassword').checked, remember);
        assert.equal(ui.run('desktopClientApi === window.pywebview.api'), true);
        releaseLogin();
        await login;
        assert.equal(persisted.server_url, server);
        assert.equal(persisted.vault_name, 'manual-vault');
        assert.equal(persisted.credential_kind, 'agent');
        assert.equal(persisted.remember_login, remember);
        assert.equal(persisted.password, '');
        assert.equal(persisted.api_key, remember ? secret : '');
        assert.equal(ui.run('savedRemoteProfile.trusted'), remember);
        assert.ok(ui.calls.slice(beforeLogin).every(call => call.url.startsWith(server+'/agent/')));
    });
}

for (const remember of [false, true]) {
    test(`manual key persistence uses its captured profile despite later DOM writes (${remember})`, async () => {
        let releaseLogin, held = false, persisted;
        const server = 'https://manual.example.test', secret = 'manual-fixture-key';
        const ui = harness(async url => {
            if (url === server+'/agent/capabilities' && !held) {
                held = true;
                await new Promise(resolve => {releaseLogin = resolve;});
            }
        });
        ui.context.fixtureProfileApi = {
            async save_remote_profile(values) {persisted = values; return {trusted:values.remember_login};},
        };
        ui.run('desktopClientApi=fixtureProfileApi;');
        ui.context.switchSource('remote', false);
        ui.get('remoteServerUrl').value = server;
        ui.get('remoteVaultName').value = 'manual-vault';
        ui.get('remoteDnsServer').value = '';
        ui.get('remoteCredentialKind').value = 'agent';
        ui.get('trustRemotePassword').checked = remember;
        ui.get('unlockPassword').value = secret;
        const login = ui.context.handleUnlock({preventDefault(){}});
        await until(() => releaseLogin);
        const generation = ui.run('clientLifecycleGeneration');
        // Emulate a future programmatic writer: no input event or generation
        // change is involved, so persistence itself must retain the binding.
        ui.get('remoteServerUrl').value = 'https://other.example.test';
        ui.get('remoteVaultName').value = 'other-vault';
        ui.get('remoteDnsServer').value = '203.0.113.53';
        ui.get('remoteCredentialKind').value = 'owner';
        ui.get('trustRemotePassword').checked = !remember;
        assert.equal(ui.run('clientLifecycleGeneration'), generation);
        releaseLogin();
        await login;
        assert.equal(persisted.server_url, server);
        assert.equal(persisted.vault_name, 'manual-vault');
        assert.equal(persisted.dns_server, '');
        assert.equal(persisted.credential_kind, 'agent');
        assert.equal(persisted.remember_login, remember);
        assert.equal(persisted.password, '');
        assert.equal(persisted.api_key, remember ? secret : '');
        assert.equal(ui.run('savedRemoteProfile.server_url'), server);
        assert.equal(ui.run('savedRemoteProfile.trusted'), remember);
        assert.ok(ui.calls.every(call => call.url.startsWith(server+'/agent/')));
    });
}

test('a late accepted owner unlock is retired after native background before its token is adopted', async () => {
    let releaseUnlock;
    const ui = harness(async url => {
        if (url.endsWith('/client/unlock')) {
            await new Promise(resolve => {releaseUnlock = resolve;});
            return response({access_token: 'disposable-owner-session'});
        }
    });
    ui.run("selectedSource='remote';");
    ui.get('remoteCredentialKind').value = 'owner';
    const login = ui.context.handleUnlock({preventDefault() {}}, {automatic: true, secret: 'disposable-password'});
    await until(() => releaseUnlock);
    ui.context.handleNativeBackground();
    releaseUnlock();
    await login;
    const locks = ui.calls.filter(call => call.url.endsWith('/lock'));
    assert.equal(locks.length, 1);
    assert.equal(locks[0].opts.headers.Authorization, 'Bearer disposable-owner-session');
    assert.equal(locks[0].opts.credentials, 'omit');
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), false);
    assert.equal(ui.storage.size, 0);
    assert.ok(!ui.calls.some(call => call.url.endsWith('/client/bootstrap')));
});

test('an automatic key login timeout stays an offline failure and preserves the remembered sign-in', async () => {
    const ui = harness(async (url, opts) => {
        if (url.endsWith('/capabilities')) return new Promise((_, reject) => {
            opts.signal.addEventListener('abort', () => reject(opts.signal.reason), {once: true});
        });
    });
    ui.run("selectedSource='remote'; savedRemoteProfile={server_url:'https://ogygia.example.test',credential_kind:'agent',trusted:true};");
    const login = ui.context.handleUnlock({preventDefault() {}}, {automatic: true, secret: 'disposable-key'});
    await until(() => ui.calls.some(call => call.url.endsWith('/capabilities')));
    const timeout = [...ui.timers.values()].find(timer => timer.ms === 30000);
    assert.ok(timeout);
    timeout.fn();
    await login;
    assert.equal(ui.run('automaticLoginOffline'), true);
    assert.equal(ui.run('automaticLoginSuppressed'), false);
    assert.equal(ui.run('savedRemoteProfile.trusted'), true);
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.match(ui.get('lockError').textContent, /timed out/);
    assert.ok(ui.calls.every(call => call.url.startsWith('https://ogygia.example.test/agent/')));
});

test('an invalid automatic key suppresses retries without deleting its remembered profile or trying owner login', async () => {
    const ui = harness(url => url.endsWith('/capabilities') ? response({detail: 'Invalid API key'}, 401) : undefined);
    ui.run("selectedSource='remote'; savedRemoteProfile={server_url:'https://ogygia.example.test',credential_kind:'agent',trusted:true};");
    await ui.context.handleUnlock({preventDefault() {}}, {automatic: true, secret: 'disposable-invalid'});
    assert.equal(ui.run('automaticLoginSuppressed'), true);
    assert.equal(ui.run('automaticLoginOffline'), false);
    assert.equal(ui.run('savedRemoteProfile.trusted'), true);
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.equal(ui.calls.length, 1);
    assert.ok(ui.calls[0].url.endsWith('/agent/capabilities'));
});

for (const kind of ['owner', 'agent']) test(`a reverse-proxy HTML401 is an invalid ${kind} credential instead of an offline failure`, async () => {
    const ui = harness(url => {
        if (url.endsWith(kind === 'owner' ? '/client/unlock' : '/capabilities')) return {
            ok: false, status: 401, json: async () => {throw new SyntaxError('HTML response');},
        };
    });
    ui.run("savedRemoteProfile={server_url:'https://ogygia.example.test',credential_kind:'" + kind + "',trusted:true};");
    if (kind === 'owner') {
        ui.run("selectedSource='remote';");
        ui.get('remoteCredentialKind').value = 'owner';
        await ui.context.handleUnlock({preventDefault() {}}, {automatic: true, secret: 'disposable-password'});
        assert.equal(ui.run('automaticLoginOffline'), false);
    } else {
        signInAgent(ui);
        ui.get('lockScreen').classList.add('hidden');
        await assert.rejects(ui.context.refreshClientCapabilities(), error => error.status === 401);
        assert.equal(ui.get('lockScreen').classList.contains('hidden'), false);
    }
    assert.equal(ui.run('automaticLoginSuppressed'), true);
    assert.equal(ui.run('savedRemoteProfile.trusted'), true);
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.ok(!ui.calls.some(call => call.url.endsWith('/lock')));
});

for (const kind of ['json', 'blob']) test(`a sibling teardown between headers and ${kind} consumption cannot adopt the stale response`, async () => {
    const ui = harness(url => url.endsWith('/messages/1') || url.endsWith('/inline-images/1') ? response({subject: 'private fixture'}) : undefined);
    signInAgent(ui);
    const actualApiFetch = ui.context.apiFetch;
    ui.context.apiFetch = async (...args) => {
        const acceptedHeaders = await actualApiFetch(...args);
        // A sibling completion tears down the session after the lower-level
        // header check, before api/apiBlob resume and consume the response.
        ui.context.handleNativeBackground();
        return acceptedHeaders;
    };
    const result = kind === 'json' ? ui.context.api('/messages/1') : ui.context.apiBlob('/inline-images/1');
    await assert.rejects(result, error => error.name === 'AbortError');
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.ok(!ui.calls.some(call => call.url.endsWith('/lock')));
});

for (const kind of ['json', 'blob']) test(`a late ${kind} body cannot return private content after key teardown`, async () => {
    let releaseBody;
    const ui = harness(url => {
        if (url.endsWith('/messages/1') || url.endsWith('/inline-images/1')) return {
            ok: true, status: 200, headers: {get: () => null},
            [kind]: async () => {await new Promise(resolve => {releaseBody = resolve;}); return kind === 'json' ? {subject: 'private fixture'} : new Blob(['private fixture']);},
        };
    });
    signInAgent(ui);
    const readBody = kind === 'json' ? ui.context.api('/messages/1') : ui.context.apiBlob('/inline-images/1');
    const outcome = readBody.catch(error => error.name);
    await until(() => releaseBody);
    ui.context.handleNativeBackground();
    releaseBody();
    assert.equal(await outcome, 'AbortError');
    assert.equal(ui.run('remoteAccessToken'), null);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), false);
    assert.ok(!ui.calls.some(call => call.url.endsWith('/lock')));
    assert.ok(ui.calls.every(call => call.opts.credentials === 'omit'));
});

test('native archive download checks live delegated grants before streaming and avoids blob fetch',async()=>{
    const ui=harness();signInAgent(ui);const saves=[];
    ui.context.nativeApi={async save_archive_download(request){saves.push(request);return{status:'saved',bytes:80};}};
    ui.run('desktopClientApi=nativeApi;');ui.context.refreshClientCapabilities=async()=>{};
    await ui.context.apiDownload('/archive/exports/job/parts/0/download','part.zip');
    assert.equal(saves.length,1);assert.equal(saves[0].url,'https://ogygia.example.test/agent/archive/exports/job/parts/0/download');
    assert.equal(saves[0].server_url,'https://ogygia.example.test');assert.equal(saves[0].headers.Authorization,'Bearer disposable-key');assert.equal(saves[0].max_bytes,24*1024*1024);assert.deepEqual(ui.calls,[]);
    await assert.rejects(ui.context.apiDownload('/backups/job/download','backup.zip'),e=>e.status===403);assert.equal(saves.length,1);
});

test('native download waits for current capabilities and rejects a result after vault teardown',async()=>{
    const ui=harness();signInAgent(ui);let releaseCapability,releaseSave,saves=0;
    ui.context.nativeApi={async save_archive_download(){saves++;return new Promise(resolve=>releaseSave=()=>resolve({status:'saved'}));}};
    ui.run('desktopClientApi=nativeApi;');ui.context.refreshClientCapabilities=()=>new Promise(resolve=>releaseCapability=resolve);
    const pending=ui.context.apiDownload('/archive/exports/job/parts/0/download','part.zip');await tick();assert.equal(saves,0);
    releaseCapability();await until(()=>releaseSave);ui.run('clientLifecycleGeneration++;');releaseSave();await assert.rejects(pending,e=>e.name==='AbortError');assert.deepEqual(ui.calls,[]);
});
