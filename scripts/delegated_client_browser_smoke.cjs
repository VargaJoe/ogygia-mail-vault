/* Real HTTP + packaged local UI, with disposable SQLCipher fixture only.
 * Usage: node scripts/delegated_client_browser_smoke.cjs <fixture-directory>
 * PLAYWRIGHT_MODULE_PATH may name an installed Playwright package.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
const directory = path.resolve(process.argv[2]);
const fixture = JSON.parse(fs.readFileSync(path.join(directory, 'fixture.json'), 'utf8'));
const server = process.env.OGYGIA_SMOKE_SERVER || 'http://127.0.0.1:8772';
const localUI = process.env.OGYGIA_SMOKE_UI || 'http://127.0.0.1:8773';

(async () => {
    const browser = await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless:true});
    const context = await browser.newContext({acceptDownloads:true});
    context.setDefaultTimeout(20000);
    // The adapter calls real ClientProfileStore/Windows DPAPI through loopback
    // fixture routes; pywebview itself is represented by the browser binding.
    const profileCalls = [];
    const loadProfile = async () => {
        const response = await context.request.get(server+'/fixture/profile');
        assert.equal(response.status(),200);
        return response.json();
    };
    await context.exposeBinding('__fixtureLoadRemoteProfile', async () => {
        profileCalls.push({operation:'load'});
        return loadProfile();
    });
    await context.exposeBinding('__fixtureSaveRemoteProfile', async (_source, profile) => {
        const response = await context.request.post(server+'/fixture/profile',{data:profile});
        assert.equal(response.status(),200);
        const saved = await response.json();
        profileCalls.push({operation:'save',kind:profile.credential_kind,trusted:saved.trusted});
        return saved;
    });
    await context.exposeBinding('__fixtureForgetRemoteProfile', async () => {
        const response = await context.request.delete(server+'/fixture/profile');
        assert.equal(response.status(),200);
        profileCalls.push({operation:'forget'});
        return response.json();
    });
    await context.addInitScript(() => {
        window.__fixtureDocumentId = Math.random().toString(36);
        window.pywebview = {api:{
            load_remote_profile:() => window.__fixtureLoadRemoteProfile(),
            save_remote_profile:profile => window.__fixtureSaveRemoteProfile(profile),
            forget_remote_profile:() => window.__fixtureForgetRemoteProfile(),
        }};
    });
    const page = await context.newPage();
    const requests = [], failures = [], failureStacks = [], timings = [];
    const fixtureSecrets = Object.values(fixture.keys).map(key => key.secret);
    page.on('pageerror', error => {failures.push(error.message); failureStacks.push(error.stack);});
    let dismissNextDialog = false;
    page.on('dialog', dialog => {
        const dismiss = dismissNextDialog;
        dismissNextDialog = false;
        return dismiss ? dialog.dismiss() : dialog.accept();
    });
    page.on('request', request => {
        const url = new URL(request.url());
        if (url.origin === server) requests.push({path:url.pathname,method:request.method(),cookie:request.headers().cookie});
        for (const secret of fixtureSecrets) assert(!request.url().includes(secret), 'credential leaked in URL');
    });
    async function signIn(name, owner = false, remember = false) {
        await page.locator('#signInLoading').waitFor({state:'hidden'});
        await page.evaluate(async () => { if (!document.getElementById('mainApp').classList.contains('hidden')) await lockVault(); switchSource('remote', false); });
        await page.locator('#remoteServerUrl').fill(server);
        await page.locator('#remoteCredentialKind').selectOption(owner ? 'owner' : 'agent');
        if (owner) await page.locator('#remoteVaultName').fill(fixture.vault);
        await page.locator('#trustRemotePassword').setChecked(remember);
        await page.locator('#unlockPassword').fill(owner ? fixture.password : fixture.keys[name].secret);
        await page.locator('#unlockBtn').click();
        await page.waitForFunction(() => !document.getElementById('mainApp').classList.contains('hidden'), null, {timeout:20000});
        console.log('Signed in: ' + (owner ? 'owner' : name));
    }
    async function waitFixtureIdle() {
        let runtime;
        await page.waitForFunction(() => !syncPollRequestActive && !workspaceRefreshActive && !capabilityRefreshPromise);
        let idleSamples = 0;
        for (let attempt=0;attempt<50;attempt++) {
            runtime = await (await context.request.get(server+'/fixture/runtime')).json();
            idleSamples = !runtime.leases && !runtime.opening && !runtime.maintenance ? idleSamples+1 : 0;
            if (idleSamples >= 3) return;
            await page.waitForTimeout(100);
        }
        throw new Error('Fixture did not release active vault work: '+JSON.stringify(runtime));
    }
    try {
        await page.goto(localUI);
        const firstStart = performance.now();
        await signIn('read');
        timings.push({name:'key_login_to_list_ms',ms:performance.now()-firstStart});
        assert.equal(page.url(), localUI + '/');
        assert.equal(await page.evaluate(() => emails.length), 6);
        assert.deepEqual(await page.evaluate(() => accounts.map(a => a.id)), [fixture.accounts[0]]);
        assert.equal(await page.evaluate(() => totalEmails), 6);
        const beforeOpen = requests.length;
        await page.locator('.email-item').first().click();
        await page.waitForFunction(() => currentEmail?.body?.includes('fixture body'));
        assert.equal(await page.evaluate(() => Boolean(currentEmail.is_read)), false);
        assert(!requests.slice(beforeOpen).some(r => r.method !== 'GET' && !['/agent/exports','/agent/query','/agent/query/count'].includes(r.path)));
        const directDeny = await page.evaluate(async () => {
            const results=[];
            for (const action of [() => toggleReadStatus(), () => syncNow(), () => showCreateApiKeyForm(), () => showCreateFolderDialog(), () => showChangePasswordDialog()]) {
                try { await action(); results.push('allowed'); } catch (error) { results.push(error.status); }
            }
            return results;
        });
        assert.deepEqual(directDeny, [403,403,403,403,403]);
        assert.equal(await page.locator('#syncBtn').isVisible(), false);
        const foreign = fixture.messages.find(m => m.account_id === fixture.accounts[1]);
        const denied = await context.request.get(server + '/agent/messages/' + foreign.id, {headers:{Authorization:'Bearer '+fixture.keys.read.secret}});
        assert.equal(denied.status(), 403);
        const directWrite = await context.request.patch(server + '/agent/messages/' + fixture.messages[0].id + '/read', {headers:{Authorization:'Bearer '+fixture.keys.read.secret,'If-Match':'0'},data:{is_read:true}});
        assert.equal(directWrite.status(), 403);
        await page.evaluate(async () => { await showEmailThread(); });
        assert(!await page.locator('#threadContent').innerText().then(t => t.includes('Foreign')));
        await page.evaluate(() => closeModal('threadModal'));
        for (const action of [() => page.evaluate(async () => { selectLabel('Fixture'); await loadEmails(); }),
                              () => page.evaluate(async () => { selectFolder('INBOX'); await loadEmails(); })]) {
            const started = performance.now(); await action(); timings.push({name:'navigation_ms',ms:performance.now()-started});
        }
        await page.locator('#searchInput').fill('Foreign');
        await page.waitForFunction(() => emails.length === 0);
        await page.locator('#searchInput').fill('');
        await page.waitForFunction(() => emails.length === 6);
        await page.locator('.email-item').first().click();
        await page.waitForFunction(() => currentEmail?.attachments?.length > 0);
        const downloadWait = page.waitForEvent('download');
        await page.evaluate(() => downloadRawMessage());
        const download = await downloadWait;
        await download.saveAs(path.join(directory,'read-message.eml'));
        assert(fs.readFileSync(path.join(directory,'read-message.eml'),'utf8').includes('Allowed'));
        const attachmentWait = page.waitForEvent('download');
        await page.evaluate(() => downloadAttachment(currentEmail.attachments[0].id));
        await (await attachmentWait).saveAs(path.join(directory,'read-attachment.png'));
        assert.equal(fs.readFileSync(path.join(directory,'read-attachment.png')).subarray(1,4).toString(), 'PNG');
        assert(!requests.some(r => r.path.startsWith('/api/')), 'key login invoked owner API');
        assert(!requests.some(r => r.cookie), 'delegated request sent cookies');
        assert(!await page.evaluate(() => JSON.stringify(localStorage)).then(s => Object.values(fixture.keys).some(k => s.includes(k.secret))));

        await signIn('reader_writer');
        await page.locator('.email-item').first().click();
        await page.waitForFunction(() => currentEmail?.is_read);
        await page.evaluate(async () => { await toggleFlag(); });
        assert.equal(await page.evaluate(() => Boolean(currentEmail.is_flagged)), true);
        await page.evaluate(async () => { await deleteCurrentEmail(); });
        await page.evaluate(async () => { selectFolder('Trash'); await loadEmails(); });
        await page.locator('.email-item').first().click();
        await page.waitForFunction(() => currentEmail?.folder === 'Trash');
        await page.evaluate(async () => { await restoreCurrentEmail(); });

        for (const name of ['sync','manage_accounts','manage_sync','manage_keys','remote_write','purge','backup','restore']) {
            await signIn(name);
            assert.equal(await page.evaluate(() => emails.length), 0, name+' gained implicit read');
            if (name === 'sync' || name === 'manage_sync') {
                await page.evaluate(name => name === 'sync' ? showWorkspacePanel('sync') : showSettings('accounts'),name);
                assert(await page.locator(name === 'sync' ? '#workspacePanelBody' : '#settingsPanel-accounts').innerText().then(t => t.includes(name === 'sync' ? 'Sync selected folders now' : 'Save account schedule')));
                if (name === 'manage_sync') {
                    await page.getByRole('button',{name:'Save account schedule',exact:true}).click();
                    await page.waitForFunction(() => document.getElementById('statusText').textContent.includes('Account schedule saved'));
                }
            } else if (name === 'manage_accounts') {
                await page.evaluate(() => showAccountsPanel());
                await page.evaluate(id => editAccount(id), fixture.accounts[0]);
                await page.locator('#acctName').fill('Allowed edited fixture');
                await page.evaluate(() => saveAccount({preventDefault(){}}));
            } else if (name === 'manage_keys') {
                await page.evaluate(async () => { await showSettings('keys'); showCreateApiKeyForm(); });
                await page.locator('#apiKeyName').fill('Fixture descendant');
                await page.locator('#apiKeyPerm_manage_keys').check();
                await page.getByRole('button',{name:'Create',exact:true}).click();
                await page.waitForFunction(() => document.getElementById('apiKeyValue').textContent.length > 20);
            } else if (name === 'remote_write') {
                await page.evaluate(() => showWorkspacePanel('remote'));
                assert(await page.locator('#workspacePanelBody').innerText().then(t => t.includes('Preview')));
            } else if (name === 'purge') {
                const beforePanel = requests.length;
                await page.getByRole('button',{name:'Settings',exact:true}).click();
                await page.getByRole('tab',{name:'Mail operations',exact:true}).click();
                await page.locator('#wsPurgeSubmit').waitFor();
                assert.equal(await page.locator('#wsPurgeMode').isVisible(),true);
                assert(!requests.slice(beforePanel).some(request => /\/agent\/(?:query|messages|accounts|folders|labels|views|filters|events)/.test(request.path)));
            } else if (name === 'backup' || name === 'restore') {
                await page.evaluate(() => showVaultTransferDialog());
                assert.equal(await page.getByRole('button',{name:'Create, verify and download backup',exact:true}).isVisible(), name === 'backup');
                assert.equal(await page.getByRole('button',{name:'Validate backup',exact:true}).isVisible(), name === 'restore');
                assert.equal(await page.getByRole('button',{name:'Restore as new vault',exact:true}).isVisible(), false);
            }
        }
        await signIn('whole_all');
        // First paint starts scoped secondary reads; snapshot requires them to
        // finish, just as the server's maintenance guard tells a real client.
        await waitFixtureIdle();
        await page.evaluate(() => showVaultTransferDialog());
        await waitFixtureIdle();
        await page.getByLabel('Backup password (at least 12 characters; separate from the live vault)').fill('fixture-backup-password');
        const backupWait = page.waitForEvent('download', {timeout:120000});
        for(let attempt=0;attempt<5;attempt++) {
            const responseWait=page.waitForResponse(response=>response.request().method()==='POST' && response.url().endsWith('/agent/backups'),{timeout:120000});
            await page.getByRole('button',{name:'Create, verify and download backup',exact:true}).click();
            const response=await responseWait;
            if(response.status()===409 && (await response.json()).detail?.code==='vault_busy' && attempt<4) {
                // Only an explicit pre-operation maintenance rejection is retried.
                await waitFixtureIdle();continue;
            }
            assert.equal(response.status(),201,await response.text());break;
        }
        const backupDownload = await backupWait;
        await backupDownload.saveAs(path.join(directory,'encrypted-backup.zip'));
        await page.locator('#archiveRestoreFile').setInputFiles(path.join(directory,'encrypted-backup.zip'));
        await page.getByLabel('Backup password (at least 12 characters; separate from the live vault)').fill('fixture-backup-password');
        await page.locator('#archiveRestoreName').fill('restored-client.cbox');
        await page.locator('#archiveRestorePassword').fill('fixture-restored-password');
        await page.getByRole('button',{name:'Validate backup',exact:true}).click();
        await page.getByRole('button',{name:'Restore as new vault',exact:true}).waitFor();
        assert.equal(fs.existsSync(path.join(directory,'restored-client.cbox')),false,'Validation must not commit');
        await page.getByRole('button',{name:'Restore as new vault',exact:true}).click();
        await page.getByRole('status').filter({hasText:'Restored restored-client.cbox.'}).waitFor();

        // Warm narrowing and revocation are orchestrated through owner fixture auth.
        const ownerResponse = await context.request.post(server+'/api/client/unlock',{data:{password:fixture.password,vault_path:fixture.vault}});
        assert.equal(ownerResponse.status(),200);
        const ownerToken = (await ownerResponse.json()).access_token;
        const ownerHeaders = {Authorization:'Bearer '+ownerToken};
        await signIn('scoped_all');
        const narrow = await context.request.put(server+'/api/keys/'+fixture.keys.scoped_all.id,{headers:ownerHeaders,data:{permissions:['read'],account_ids:[fixture.accounts[0]],name:'narrowed'}});
        assert.equal(narrow.status(),200);
        await page.evaluate(() => refreshClientCapabilities().catch(() => {}));
        assert.deepEqual(await page.evaluate(() => clientCapabilities.permissions),['read']);
        assert.equal(await page.locator('#syncBtn').isVisible(),false);
        const revoke = await context.request.post(server+'/api/keys/'+fixture.keys.scoped_all.id+'/revoke',{headers:ownerHeaders});
        assert.equal(revoke.status(),200);
        await page.evaluate(() => refreshClientCapabilities().catch(() => {}));
        assert.equal(await page.locator('#lockScreen').isVisible(),true);
        assert.equal(await page.evaluate(() => automaticLoginSuppressed),true);

        await signIn('narrow_read');
        assert.equal(await page.evaluate(() => emails.length),12);
        assert.deepEqual(await page.evaluate(() => accounts.map(account => account.id)),fixture.accounts);
        await page.evaluate(id => openEmail(id),foreign.id);
        await page.waitForFunction(id => currentEmail?.account_id === id,fixture.accounts[1]);
        const accountNarrow = await context.request.put(server+'/api/keys/'+fixture.keys.narrow_read.id,
            {headers:ownerHeaders,data:{permissions:['read'],account_ids:[fixture.accounts[0]],name:'account narrowed'}});
        assert.equal(accountNarrow.status(),200);
        await page.evaluate(() => refreshClientCapabilities().catch(() => {}));
        await page.waitForFunction(id => !document.getElementById('mainApp').classList.contains('hidden')
            && emails.length === 6 && accounts.length === 1 && accounts[0].id === id,fixture.accounts[0]);
        assert.equal(await page.evaluate(() => currentEmail),null);
        assert(await page.evaluate(id => emails.every(email => email.account_id === id),fixture.accounts[0]));
        assert(!await page.locator('#emailList').innerText().then(text => text.includes('Foreign')));
        const narrowedForeign = await context.request.get(server+'/agent/messages/'+foreign.id,
            {headers:{Authorization:'Bearer '+fixture.keys.narrow_read.secret}});
        assert.equal(narrowedForeign.status(),403);

        await signIn('rotate_read');
        const oldSecret = fixture.keys.rotate_read.secret;
        const rotation = await context.request.post(server+'/api/keys/'+fixture.keys.rotate_read.id+'/rotate',{headers:ownerHeaders});
        assert.equal(rotation.status(),200);
        const rotated = await rotation.json();
        fixture.keys.rotate_read.secret = rotated.key;
        fixtureSecrets.push(rotated.key);
        assert.equal((await context.request.get(server+'/agent/capabilities',{headers:{Authorization:'Bearer '+oldSecret}})).status(),401);
        const beforeRotatedRefresh = requests.length;
        await page.evaluate(() => refreshClientCapabilities().catch(() => {}));
        assert.equal(await page.locator('#lockScreen').isVisible(),true);
        assert.equal(await page.evaluate(() => emails.length),0);
        assert.equal(await page.evaluate(() => accounts.length),0);
        assert.equal(await page.evaluate(() => automaticLoginSuppressed),true);
        assert(!requests.slice(beforeRotatedRefresh).some(request => request.path.startsWith('/api/')));
        await signIn('rotate_read');
        assert.equal(await page.evaluate(() => emails.length),6);

        // Save through the real UI and bridge, then reload the whole document.
        for (const kind of ['owner','agent']) {
            await signIn('read',kind === 'owner',true);
            const profileStore = await loadProfile();
            assert.equal(profileStore.trusted,true);
            assert.equal(profileStore.credential_kind,kind);
            const savedProfile = JSON.stringify(profileStore);
            const persistedText = fs.readFileSync(path.join(directory,'native-profile.json'),'utf8');
            assert(JSON.parse(persistedText).remote_profile.protected_credential);
            assert(!persistedText.includes(fixture.password) && !fixtureSecrets.some(secret => persistedText.includes(secret)));
            const oldDocument = await page.evaluate(() => window.__fixtureDocumentId);
            const beforeReload = requests.length;
            const beforeProfileLoads = profileCalls.filter(call => call.operation === 'load').length;
            const reloadStarted = performance.now();
            await page.reload({waitUntil:'domcontentloaded'});
            await page.waitForFunction(() => !document.getElementById('mainApp').classList.contains('hidden'));
            timings.push({name:kind+'_remembered_cold_reload_ms',ms:performance.now()-reloadStarted});
            assert.notEqual(await page.evaluate(() => window.__fixtureDocumentId),oldDocument);
            assert(profileCalls.filter(call => call.operation === 'load').length > beforeProfileLoads);
            assert.equal(await page.evaluate(() => clientMode),kind === 'owner' ? 'remote' : 'agent');
            assert(JSON.stringify(await loadProfile()) === savedProfile,'Remembered profile changed unexpectedly.');
            assert.equal(await page.locator('#unlockPassword').inputValue(),'');
            assert(!await page.evaluate(() => JSON.stringify(localStorage)).then(value => value.includes(fixture.password)
                || fixtureSecrets.some(secret => value.includes(secret))));
            if (kind === 'agent') assert(!requests.slice(beforeReload).some(request => request.path.startsWith('/api/')));

            const backgroundLock = kind === 'owner' ? page.waitForResponse(response => response.url() === server+'/api/lock') : null;
            await page.evaluate(() => handleNativeBackground());
            assert.equal(await page.locator('#lockScreen').isVisible(),true);
            if (backgroundLock) assert.equal((await backgroundLock).status(),200);
            await context.setOffline(true);
            await page.evaluate(() => handleNativeForeground());
            await page.waitForFunction(() => automaticLoginOffline && !automaticLoginPending && !loginInProgress);
            assert.equal(await page.evaluate(() => automaticLoginSuppressed),false);
            assert.equal(await page.locator('#lockScreen').isVisible(),true);
            assert(JSON.stringify(await loadProfile()) === savedProfile,'Offline attempt changed the remembered profile.');
            await context.setOffline(false);
            await page.evaluate(() => window.dispatchEvent(new Event('online')));
            await page.waitForFunction(() => !document.getElementById('mainApp').classList.contains('hidden'));
            assert.equal(await page.evaluate(() => automaticLoginOffline),false);
            assert(JSON.stringify(await loadProfile()) === savedProfile,'Reconnect changed the remembered profile.');

            await page.evaluate(() => lockVault());
            const afterLogout = requests.length;
            await page.evaluate(() => handleNativeForeground());
            await page.evaluate(() => window.dispatchEvent(new Event('online')));
            await page.waitForTimeout(150);
            assert.equal(await page.locator('#lockScreen').isVisible(),true);
            assert.equal(await page.evaluate(() => automaticLoginSuppressed),true);
            assert(!requests.slice(afterLogout).some(request => /\/(?:client\/unlock|capabilities|client\/bootstrap)$/.test(request.path)));
            assert(JSON.stringify(await loadProfile()) === savedProfile,'Logout changed the remembered profile.');
            await page.evaluate(async () => { automaticLoginSuppressed=false; await attemptAutomaticLogin(); });
            await page.waitForFunction(() => !document.getElementById('mainApp').classList.contains('hidden'));
            await page.evaluate(() => forgetRemoteProfile());
            assert((await loadProfile()) === null,'Forgotten profile was still present.');
            assert.equal(fs.existsSync(path.join(directory,'native-profile.json')),false);
            assert.equal(await page.evaluate(() => automaticLoginSuppressed),true);
            const afterForget = requests.length;
            await page.evaluate(() => { handleNativeForeground(); window.dispatchEvent(new Event('online')); });
            await page.reload({waitUntil:'domcontentloaded'});
            await page.waitForFunction(() => desktopClientApi && !automaticLoginPending && !loginInProgress);
            assert.equal(await page.locator('#lockScreen').isVisible(),true);
            assert.equal(await page.evaluate(() => savedRemoteProfile),null);
            assert(!requests.slice(afterForget).some(request => /\/(?:client\/unlock|capabilities|client\/bootstrap)$/.test(request.path)));
        }

        // Permanent deletion is confined to an explicitly selected fixture row.
        await signIn('purge');
        const beforePurgePanel = requests.length;
        await page.getByRole('button',{name:'Settings',exact:true}).click();
        await page.getByRole('tab',{name:'Mail operations',exact:true}).click();
        await page.locator('#wsPurgeSubmit').waitFor();
        assert(!requests.slice(beforePurgePanel).some(request => /\/agent\/(?:query|messages|accounts|folders|labels|views|filters|events)/.test(request.path)));
        const purgeMessage = fixture.messages.filter(message => message.account_id === fixture.accounts[0]).at(-1);
        const foreignPurge = await context.request.post(server+'/agent/purge/preview',
            {headers:{Authorization:'Bearer '+fixture.keys.purge.secret},data:{mode:'selected',message_ids:[foreign.id],max_items:1000}});
        assert.equal(foreignPurge.status(),403);
        await page.locator('#wsPurgeMode').selectOption('selected');
        await page.locator('#wsPurgeIds').fill(String(purgeMessage.id));
        dismissNextDialog = true;
        const beforeCancel = requests.length;
        await page.locator('#wsPurgeSubmit').click();
        await page.locator('#workspacePanelBody [role=status]').filter({hasText:'No deletion applied.'}).waitFor();
        assert(requests.slice(beforeCancel).some(request => request.path === '/agent/purge/preview'));
        assert(!requests.slice(beforeCancel).some(request => request.path === '/agent/purge/apply'));
        const readHeaders = {Authorization:'Bearer '+fixture.keys.read.secret};
        assert.equal((await context.request.get(server+'/agent/messages/'+purgeMessage.id,{headers:readHeaders})).status(),200);
        await page.locator('#wsPurgeSubmit').click();
        await page.locator('#workspacePanelBody [role=status]').filter({hasText:'Purge completed.'}).waitFor();
        assert(requests.slice(beforeCancel).some(request => request.path === '/agent/purge/apply'));
        assert.equal((await context.request.get(server+'/agent/messages/'+purgeMessage.id,{headers:readHeaders})).status(),404);
        assert.equal((await context.request.get(server+'/agent/messages/'+foreign.id,{headers:ownerHeaders})).status(),401);
        assert.equal((await context.request.get(server+'/agent/messages/'+foreign.id,
            {headers:{Authorization:'Bearer '+fixture.keys.whole_all.secret}})).status(),200);
        assert.deepEqual(failures,[]);
        fs.writeFileSync(path.join(directory,'browser-evidence.json'),JSON.stringify({passed:true,timings,
            profile_proof:'Actual Windows CurrentUser DPAPI ClientProfileStore in disposable fixture; pywebview bridge represented by browser binding, not an interactive native runtime.',
            checks:'SQLCipher + cross-origin packaged UI; scope; read-only no mutations; handlers; content/thread/search/attachment/EML; write; independent grants; backup/restore; warm grant/account narrowing/revoke/rotation; owner/key DPAPI saved sign-in cold reload; offline profile preservation and online reconnect; logout/forget suppression including forget reload; purge-only header entry, cancel/apply and foreign preview denial'},null,2));
        console.log('PASS: delegated SQLCipher HTTP/browser smoke. Evidence saved without credentials.');
    } catch (error) {
        console.error(error.message);
        console.error('Browser state: ' + await page.locator('#lockError').textContent() + ' · ' + await page.locator('#statusText').textContent());
        console.error('Page errors: ' + JSON.stringify(failures));
        console.error('Page error stacks: ' + JSON.stringify(failureStacks));
        console.error('Recent API requests: ' + JSON.stringify(requests.slice(-12).map(request => ({path:request.path,method:request.method,hasCookie:Boolean(request.cookie)}))));
        console.error('Transfer state: ' + await page.locator('#settingsPanel-archive [role=status]').allTextContents().then(t => t.join('; ')));
        throw error;
    } finally { await Promise.race([browser.close(), new Promise(resolve => setTimeout(resolve,5000))]); }
})().then(() => process.exit(0), error => { console.error(error.message); process.exit(1); });
