import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../ogygia/static/src/js/api-keys.js', import.meta.url), 'utf8') + readFileSync(new URL('../ogygia/static/src/js/archive.js', import.meta.url), 'utf8');
const permissions = readFileSync(new URL('../ogygia/static/src/js/client-permissions.js', import.meta.url), 'utf8');

test('large local backups use native cookie download instead of an application blob', async () => {
    const links = [];
    const context = vm.createContext({
        clientMode: 'local', remoteAccessToken: null, API: '/api', encodeURIComponent,
        document: { createElement: () => ({ click() { this.clicked = true; }, remove() { this.removed = true; } }), body: { appendChild: link => links.push(link) } },
        apiDownload: () => { throw new Error('whole-archive buffering'); },
    });
    vm.runInContext(permissions + source, context);
    await context.downloadVaultBackup('fixture');
    assert.equal(links[0].href, '/api/backups/fixture/download');
    assert.equal(links[0].download, 'ogygia-encrypted-backup.zip');
    assert.equal(links[0].clicked, true);
    assert.equal(links[0].removed, true);
});

test('remote header-authenticated backup keeps the authenticated transport', async () => {
    let received;
    const context = vm.createContext({
        clientMode: 'remote', remoteAccessToken: 'fixture', API: 'https://example.test/api', encodeURIComponent,
        apiDownload: async (...args) => { received = args; },
    });
    vm.runInContext(permissions + source, context);
    await context.downloadVaultBackup('fixture');
    assert.deepEqual(received, ['/backups/fixture/download', 'ogygia-encrypted-backup.zip']);
});

// Native Back, validation lifecycle and explicit commit are covered with the
// integrated Settings surface in test_settings_archive_ui.mjs.
