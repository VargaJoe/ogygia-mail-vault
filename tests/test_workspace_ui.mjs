import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const read = name => readFileSync(new URL(`../ogygia/static/src/js/${name}.js`, import.meta.url), 'utf8');

function harness(handler) {
    const elements = new Map();
    const statuses = [];
    const calls = [];
    const node = () => {
        const classes = new Set();
        return { value: '', textContent: '', style: {}, dataset: {}, disabled: false, children: [],
            classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c), toggle: (c, on) => on ? classes.add(c) : classes.delete(c) },
            append(...children) { this.children.push(...children); }, replaceChildren(...children) { this.children = children; },
            setAttribute() {}, addEventListener() {},
        };
    };
    const context = vm.createContext({
        window: { ogygiaNative: null, addEventListener() {} }, URLSearchParams, AbortController,
        document: { createElement: node, body: node(), querySelector: () => null, querySelectorAll: () => [],
            getElementById(id) { if (!elements.has(id)) elements.set(id, node()); return elements.get(id); } },
        crypto: { randomUUID: () => 'test-idempotency' },
        setTimeout: () => 1, clearTimeout() {},
        api: async (path, opts = {}) => { calls.push({ path, body: opts.body && JSON.parse(opts.body) }); return handler(path, opts); },
        setStatus: text => statuses.push(text), isAbortError: err => err.name === 'AbortError',
        loadFolders() {}, loadLabels() {}, closeReader() {}, closeMobileSidebar() {},
        confirm: () => true, prompt: () => null,
    });
    vm.runInContext(read('state') + read('client-permissions') + read('workspace') + read('bulk') + read('emails'), context);
    vm.runInContext('renderEmailList = () => {}; showWorkspacePanel = async () => {};', context);
    return { context, calls, statuses, run: text => vm.runInContext(text, context), get: id => context.document.getElementById(id) };
}

test('all-matches preview applies its captured IDs instead of re-running the search', async () => {
    const ui = harness(path => path === '/bulk' ? { message_ids: [7, 8], items: [{ id: 7, status: 'changed' }], operation_id: 'op' } : { items: [], count: 0 });
    ui.run('workspaceUseAllMatches = true; workspaceFilters = {all_folders: true, recipient: "cc@example.test"};');
    await ui.context.previewWorkspaceBulk('label_add', 'Reviewed');
    assert.equal(ui.calls[0].body.dry_run, true);
    assert.equal(ui.calls[0].body.selector.recipient, 'cc@example.test');
    await ui.context.applyWorkspaceBulk();
    const applied = ui.calls.find(call => call.path === '/bulk' && !call.body.dry_run).body;
    assert.deepEqual(applied.message_ids, [7, 8]);
    assert.equal(applied.selector, undefined);
    assert.equal(applied.idempotency_key, 'test-idempotency');
    assert.equal(ui.run('workspaceLastOperation'), 'op');
});

test('preview and apply failures stay visible and keep the retry selection', async () => {
    const ui = harness(() => { throw new Error('Denied account'); });
    ui.run('selectedIds = new Set([9]);');
    await ui.context.bulkMarkRead(true);
    assert.equal(ui.run('selectedIds.has(9)'), true);
    assert.match(ui.get('workspaceNoticeText').textContent, /Denied account/);
    ui.run('workspacePreview = {request:{message_ids:[9],action:"read"},result:{message_ids:[9]},idempotencyKey:"keep"};');
    await ui.context.applyWorkspaceBulk();
    assert.equal(ui.run('workspacePreview.idempotencyKey'), 'keep');
    assert.equal(ui.run('selectedIds.has(9)'), true);
});

test('undo conflicts explicitly report that newer edits were kept', async () => {
    const ui = harness(path => path.includes('/undo') ? { items: [{ id: 2, status: 'conflict' }] } : { items: [], count: 0 });
    ui.run('workspaceLastOperation = "operation";');
    await ui.context.undoLastBulk();
    assert.match(ui.get('workspaceNoticeText').textContent, /1 conflict.*newer edits were kept/);
    assert.equal(ui.run('workspaceLastOperation'), null);
});

test('rich queries retain account, recipient/Cc, read and cursor pagination', async () => {
    const ui = harness(() => ({ items: [], count: 80, next_cursor: 'opaque-next' }));
    ui.run('workspaceFilters = {account_ids:[2,3],all_folders:true,recipient:"cc@example.test",is_read:false};');
    await ui.context.loadEmails();
    await ui.context.nextPage();
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.deepEqual(ui.calls[0].body.filters.account_ids, [2, 3]);
    assert.equal(ui.calls[0].body.filters.is_read, false);
    assert.equal(ui.calls[0].body.filters.recipient, 'cc@example.test');
    assert.equal(ui.calls[1].body.cursor, 'opaque-next');
    ui.context.prevPage(); await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(ui.calls[2].body.cursor, null);
});

test('stale query response cannot replace a newer result', async () => {
    let resolveOld; let index = 0;
    const ui = harness(() => ++index === 1 ? new Promise(resolve => { resolveOld = resolve; }) : { items: [{ id: 20 }], count: 1, next_cursor: null });
    const first = ui.context.loadEmails(); await ui.context.loadEmails();
    resolveOld({ items: [{ id: 10 }], count: 40, next_cursor: 'old' }); await first;
    assert.equal(ui.run('emails[0].id'), 20);
    assert.equal(ui.run('totalEmails'), 1);
});

test('remote bootstrap establishes the cursor before navigating beyond its first page', async () => {
    const ui = harness(path => path === '/query' ? {items: [], count: 80, next_cursor: 'bootstrap-next'} : {views: []});
    Object.assign(ui.context, {perfNow: () => 0, renderAccountFilter() {}, renderFolders() {}, renderLabels() {}, setVaultFileName() {}, resumeSyncIfActive() {}});
    vm.runInContext(read('vault'), ui.context);
    ui.context.enterApp({messages: [], accounts: [], labels: [], folders: [], total: 80, status: {}, folder: 'INBOX'});
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(ui.run('workspaceNextCursor'), 'bootstrap-next');
    ui.context.nextPage();
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(ui.calls.filter(call => call.path === '/query')[1].body.cursor, 'bootstrap-next');
});

test('job stop and retry surface failures; stopping disables repeated stop', async () => {
    const ui = harness(() => { throw new Error('Job is outside scope'); });
    ui.context.renderWorkspaceJobControls({ id: 'job', status: 'stopping' });
    assert.equal(ui.get('stopSyncBtn').disabled, true);
    await ui.context.stopWorkspaceJob('job');
    assert.match(ui.statuses.at(-1), /Job is outside scope/);
    await ui.context.retryWorkspaceJob('job');
    assert.match(ui.statuses.at(-1), /Retry failed/);
});

test('literal names and warnings enter the DOM through textContent', () => {
    const ui = harness(() => ({}));
    const node = ui.context.workspaceNode('p', '<img src=x onerror=alert(1)>');
    assert.equal(node.textContent, '<img src=x onerror=alert(1)>');
    assert.equal(node.innerHTML, undefined);
});

test('transport rejects replies from an earlier vault and formats structured failures', async () => {
    let resolveFetch;
    const context = vm.createContext({
        clientLifecycleGeneration: 0, API: '/api', clientMode: 'local', remoteAccessToken: null,
        AbortController, setTimeout, clearTimeout,
        fetch: () => new Promise(resolve => { resolveFetch = resolve; }),
    });
    vm.runInContext(read('client-permissions') + read('utils'), context);
    const old = context.api('/bulk', { method: 'POST', body: '{}' });
    context.clientLifecycleGeneration++;
    resolveFetch({ ok: true, json: async () => ({ operation_id: 'old-vault' }) });
    await assert.rejects(old, error => error.name === 'AbortError');
    context.fetch = async () => ({ ok: false, json: async () => ({ detail: { message: 'This vault is already syncing.' } }) });
    await assert.rejects(context.api('/jobs'), /This vault is already syncing/);
});

test('obsolete preview failure cannot clear a new vault preview', async () => {
    let rejectOld;
    const ui = harness(() => new Promise((_, reject) => { rejectOld = reject; }));
    ui.run('selectedIds = new Set([5]);');
    const old = ui.context.bulkStar();
    ui.run('clientLifecycleGeneration++; workspacePreview = {idempotencyKey:"new-vault"};');
    rejectOld(new Error('The vault session changed.')); await old;
    assert.equal(ui.run('workspacePreview.idempotencyKey'), 'new-vault');
    assert.equal(ui.statuses.length, 0);
});
