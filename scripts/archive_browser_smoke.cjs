/* Disposable SQLCipher + packaged browser UI archive and Settings acceptance.
 * Run with check_outbound_browser.ps1 -Scenario archive. No personal data.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {chromium,request} = require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
const directory = path.resolve(process.argv[2]);
const fixture = JSON.parse(fs.readFileSync(path.join(directory,'fixture.json'),'utf8'));
const server = process.env.OGYGIA_SMOKE_SERVER || 'http://127.0.0.1:8782';
const ui = process.env.OGYGIA_SMOKE_UI || 'http://127.0.0.1:8783';
const digest = value => crypto.createHash('sha256').update(value).digest('hex');

(async()=>{
    let browserServer, browser, context, page;
    const checks=[], errors=[], timings=[], requests=[];
    let deferredLauncherCleanup=0;
    // This observer survives closing the entire UI browser. It must never
    // advance jobs; only the real server's background coordinator does that.
    const observer = await request.newContext();
    async function openBrowser() {
        browserServer = await chromium.launchServer({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',headless:true});
        browser = await chromium.connect(browserServer.wsEndpoint());
        await openPage();
    }
    async function openPage() {
        context = await browser.newContext({acceptDownloads:true,viewport:{width:1280,height:900}});
        context.setDefaultTimeout(30000);
        page = await context.newPage();
        page.on('pageerror',e=>errors.push(e.message));
        page.on('dialog',dialog=>dialog.accept());
        context.on('request',r=>requests.push({method:r.method(),path:new URL(r.url()).pathname}));
    }
    async function closeBrowser(observeExit) {
        // Terminate this exact owned browser process, including its UI polling.
        // This also proves abrupt client departure cannot strand accepted work.
        const browserProcess=browserServer.process();
        const exited=browserProcess.exitCode!==null || browserProcess.signalCode!==null ? Promise.resolve() : new Promise(resolve=>browserProcess.once('exit',resolve));
        const disconnected=browser.isConnected() ? new Promise(resolve=>browser.once('disconnected',resolve)) : Promise.resolve();
        const killed=browserServer.kill();
        let timer;
        try {
            await Promise.race([Promise.all([exited,disconnected]),new Promise((_,reject)=>{
                timer=setTimeout(()=>reject(new Error(`UI browser did not close (exit=${browserProcess.exitCode}, connected=${browser.isConnected()})`)),15000);
            })]);
        } finally { clearTimeout(timer); }
        assert.equal(browser.isConnected(),false);
        assert(browserProcess.exitCode!==null || browserProcess.signalCode!==null,'Owned browser process must have exited');
        if(observeExit)await observeExit();
        // The launcher may still wait on inherited pipes/temporary cleanup on
        // Windows after its browser has exited and disconnected. Record this
        // separately; the wrapper owns final process-tree cleanup.
        for(const stream of browserProcess.stdio) stream?.destroy?.();
        try {
            const cleaned=await Promise.race([killed.then(()=>true),new Promise(resolve=>{timer=setTimeout(()=>resolve(false),1000);})]);
            if(!cleaned)deferredLauncherCleanup++;
        } finally { clearTimeout(timer); }
    }
    const auth = name=>({Authorization:'Bearer '+fixture.keys[name].secret});
    async function json(route,{name='archive',method='GET',data,headers={}}={}) {
        requests.push({method,path:'/agent'+route});
        assert(!route.includes('/advance'),'The acceptance client must never drive background work');
        const response = await observer.fetch(server+'/agent'+route,{method,data,headers:{...auth(name),...headers},timeout:60000});
        assert(response.ok(),`${method} ${route}: ${response.status()} ${await response.text()}`);
        return response.json();
    }
    async function signIn(name,owner=false) {
        console.log('Sign in: '+(owner?'owner':name));
        // Each principal starts without a remembered profile from the previous
        // login racing to repopulate the sign-in controls.
        if(page.url()!=='about:blank') { await context.close(); await openPage(); }
        await page.goto(ui);
        await page.evaluate(()=>switchSource('remote'));
        await page.locator('#remoteServerUrl').fill(server);
        await page.locator('#remoteCredentialKind').selectOption(owner?'owner':'agent');
        if(owner) await page.locator('#remoteVaultName').fill(fixture.vault);
        await page.locator('#unlockPassword').fill(owner?fixture.password:fixture.keys[name].secret);
        await page.locator('#unlockBtn').click();
        await page.waitForFunction(()=>!document.getElementById('mainApp').classList.contains('hidden') && accounts.length>0);
        console.log('Connected: '+(owner?'owner':name));
        await page.getByRole('button',{name:'Settings',exact:true}).click();
        await page.locator('#settingsModal').waitFor();
        console.log('Settings opened: '+(owner?'owner':name));
    }
    async function archiveTab() { await page.getByRole('tab',{name:'Archive & Recovery',exact:true}).click(); }
    async function uiImport(raw,filename,format,account,folder) {
        await page.locator('#archiveImportFile').setInputFiles({name:filename,mimeType:'application/octet-stream',buffer:raw});
        await page.locator('#archiveImportFormat').selectOption(format);
        await page.locator('#archiveImportAccount').selectOption(String(account));
        await page.locator('#archiveImportFolder').fill(folder);
        const response = page.waitForResponse(r=>r.url().endsWith('/archive/imports') && r.request().method()==='POST');
        await page.getByRole('button',{name:'Upload and preview',exact:true}).click();
        const job = await (await response).json();
        await page.locator(`[data-job-id="${job.id}"]`).getByRole('button',{name:'Import previewed messages',exact:true}).waitFor();
        return job.id;
    }
    async function commit(id) {
        await page.locator(`[data-job-id="${id}"]`).getByRole('button',{name:'Import previewed messages',exact:true}).click();
        await page.waitForFunction(id=>archiveView?.jobs.get(id)?.status==='completed',id,{timeout:60000});
        return json('/archive/imports/'+id);
    }
    async function upload(raw,format,account,folder='Imported acceptance') {
        const job=await json('/archive/imports',{method:'POST',data:{format,filename:'synthetic.'+format,bytes:raw.length,sha256:digest(raw),account_id:account,folder}});
        for(let offset=0;offset<raw.length;offset+=1024*1024) await json(`/archive/imports/${job.id}/chunks?offset=${offset}`,{method:'PUT',data:raw.subarray(offset,offset+1024*1024),headers:{'Content-Type':'application/octet-stream'}});
        return json(`/archive/imports/${job.id}/preview`,{method:'POST'});
    }
    async function waitForJob(route,status) {
        const deadline=Date.now()+60000;
        for(;;) {
            const job=await json(route);
            if(job.status===status)return job;
            assert(!['failed','cancelled'].includes(job.status),JSON.stringify(job));
            assert(Date.now()<deadline,`Background job timed out: ${JSON.stringify(job)}`);
            await new Promise(resolve=>setTimeout(resolve,200));
        }
    }
    async function pauseArchiveDispatch() {
        const response=await observer.post(server+'/fixture/archive-barrier');
        assert(response.ok());
        assert.equal((await response.json()).resume_after_seconds,10);
    }
    try {
        await openBrowser();
        // The fixture was created offline. Enroll through real owner HTTP
        // access once, then revoke that interactive session before agent work.
        await signIn(null,true);
        const ownerToken=await page.evaluate(()=>remoteAccessToken);
        const service=await context.request.get(server+'/api/services',{headers:{Authorization:'Bearer '+ownerToken}});
        assert.equal((await service.json()).running,true);
        await page.evaluate(()=>lockVault());
        const locked=await observer.get(server+'/api/status?include_sync=false');
        assert.equal((await locked.json()).locked,true);
        await signIn('read'); await archiveTab();
        console.log('Read Settings permissions');
        assert.equal(await page.getByRole('tab',{name:'API keys',exact:true}).count(),0);
        assert.equal(await page.getByRole('button',{name:'Upload and preview',exact:true}).count(),0);
        assert.equal(await page.evaluate(async()=>{try{await showSettings('keys');return false;}catch(e){return e.status===403;}}),true);
        const denied=await context.request.post(server+'/agent/archive/imports',{headers:auth('read'),data:{format:'eml',filename:'x.eml',bytes:1,account_id:fixture.accounts[0]}});
        assert.equal(denied.status(),403); checks.push('read-only Settings tab/handler/server import deny');
        await signIn('import');
        await page.locator('#archiveImportAccount option').first().waitFor({state:'attached'});
        assert.equal(await page.getByRole('tab',{name:'Accounts',exact:true}).count(),0);
        assert.equal(await page.locator('#archiveImportAccount option').count(),1);
        assert.equal((await context.request.post(server+'/agent/archive/imports',{headers:auth('import'),data:{format:'eml',filename:'x.eml',bytes:1,account_id:fixture.accounts[1]}})).status(),403);
        checks.push('import-only metadata bootstrap and foreign-account deny');
        console.log('Import-only Settings permissions');
        await signIn('backup'); await archiveTab();
        assert.equal(await page.getByRole('button',{name:'Create, verify and download backup',exact:true}).count(),1);
        assert.equal(await page.getByRole('button',{name:'Validate backup',exact:true}).count(),0);
        assert.equal(await page.locator('#archiveImportFile').count(),0);
        assert.equal((await context.request.get(server+'/agent/restores/'+'0'.repeat(32),{headers:auth('backup')})).status(),403);
        await signIn('restore'); await archiveTab();
        assert.equal(await page.getByRole('button',{name:'Validate backup',exact:true}).count(),1);
        assert.equal(await page.getByRole('button',{name:'Create, verify and download backup',exact:true}).count(),0);
        assert.equal((await context.request.get(server+'/agent/backups/'+'0'.repeat(32),{headers:auth('restore')})).status(),403);
        checks.push('backup-only and restore-only Settings and direct-route isolation');

        await signIn('archive'); await archiveTab();
        const raw=Buffer.from('From: Sender <sender@example.test>\r\nTo: peer@example.test\r\nBcc: blind@example.test\r\nSubject: Árvíztűrő archive fixture\r\nMessage-ID: <archive-e2e@example.test>\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="fixture"\r\n\r\n--fixture\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nUnicode Őű\r\nFrom body line\r\n--fixture\r\nContent-Type: application/octet-stream\r\nContent-Disposition: attachment; filename="binary.bin"\r\nContent-Transfer-Encoding: base64\r\n\r\nAP9maXh0dXJl\r\n--fixture--\r\n');
        const first=await uiImport(raw,'fixture.eml','eml',fixture.accounts[0],'Archive E2E');
        assert.equal((await json('/query',{method:'POST',data:{filters:{account_ids:[fixture.accounts[0]],folder:'Archive E2E'}}})).count,0);
        assert.equal((await commit(first)).imported,1);
        await page.locator('#folderList').getByText('Archive E2E',{exact:true}).waitFor({state:'attached'});
        let messages=await json('/query',{method:'POST',data:{filters:{account_ids:[fixture.accounts[0]],folder:'Archive E2E'}}});
        assert.equal(messages.count,1);
        const mid=messages.items[0].id;
        const original=await context.request.get(server+`/agent/messages/${mid}/raw/download`,{headers:auth('archive')});
        assert.equal(digest(await original.body()),digest(raw));
        const duplicate=await uiImport(raw,'fixture-again.eml','eml',fixture.accounts[0],'Archive E2E');
        assert.equal((await json('/archive/imports/'+duplicate)).duplicates,1); assert.equal((await commit(duplicate)).imported,0);
        const second=await uiImport(raw,'fixture-other.eml','eml',fixture.accounts[1],'Archive E2E');
        assert.equal((await commit(second)).imported,1);
        checks.push('UI preview has no mail effect; explicit commit; raw MIME SHA256; duplicate; separate accounts');

        const exportJob=await json('/archive/exports',{method:'POST',data:{filters:{account_ids:[fixture.accounts[0]],folder:'Archive E2E'}}});
        const exported=await waitForJob('/archive/exports/'+exportJob.id,'completed');
        assert.equal(exported.status,'completed');
        const part=exported.parts[0];
        const zipped=await context.request.get(server+'/agent'+part.download_url,{headers:auth('archive')});
        const zip=await zipped.body(); assert.equal(digest(zip),part.sha256);
        const roundtrip=await uiImport(zip,'ogygia-roundtrip.zip','eml-zip',fixture.accounts[0],'Archive E2E');
        assert.equal((await json('/archive/imports/'+roundtrip)).duplicates,1); await commit(roundtrip);
        checks.push('segmented EML-ZIP export hash and import roundtrip');

        const many=Buffer.concat(Array.from({length:1005},(_,i)=>Buffer.from(`From synthetic@example.test Sat Jan 01 00:00:00 2022\nFrom: synthetic@example.test\nTo: recipient@example.test\nSubject: Large archive ${i}\nMessage-ID: <large-${i}@example.test>\nContent-Type: text/plain; charset=utf-8\n\nBody ${i} Őű\n>From escaped body\n\n`)));
        let large=await upload(many,'mbox',fixture.accounts[0],'Large archive');
        await json('/archive/imports/'+large.id+'/cancel',{method:'POST'});
        assert.equal((await json('/archive/imports/'+large.id)).status,'cancelled');
        await json('/archive/imports/'+large.id+'/retry',{method:'POST'});
        for(let i=0;i<30;i++) {
            const status = json('/archive/imports/'+large.id);
            const health = (async()=>{const start=Date.now(); assert((await context.request.get(server+'/health')).ok()); timings.push(Date.now()-start);})();
            const navigation = json('/query',{method:'POST',data:{filters:{account_ids:[fixture.accounts[0]],folder:'Archive E2E'},limit:1}});
            [large] = await Promise.all([status,health,navigation]);
            if(large.status==='ready')break;
            await new Promise(resolve=>setTimeout(resolve,300));
        }
        assert.equal(large.total,1005); assert.equal(large.status,'ready');
        assert.equal((await json('/query/count',{method:'POST',data:{filters:{account_ids:[fixture.accounts[0]],folder:'Large archive'}}})).count,0);
        await page.getByRole('button',{name:'Refresh server jobs',exact:true}).click();
        await pauseArchiveDispatch();
        const acceptedResponse=page.waitForResponse(r=>r.url().endsWith(`/archive/imports/${large.id}/commit`) && r.request().method()==='POST');
        await page.locator(`[data-job-id="${large.id}"]`).getByRole('button',{name:'Import previewed messages',exact:true}).click();
        assert.equal((await (await acceptedResponse).json()).status,'importing');
        await page.getByRole('tab',{name:'Security',exact:true}).click();
        await page.locator('#settingsPanel-security').waitFor({state:'visible'});
        await page.locator('#settingsPanel-archive').waitFor({state:'hidden'});
        console.log('Closing browser after accepted import');
        let closedImport;
        await closeBrowser(async()=>{
            closedImport=await json('/archive/imports/'+large.id);
            assert.equal(closedImport.status,'importing','Work must remain after the browser has exited');
            assert(closedImport.imported<1005);
        });
        large=await waitForJob('/archive/imports/'+large.id,'completed');
        assert.equal(large.imported,1005);
        assert.equal((await json('/query/count',{method:'POST',data:{filters:{account_ids:[fixture.accounts[0]],folder:'Large archive'}}})).count,1005);
        checks.push('1005-message MBOX preview is inert; cancel/retry; UI commit, tab switch and full browser close; server completes import');

        await openBrowser(); await signIn('archive'); await archiveTab();
        await page.locator('#archiveExportAccount').selectOption(String(fixture.accounts[0]));
        await pauseArchiveDispatch();
        const exportResponse=page.waitForResponse(r=>r.url().endsWith('/archive/exports') && r.request().method()==='POST');
        await page.getByRole('button',{name:'Create segmented EML-ZIP archive',exact:true}).click();
        const detachedExport=await (await exportResponse).json();
        assert.equal(detachedExport.status,'exporting');
        console.log('Closing browser after accepted export');
        let closedExport;
        await closeBrowser(async()=>{
            closedExport=await json('/archive/exports/'+detachedExport.id);
            assert.equal(closedExport.status,'exporting','Work must remain after the browser has exited');
            assert(closedExport.processed<closedExport.total);
        });
        const finishedExport=await waitForJob('/archive/exports/'+detachedExport.id,'completed');
        assert(finishedExport.total>=1005);
        assert(finishedExport.parts.length>1);
        for(const part of finishedExport.parts) {
            const download=await observer.get(server+'/agent'+part.download_url,{headers:auth('archive')});
            assert(download.ok()); assert.equal(digest(await download.body()),part.sha256);
        }
        assert.equal((await (await observer.get(server+'/api/status?include_sync=false')).json()).locked,true);
        checks.push('UI export completes with entire browser closed; every segmented download SHA256 verified; owner remains logged out');
        await openBrowser();

        await signIn(null,true); await archiveTab();
        await page.waitForLoadState('networkidle');
        console.log('Owner archive tab selected');
        assert.equal(await page.getByRole('tab').count(),7);
        const token=await page.evaluate(()=>remoteAccessToken);
        console.log('Creating owner backup');
        let backupResponse, backupAttempts=0;
        for(;backupAttempts<5;backupAttempts++) {
            backupResponse=await context.request.post(server+'/api/backups',{headers:{Authorization:'Bearer '+token},data:{backup_password:'fixture-backup-password'},timeout:120000});
            if(backupResponse.status()!==409 || (await backupResponse.json()).detail?.code!=='vault_busy')break;
            // This explicit maintenance rejection occurs before snapshot work.
            // A lost/uncertain response is never retried here.
            await page.waitForTimeout(300);
        }
        assert.equal(backupResponse.status(),201,await backupResponse.text()); const backup=await backupResponse.json();
        console.log('Owner backup verified');
        const downloaded=await context.request.get(server+`/api/backups/${backup.id}/download`,{headers:{Authorization:'Bearer '+token}});
        const packageBytes=await downloaded.body(); assert.equal(digest(packageBytes),backup.sha256);
        console.log('Owner backup downloaded');
        await page.locator('#archiveRestoreFile').setInputFiles({name:'fixture-backup.zip',mimeType:'application/zip',buffer:packageBytes});
        await page.getByLabel('Backup password (at least 12 characters; separate from the live vault)').fill('fixture-backup-password');
        await page.locator('#archiveRestoreName').fill('archive-restored.cbox');
        await page.locator('#archiveRestorePassword').fill('fixture-new-master-password');
        await page.getByRole('button',{name:'Validate backup',exact:true}).click();
        console.log('Owner validation requested');
        await page.getByRole('button',{name:'Restore as new vault',exact:true}).waitFor();
        assert.equal(fs.existsSync(path.join(directory,'archive-restored.cbox')),false);
        await page.getByRole('button',{name:'Restore as new vault',exact:true}).click();
        await page.getByText('Restored archive-restored.cbox.',{exact:false}).waitFor({timeout:120000});
        assert(fs.existsSync(path.join(directory,'archive-restored.cbox')));
        checks.push('owner Settings and backup validate then separate explicit new-vault restore');
        await page.screenshot({path:path.join(directory,'settings-desktop.png')});
        await page.evaluate(async()=>{closeSettings(); await showWorkspacePanel('search'); closeWorkspacePanel(); await showSettings('rules');});
        await page.getByRole('button',{name:'Preview rules on current search',exact:true}).click();
        await page.locator('#workspaceModal').waitFor({state:'visible'});
        assert.equal(await page.locator('#settingsModal').isVisible(),true);
        assert.equal(await page.locator('#settingsPanel-workspace #workspaceModal').count(),1);
        assert.equal(await page.getByRole('dialog',{name:'Settings',exact:true}).count(),1);
        await page.keyboard.press('Escape');
        await page.locator('#settingsModal').waitFor({state:'visible'});
        await page.locator('#workspaceModal').waitFor({state:'hidden'});
        checks.push('Rules preview inside Settings Mail operations and nested Escape returns to Rules');
        await page.keyboard.press('Escape');await page.locator('#settingsModal').waitFor({state:'detached'});
        assert.equal(await page.getByRole('button',{name:'Mail workspace',exact:true}).count(),0);
        await page.getByRole('button',{name:'Settings',exact:true}).click();
        await page.getByRole('tab',{name:'Mail operations',exact:true}).click();
        await page.locator('#ws_subject').fill('retained search input');
        await page.getByRole('tab',{name:'Security',exact:true}).click();
        await page.locator('#currentMasterPassword').fill('fixture-unsaved-edit');
        await page.getByRole('tab',{name:'Mail operations',exact:true}).click();
        assert.equal(await page.locator('#ws_subject').inputValue(),'retained search input');
        await page.getByRole('tab',{name:'Security',exact:true}).click();
        assert.equal(await page.locator('#currentMasterPassword').inputValue(),'fixture-unsaved-edit');
        await page.getByRole('tab',{name:'Mail operations',exact:true}).click();
        for (const label of ['Search','Sync jobs','Provider actions','Purge','Batch results']) {
            await page.locator('#workspaceTabs').getByRole('button',{name:label,exact:true}).click();
            assert.equal(await page.getByRole('dialog',{name:'Settings',exact:true}).count(),1);
        }
        checks.push('single gear entry opens embedded Mail operations with all five scoped sections');
        await page.screenshot({path:path.join(directory,'settings-mail-operations-desktop.png')});
        await page.setViewportSize({width:390,height:844});
        await page.getByRole('tab',{name:'Mail operations',exact:true}).click();
        const operationsBounds=await page.locator('#workspaceModal').boundingBox();
        assert(operationsBounds.width<=390);
        await page.screenshot({path:path.join(directory,'settings-mail-operations-mobile.png')});
        await page.getByRole('tab',{name:'Accounts',exact:true}).click();
        const bounds=await page.locator('#settingsModal .settings-dialog').boundingBox();
        assert(bounds.width<=390 && bounds.height<=844);
        const targets=await page.getByRole('tab').evaluateAll(nodes=>nodes.map(n=>n.getBoundingClientRect().height));
        assert(targets.every(n=>n>=48));
        await page.screenshot({path:path.join(directory,'settings-mobile.png')});
        await page.keyboard.press('Escape'); await page.locator('#settingsModal').waitFor({state:'detached'});
        checks.push('390px Settings viewport, 48px tabs, Escape close');
        const receipt=await (await context.request.get(server+'/fixture/receipt')).json();
        assert.equal(receipt.smtp_transactions,0); assert.equal(receipt.sent_copies,0);
        assert.deepEqual(errors,[]);
        assert.equal(requests.filter(r=>r.path.includes('/advance')).length,0,'No UI or observer request may advance a job');
        const evidence={status:'passed',checks,large_fixture:{messages:1005,bytes:many.length,health_max_ms:Math.max(...timings)},background:{browser_terminations:2,unfinished_after_exit:{import:{status:closedImport.status,imported:closedImport.imported,total:closedImport.total},export:{status:closedExport.status,processed:closedExport.processed,total:closedExport.total}},advance_requests:0,export_parts:finishedExport.parts.length,deferred_launcher_cleanup:deferredLauncherCleanup},smtp_transactions:0,sent_copies:0,errors};
        fs.writeFileSync(path.join(directory,'archive-browser-evidence.json'),JSON.stringify(evidence,null,2));
        console.log(JSON.stringify(evidence,null,2));
    } catch(error) {
        console.error('Archive check failed: '+error.stack);
        await page.screenshot({path:path.join(directory,'failure.png'),timeout:5000}).catch(()=>{});
        throw error;
    } finally {
        if(browserServer) await Promise.race([browserServer.kill(),new Promise(resolve=>setTimeout(resolve,5000))]);
        await observer.dispose();
    }
})().then(()=>process.exit(0),error=>{console.error(error.stack);process.exit(1);});
