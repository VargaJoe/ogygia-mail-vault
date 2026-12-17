import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

function harness(handler, approved = true) {
    const calls = [], statuses = [], refreshes = [];
    const context = vm.createContext({
        window: { ogygiaNative: null },
        document: { getElementById: () => ({ textContent: '', classList: { add() {}, remove() {} } }) },
        URL, URLSearchParams, AbortController, console,
        setTimeout: () => 1, clearTimeout() {},
        confirm: () => approved, prompt: () => null,
        fetch: async (path, opts = {}) => {
            calls.push({ path, ...opts, body: opts.body && JSON.parse(opts.body) });
            const reply = await handler(path, opts);
            const status = typeof reply.status === 'number' ? reply.status : 200;
            return { ok: status < 400, status, json: async () => reply.payload || reply };
        },
        loadEmails: async () => refreshes.push('messages'),
        loadFolders: async () => refreshes.push('folders'),
        loadLabels: async () => refreshes.push('labels'),
        renderEmailViewer() {}, _loadEmailContentAsync() {},
        clearSelection() {}, showWorkspaceNotice: text => statuses.push(text),
        currentWorkspaceQuery: () => ({ folder: 'Trash' }),
    });
    for (const name of ['state', 'client-permissions', 'utils', 'folders', 'bulk']) {
        vm.runInContext(readFileSync(new URL(`../ogygia/static/src/js/${name}.js`, import.meta.url), 'utf8'), context);
    }
    context.setStatus = text => statuses.push(text);
    // Folder implementations are overridden so the test observes refreshes only.
    context.loadFolders = async () => refreshes.push('folders');
    return { context, calls, statuses, refreshes, run: source => vm.runInContext(source, context) };
}

test('single edit sends displayed revision and adopts server revision for the next edit', async () => {
    const ui = harness(() => ({ status: 'ok', id: 8, workspace_revision: 5, is_read: 1 }));
    ui.run('emails = [{id:8,workspace_revision:4}]; currentEmail = {id:8,workspace_revision:4};');
    await ui.run("mutateLocalMessage(currentEmail, '/read', {method:'PATCH',body:JSON.stringify({is_read:true})})");
    assert.equal(ui.calls[0].headers['If-Match'], '4');
    assert.equal(ui.run('currentEmail.workspace_revision'), 5);
    assert.equal(ui.run('emails[0].workspace_revision'), 5);
    await ui.run("mutateLocalMessage(currentEmail, '/flag', {method:'PATCH',body:JSON.stringify({is_flagged:true})})");
    assert.equal(ui.calls[1].headers['If-Match'], '5');
});

test('stale edit refreshes message and counts without retrying the mutation', async () => {
    const ui = harness((path, opts) => opts.method === 'PATCH'
        ? { status: 412, payload: { detail: { code: 'revision_stale', message: 'Refresh', current_revision: 7 } } }
        : { id: 8, workspace_revision: 7, is_read: 0 });
    ui.run('currentEmailId=8; currentEmail={id:8,workspace_revision:4};');
    await assert.rejects(ui.run("mutateLocalMessage(currentEmail, '/read', {method:'PATCH',body:'{\"is_read\":true}'})"), err => err.status === 412);
    assert.equal(ui.calls.filter(call => call.method === 'PATCH').length, 1);
    assert.equal(ui.run('currentEmail.workspace_revision'), 7);
    assert.deepEqual(ui.refreshes.sort(), ['folders', 'labels', 'messages']);
    assert.match(ui.statuses.at(-1), /review it before trying again/);
});

test('purge cancellation never applies and confirmation applies only captured preview ID', async () => {
    const makeReply = path => path.endsWith('/preview')
        ? { preview_id: 'captured', count: 2, total_bytes: 1234 }
        : { status: 'ok', count: 2 };
    const cancelled = harness(makeReply, false);
    assert.equal(await cancelled.context.previewAndApplyPurge({ message_ids: [1, 2] }), false);
    assert.equal(cancelled.calls.length, 1);
    const approved = harness(makeReply);
    assert.equal(await approved.context.previewAndApplyPurge({ message_ids: [1, 2] }), true);
    assert.deepEqual(approved.calls[1].body, { preview_id: 'captured' });
    assert.equal(approved.calls[0].body.max_items, 1000);
});

test('all-matches purge snapshots bounded query IDs and refuses oversized results', async () => {
    const ui = harness(path => path.endsWith('/query')
        ? { items: [{ id: 4 }, { id: 5 }], count: 2 }
        : path.endsWith('/preview') ? { preview_id: 'bounded', count: 2, total_bytes: 1 } : { count: 2 });
    ui.run("currentFolder='Trash';workspaceUseAllMatches=true;");
    await ui.context.bulkDelete();
    assert.deepEqual(ui.calls.find(call => call.path.endsWith('/preview')).body.message_ids, [4, 5]);
    const tooLarge = harness(() => ({ items: [{ id: 1 }], count: 1001 }));
    tooLarge.run("currentFolder='Trash';workspaceUseAllMatches=true;");
    await tooLarge.context.bulkDelete();
    assert.equal(tooLarge.calls.length, 1);
    assert.match(tooLarge.statuses.at(-1), /limited to 1,000/);
});
