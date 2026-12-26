import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../ogygia/static/src/js/sync.js', import.meta.url), 'utf8');

function harness(status) {
    const elements = new Map();
    const timers = new Map();
    const statuses = [];
    const context = vm.createContext({
        clientMode: 'local', clientCapabilities: null,
        clientLifecycleGeneration: 0,
        accounts: [], filterAccountId: null,
        document: {
            addEventListener() {},
            querySelectorAll() { return []; },
            getElementById(id) {
                if (!elements.has(id)) {
                    const classes = new Set(['hidden']);
                    elements.set(id, {
                        textContent: '', style: {}, disabled: false,
                        classList: {
                            add: value => classes.add(value),
                            remove: value => classes.delete(value),
                            contains: value => classes.has(value),
                            toggle(value, active) {
                                if (active) classes.add(value);
                                else classes.delete(value);
                            },
                        },
                    });
                }
                return elements.get(id);
            },
        },
        setTimeout(fn, delay) { const id = {}; timers.set(id, { fn, delay }); return id; },
        clearTimeout(id) { timers.delete(id); },
        api: async () => status,
        setStatus(value) { statuses.push(value); }, loadEmails() {}, loadFolders() {}, loadLabels() {},
    });
    vm.runInContext(readFileSync(new URL('../ogygia/static/src/js/client-permissions.js', import.meta.url), 'utf8') + source, context);
    return { context, timers, statuses, get: id => context.document.getElementById(id) };
}

test('a short IDLE import completed between polls refreshes the inbox once', async () => {
    const ui = harness({in_progress:false, job:{id:'fixture-job', initiator:{type:'idle'}},
        last_result:{1:{INBOX:2}}});
    let loads = 0;
    ui.context.loadEmails = () => loads++;
    ui.context.resumeSyncIfActive({});
    await ui.context.pollSync();
    await ui.context.pollSync();
    assert.equal(loads, 1);
    assert.match(ui.statuses[0], /2 new message/);
});

const warning = {
    warning_code: 'uidvalidity_changed', account_name: '<img src=x>', folder: 'INBOX',
    previous_uidvalidity: 10, uidvalidity: 20,
};

test('active reset explains preservation using literal account/mailbox text', () => {
    const ui = harness();
    ui.context.renderSyncProgress({ phase: 'mailbox_identity_reset', ...warning }, true);
    const panel = ui.get('syncIdentityWarning');
    assert.equal(panel.classList.contains('hidden'), false);
    assert.match(panel.textContent, /<img src=x> \/ INBOX/);
    assert.match(panel.textContent, /Existing vault emails were kept/);
    assert.match(panel.textContent, /may appear as copies/);
});

test('SMTP test sources never trigger IMAP sync and remain disabled across permission refresh', async () => {
    const ui = harness();let requests=0;ui.context.api=async()=>{requests++;return {};};
    ui.context.accounts=[{id:1,source_kind:'imap'},{id:2,source_kind:'smtp_capture'}];ui.context.filterAccountId=2;
    ui.context.setSyncControlsRunning(false);
    assert.equal(ui.get('syncBtn').disabled,true);assert.match(ui.get('syncBtn').title,/arrives directly/);
    ui.get('syncBtn').disabled=false;ui.context.applyClientPermissions();assert.equal(ui.get('syncBtn').disabled,true);
    await ui.context.syncNow();assert.equal(requests,0);assert.match(ui.statuses.at(-1),/no IMAP sync/);
    ui.context.filterAccountId=1;ui.context.setSyncControlsRunning(false);assert.equal(ui.get('syncBtn').disabled,false);
    ui.context.accounts=[{id:2,source_kind:'smtp_capture'}];ui.context.filterAccountId=null;await ui.context.syncNow();assert.equal(requests,0);
});

test('completed reset remains visible without the five-second hide timer', async () => {
    const ui = harness({ in_progress: false, progress: {
        phase: 'complete_with_warnings', warnings: [warning],
    }, last_result: { INBOX: 1, _warnings: [warning] } });
    vm.runInContext('syncPollingEnabled = true; syncWasInProgress = true;', ui.context);
    await ui.context.pollSync();
    assert.equal(ui.get('syncProgressPanel').classList.contains('hidden'), false);
    assert.equal(ui.get('syncIdentityWarning').classList.contains('hidden'), false);
    assert.equal([...ui.timers.values()].some(timer => timer.delay === 5000), false);
});

test('reopening owner UI restores completed agent reset warnings', () => {
    const ui = harness();
    ui.context.resumeSyncIfActive({ sync_in_progress: false, sync_progress: {
        phase: 'complete_with_warnings', warnings: [warning],
    } });
    assert.equal(ui.get('syncIdentityWarning').classList.contains('hidden'), false);
    assert.equal(ui.get('syncProgressPanel').classList.contains('hidden'), false);
    ui.context.renderSyncProgress({ phase: 'complete', warnings: [] }, false);
    assert.equal(ui.get('syncIdentityWarning').classList.contains('hidden'), true);
    ui.context.resetSyncUi();
    assert.equal(ui.get('syncProgressPanel').classList.contains('hidden'), true);
});

test('phantom list escapes opaque identity keys containing mailbox markup', async () => {
    const ui = harness({ emails: [{ id: 7, uid: 'imap:["<img src=x>",20,"1"]' }] });
    ui.context.filterAccountId = null;
    ui.context.escapeHtml = value => String(value).replace(/&/g, '&amp;')
        .replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    vm.runInContext(readFileSync(new URL('../ogygia/static/src/js/phantom.js', import.meta.url), 'utf8'), ui.context);
    await ui.context.showPhantomEmails();
    assert.match(ui.get('phantomList').innerHTML, /&lt;img src=x&gt;/);
    assert.doesNotMatch(ui.get('phantomList').innerHTML, /<img src=x>/);
});

test('clean agent sync completed between polls clears an older identity warning', async () => {
    const ui = harness({ in_progress: false, progress: { phase: 'complete', warnings: [] },
        last_result: { INBOX: 2 } });
    ui.context.renderSyncProgress({ phase: 'complete_with_warnings', warnings: [warning] }, false);
    vm.runInContext('syncPollingEnabled = true; syncWasInProgress = false;', ui.context);
    await ui.context.pollSync();
    assert.equal(ui.get('syncIdentityWarning').classList.contains('hidden'), true);
    assert.equal(ui.get('syncProgressPanel').classList.contains('hidden'), true);
    assert.equal(ui.statuses.at(-1), 'Sync complete: 2 new message(s)');
});
