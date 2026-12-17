import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

test('native archive adapter forwards only transient bounded request and cancels without touching saved profile', async () => {
  const calls = [];
  const archive = {
    async saveArchiveDownload(request) { calls.push(request); return {status:'saved', bytes:123}; },
    async cancelArchiveDownloads() { calls.push('cancel'); return {status:'cancelled'}; },
  };
  const context = vm.createContext({window:{}, URL,
    Capacitor:{getPlatform:()=>'android'}, Preferences:{},
    registerPlugin:name=>name === 'ArchiveFile' ? archive : {},
  });
  vm.runInContext(readFileSync(new URL('../mobile/src/native-bridge.js', import.meta.url),'utf8').replace(/^import .*;\r?\n/gm,''),context);
  const request = {url:'https://mail.example.test/agent/exports/' + 'a'.repeat(32) + '/download',
    server_url:'https://mail.example.test', headers:{Authorization:'Bearer disposable-fixture'},
    max_bytes:123,filename:'fixture.zip',password:'must-not-forward',profile:'must-not-forward'};
  assert.equal((await context.window.ogygiaNative.save_archive_download(request)).status,'saved');
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0])), {
    url:request.url,server_url:request.server_url,headers:request.headers,max_bytes:123,filename:'fixture.zip',
  });
  assert.notEqual(calls[0].headers,request.headers);
  assert.equal((await context.window.ogygiaNative.cancel_archive_downloads()).status,'cancelled');
  assert.equal(calls[1],'cancel');
});
