import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const read = name => readFileSync(new URL(`../ogygia/static/src/js/${name}.js`, import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
    let resolve;
    const promise = new Promise(done => {resolve = done;});
    return {promise, resolve};
};
const response = value => ({ok: true, status: 200, headers: {get: () => null}, json: async () => value});
const permissions = {permissions: ['read'], account_ids: [1], features: [], limits: {}};
const profile = {server_url: 'https://ogygia.example.test', vault_name: 'fixture', credential_kind: 'agent',
    trusted: true, api_key: 'disposable-saved-credential'};
const bootstrap = {messages: [], accounts: [], folders: [], labels: [], total: 0, folder: 'INBOX',
    status: {locked: false, vault_name: 'fixture', sync_in_progress: false}, capabilities: permissions};

function harness(handler = () => undefined) {
    const elements = new Map(), calls = [], listeners = new Map(), timers = new Map();
    let nextTimer = 1;
    const node = () => {
        const classes = new Set(), attributes = new Set();
        return {value: '', type: '', textContent: '', innerHTML: '', dataset: {}, style: {}, disabled: false, checked: false,
            classList: {add: name => classes.add(name), remove: name => classes.delete(name), contains: name => classes.has(name),
                toggle(name, enabled) {if (enabled) classes.add(name); else classes.delete(name);}},
            closest() {return this;}, setAttribute(name) {attributes.add(name);}, hasAttribute: name => attributes.has(name),
            toggleAttribute(name, enabled) {if (enabled) attributes.add(name); else attributes.delete(name);},
            replaceChildren() {}, append() {}, addEventListener() {}, focus() {}, remove() {}};
    };
    const get = id => {if (!elements.has(id)) elements.set(id, node()); return elements.get(id);};
    const context = vm.createContext({
        window: {ogygiaNative: null, location: {protocol: 'http:', search: '?client=desktop'},
            addEventListener(name, listener, options) {
                if (!listeners.has(name)) listeners.set(name, []);
                listeners.get(name).push({listener, once: options?.once});
            }, matchMedia: () => ({matches: false}), localStorage: {getItem: () => null, setItem() {}, removeItem() {}}},
        document: {body: node(), hidden: false, getElementById: get, createElement: node,
            querySelectorAll: () => [], querySelector: () => null, addEventListener() {}},
        URL, URLSearchParams, AbortController, AbortSignal, queueMicrotask, console,
        setTimeout(fn, ms) {const id = nextTimer++; timers.set(id, {fn, ms}); return id;}, clearTimeout: id => timers.delete(id),
        setInterval: () => nextTimer++, clearInterval() {}, isAbortError: error => error?.name === 'AbortError', perfNow: () => 0,
        closeReader() {}, closeMobileSidebar() {}, renderEmailList() {}, renderAccountFilter() {}, renderFolders() {},
        renderLabels() {}, _renderPagination() {}, refreshVaultList() {},
        async fetch(url, opts = {}) {
            calls.push({url, opts});
            const supplied = await handler(url, opts);
            if (supplied !== undefined) return supplied;
            if (url.endsWith('/capabilities')) return response(permissions);
            if (url.endsWith('/client/bootstrap')) return response(bootstrap);
            if (url.endsWith('/views')) return response({views: []});
            if (url.endsWith('/sync/status')) return response({in_progress: false, progress: null, last_result: null});
            if (url.endsWith('/status?include_sync=false')) return response({locked: true});
            throw new Error('Unexpected request: ' + url);
        },
    });
    for (const name of ['state', 'client-permissions', 'utils', 'workspace', 'sync', 'vault']) vm.runInContext(read(name), context);
    context.refreshWorkspaceActivity = () => {};
    get('mainApp').classList.add('hidden');
    get('lockScreen').inert = true;
    const dispatch = name => {
        const entries = [...(listeners.get(name) || [])];
        listeners.set(name, entries.filter(entry => !entry.once));
        for (const {listener} of entries) listener();
    };
    return {context, get, calls, timers, dispatch, run: source => vm.runInContext(source, context),
        start: () => vm.runInContext(read('init'), context)};
}

async function until(condition) {
    for (let index = 0; index < 20 && !condition(); index++) await tick();
    assert.ok(condition(), 'Expected startup boundary was not reached');
}

test('delayed desktop bridge shares initialization and covers the form until remembered bootstrap completes', async () => {
    const initialProfile = deferred(), mailbox = deferred();
    let profileReads = 0, mailboxRequested = false;
    const ui = harness(async url => {
        if (url.endsWith('/client/bootstrap')) {mailboxRequested = true; await mailbox.promise; return response(bootstrap);}
    });
    const startup = ui.start();
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), false);
    ui.context.window.pywebview = {api: {load_remote_profile() {
        profileReads++;
        return profileReads === 1 ? initialProfile.promise : Promise.resolve(profile);
    }}};
    ui.dispatch('pywebviewready');
    await tick();
    assert.equal(profileReads, 1, 'The ready listener and startup continuation must await the same initialization');
    assert.equal(ui.calls.some(call => call.url.endsWith('/status?include_sync=false')), false);
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), false);
    assert.equal(ui.get('lockScreen').inert, true);
    initialProfile.resolve(profile);
    await until(() => mailboxRequested);
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), false);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), true);
    mailbox.resolve();
    await startup;
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), true);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), true);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), false);
});

test('stale startup completion cannot uncover a newer foreground remembered-login attempt', async () => {
    const initialProfile = deferred(), foregroundProfile = deferred();
    let profileReads = 0;
    const ui = harness();
    ui.context.window.pywebview = {api: {load_remote_profile() {
        profileReads++;
        return profileReads === 1 ? initialProfile.promise : foregroundProfile.promise;
    }}};
    const startup = ui.start();
    assert.equal(profileReads, 1);
    ui.context.handleNativeBackground();
    ui.context.handleNativeForeground();
    await until(() => profileReads === 2);
    const reconnect = ui.run('automaticLoginPending');
    initialProfile.resolve(profile);
    await startup;
    assert.ok(ui.run('automaticLoginPending'), 'The newer native profile read is still pending');
    assert.equal(ui.run('savedRemoteProfile'), null, 'The retired startup profile must not be applied');
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), false);
    assert.equal(ui.get('lockScreen').inert, true);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), true);
    foregroundProfile.resolve(profile);
    await reconnect;
    assert.equal(ui.get('signInLoading').classList.contains('hidden'), true);
    assert.equal(ui.get('lockScreen').classList.contains('hidden'), true);
    assert.equal(ui.get('mainApp').classList.contains('hidden'), false);
});
