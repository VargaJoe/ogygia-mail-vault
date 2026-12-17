import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../ogygia/static/src/js/export.js', import.meta.url), 'utf8');
function harness(result) {
    const badge = {textContent: '', title: ''};
    const timers = [];
    let now = 20000;
    const context = vm.createContext({
        clientMode: 'local', clientCapabilities: null,
        API: '/api', filterAccountId: null,
        Date: {now: () => now},
        document: {getElementById: id => id === 'searchInput' ? {} : badge},
        api: async () => result,
        setTimeout: (callback, delay) => {timers.push({callback, delay}); return timers.length;},
        clearTimeout() {},
    });
    vm.runInContext(readFileSync(new URL('../ogygia/static/src/js/client-permissions.js', import.meta.url), 'utf8') + source, context);
    return {context, badge, timers, advance: () => {now += 11000;}};
}

test('completed body search still polls until message list preparation finishes', async () => {
    const status = {ready: true, phase: 'ready', metadata_ready: false, metadata_phase: 'building'};
    const ui = harness(status);
    await ui.context.refreshSearchIndexStatus();
    assert.match(ui.badge.textContent, /Preparing message lists/);
    assert.match(ui.badge.textContent, /Search index ready/);
    assert.equal(ui.timers.length, 1);
    assert.equal(ui.timers[0].delay, 10000);
    status.metadata_ready = true;
    status.metadata_phase = 'ready';
    ui.advance();
    await ui.timers[0].callback();
    assert.equal(ui.badge.textContent, 'Search index ready');
    assert.equal(ui.timers.length, 1);
});

test('failed list preparation preserves mail availability without endless polling', async () => {
    const ui = harness({ready: true, phase: 'ready', metadata_ready: false, metadata_phase: 'error'});
    await ui.context.refreshSearchIndexStatus();
    assert.match(ui.badge.textContent, /interrupted; mail remains available/);
    assert.equal(ui.timers.length, 0);
});

test('older status responses keep the existing completed-search behavior', async () => {
    const ui = harness({ready: true, phase: 'ready'});
    await ui.context.refreshSearchIndexStatus();
    assert.equal(ui.badge.textContent, 'Search index ready');
    assert.equal(ui.timers.length, 0);
});
