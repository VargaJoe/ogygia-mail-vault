/* Optional served-owner UI acceptance. All data and credentials are disposable.
 * scripts/check_capture_browser.py owns the real SQLCipher server and submits
 * SMTP only between two entirely separate owned browser processes.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
const directory = path.resolve(process.argv[2]);
const phase = process.argv[3];
assert(['phase1','phase2'].includes(phase),'Choose phase1 or phase2');
const fixture = JSON.parse(fs.readFileSync(path.join(directory,'fixture.json'),'utf8'));
const save = (name,value) => fs.writeFileSync(path.join(directory,name),JSON.stringify(value,null,2)+'\n');
const digest = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
const secrets=[fixture.password];
const redact = text => secrets.reduce((value,secret)=>secret ? value.split(secret).join('[private fixture credential]') : value,String(text));

(async()=>{
    const receipt={phase,checks:[],page_errors:[],screenshots:[],requests:[]};
    let launcher,browser,context,page,closed=false;
    const externalRequests=[];
    async function closeBrowser() {
        if(closed || !launcher)return; closed=true;
        const process=launcher.process();
        const exited=process.exitCode!==null || process.signalCode!==null ? Promise.resolve() : new Promise(resolve=>process.once('exit',resolve));
        const disconnected=browser?.isConnected() ? new Promise(resolve=>browser.once('disconnected',resolve)) : Promise.resolve();
        const close=launcher.close();
        let timer;
        try {
            await Promise.race([Promise.all([exited,disconnected]),new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('Owned browser did not exit and disconnect after close')),15000);})]);
        } finally {clearTimeout(timer);}
        assert.equal(browser.isConnected(),false);
        assert(process.exitCode!==null || process.signalCode!==null,'Owned browser process must have exited');
        for(const stream of process.stdio)stream?.destroy?.();
        let closeSettled=false;
        try { closeSettled=await Promise.race([close.then(()=>true),new Promise(resolve=>{timer=setTimeout(()=>resolve(false),1500);})]); }
        finally {clearTimeout(timer);}
        receipt.browser={pid:process.pid,exit_code:process.exitCode,signal:process.signalCode,exited:true,disconnected:true,launcher_close_settled:closeSettled};
    }
    async function signIn() {
        await page.goto(fixture.server);
        await page.locator('#sourceLocal').click();
        await page.locator('#vaultSelect option').filter({hasText:path.basename(fixture.vault,'.cbox')}).waitFor({state:'attached'});
        await page.locator('#vaultSelect').selectOption(path.basename(fixture.vault,'.cbox'));
        await page.locator('#unlockPassword').fill(fixture.password);
        await page.locator('#unlockBtn').click();
        await page.locator('#mainApp').waitFor({state:'visible'});
        await page.locator(`#accountFilter option[value="${fixture.normal_account_id}"]`).waitFor({state:'attached'});
    }
    async function settings(mailboxId = null) {
        await page.getByRole('button',{name:'Settings',exact:true}).click();
        if (mailboxId === null) {
            await page.getByRole('tab',{name:'SMTP test mail',exact:true}).click();
            await page.getByRole('button',{name:'Create SMTP test account',exact:true}).click();
        } else {
            await page.getByRole('tab',{name:'Accounts',exact:true}).click();
            await page.locator(`#accountList [data-acct-id="${mailboxId}"]`).getByRole('button',{name:'Account settings',exact:true}).click();
        }
        await page.locator('#capture-name').waitFor({state:'visible'});
        await page.waitForFunction(()=>!document.getElementById('capture-name').disabled);
    }
    async function closeSettings() {
        await page.locator('#accountSettingsDialog').getByRole('button',{name:'Close',exact:true}).click();
        await page.locator('#accountSettingsDialog').waitFor({state:'detached'});
        await page.getByRole('dialog',{name:'Settings',exact:true}).getByRole('button',{name:'Close',exact:true}).click();
        await page.locator('#settingsModal').waitFor({state:'detached'});
    }
    async function noOverflow(label) {
        const widths=await page.evaluate(()=>({viewport:innerWidth,document:document.documentElement.scrollWidth,
            settings:document.querySelector('.settings-dialog') ? {width:document.querySelector('.settings-dialog').clientWidth,scroll:document.querySelector('.settings-dialog').scrollWidth}:null}));
        assert(widths.document<=widths.viewport+1,label+' document overflows: '+JSON.stringify(widths));
        if(widths.settings)assert(widths.settings.scroll<=widths.settings.width+1,label+' Settings overflows: '+JSON.stringify(widths));
        receipt.checks.push(label+' has no horizontal overflow');
    }
    async function screenshot(name) {
        await page.screenshot({path:path.join(directory,name),fullPage:true,animations:'disabled'});receipt.screenshots.push(name);
    }
    async function envelope(bcc,run) {
        const box=page.locator('#viewCaptureEnvelope');await box.waitFor({state:'visible'});
        if(await box.getAttribute('open')===null) await box.locator('summary').click();
        const text=await box.innerText();assert(text.includes(bcc));assert(text.includes(run));assert(text.includes('MIME To/Cc'));
        assert(!(await page.locator('#viewRecipients').innerText()).includes(bcc),'Bcc must be delivery metadata, absent from MIME To');
    }
    async function rawOriginal(expectedHash=null) {
        await page.locator('[title="View raw headers / metadata"]').click();
        await page.locator('#rawHeadersModal').waitFor({state:'visible'});
        assert((await page.locator('#rawHeadersContent').innerText()).includes('Original MIME retained'));
        if(expectedHash) {
            const downloaded=page.waitForEvent('download');
            await page.locator('#rawHeadersContent').getByRole('button',{name:'Download original EML',exact:true}).click();
            const file=await downloaded, target=path.join(directory,'after-close-downloaded.eml');await file.saveAs(target);
            assert.equal(digest(fs.readFileSync(target)),expectedHash);
        }
        await page.locator('#rawHeadersModal button[aria-label="Close email metadata dialog"]').click();
    }
    async function signOut() {
        await page.locator('[title="Lock / sign out"]').click();
        await page.locator('#lockScreen').waitFor({state:'visible'});
        assert.equal(await page.locator('#capturePassword').count(),0);
        receipt.checks.push('Explicit owner sign-out clears capture credential UI');
    }
    try {
        launcher=await chromium.launchServer({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',headless:true});
        save(phase+'-owned-browser.json',{pid:launcher.process().pid,started_at:new Date().toISOString()});
        browser=await chromium.connect(launcher.wsEndpoint());
        receipt.runtime={channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',version:browser.version(),headless:true};
        context=await browser.newContext({acceptDownloads:true,viewport:{width:1440,height:1000}});context.setDefaultTimeout(20000);
        page=await context.newPage();
        page.on('pageerror',error=>receipt.page_errors.push(error.message));
        page.on('dialog',dialog=>dialog.accept());
        page.on('request',request=>{const url=new URL(request.url());receipt.requests.push({method:request.method(),path:url.pathname});if(url.hostname==='example.invalid')externalRequests.push(url.pathname);});
        await signIn();
        if(phase==='phase1') {
            await settings();
            assert.equal(await page.locator('#capture-enabled').isChecked(),false);
            assert.equal(await page.locator('#capture-allow_network').isChecked(),false);
            await page.locator('#capture-name').fill(fixture.mailbox_name);await page.locator('#capture-port').fill(String(fixture.smtp_port));
            const creating=page.waitForResponse(response=>new URL(response.url()).pathname==='/api/capture/mailboxes' && response.request().method()==='POST');
            await page.locator('#captureSave').click();const response=await creating;assert.equal(response.status(),201);
            const mailbox=await response.json();assert.equal(mailbox.enabled,false);assert.equal(mailbox.host,'127.0.0.1');
            await page.locator('#captureCredential').waitFor({state:'visible'});
            secrets.push(mailbox.password);
            assert.equal(await page.locator('#capturePassword').inputValue()===mailbox.password,true,'One-time password matches the acknowledged credential');
            const runtime={mailbox_id:mailbox.id,smtp_username:mailbox.username,smtp_password:mailbox.password};
            save('runtime-private.json',runtime);
            await page.getByRole('button',{name:'Enable listener',exact:true}).click();
            await page.waitForFunction(()=>document.getElementById('captureListenerStatus').textContent.startsWith('running'));
            assert.equal(await page.locator('#capturePassword').inputValue()===mailbox.password,true,'Enabling keeps the one-time password available');
            const testing=page.waitForResponse(response=>new URL(response.url()).pathname.endsWith('/self-test') && response.request().method()==='POST');
            await page.getByRole('button',{name:'Send actual SMTP self-test',exact:true}).click();
            const tested=await testing;assert.equal(tested.status(),200);runtime.self_test=(await tested.json()).event;save('runtime-private.json',runtime);
            await page.getByRole('button',{name:'Read captured message',exact:true}).click();
            await page.locator('#viewSubject').filter({hasText:'Ogygia SMTP capture connection test'}).waitFor({state:'visible'});
            assert.equal(await page.locator('#accountFilter').inputValue(),String(mailbox.id));
            assert.equal(await page.locator('#syncBtn').isDisabled(),true);
            await envelope('bcc@ogygia.test',runtime.self_test.run_id);
            await page.frameLocator('#emailIframe').locator('body').filter({hasText:'This synthetic message travelled through the real SMTP listener'}).waitFor();
            await rawOriginal();await noOverflow('Desktop capture reader');await screenshot('capture-reader-desktop.png');
            await page.setViewportSize({width:390,height:844});
            await page.locator('#emailList').getByText('Ogygia SMTP capture connection test',{exact:true}).click();
            await page.locator('#readingPane.mobile-reader-open').waitFor({state:'visible'});
            await envelope('bcc@ogygia.test',runtime.self_test.run_id);
            const heading=await page.locator('#readerHeading').evaluate(node=>({subject:node.querySelector('#viewSubject').getBoundingClientRect().bottom,toolbar:node.querySelector('#readerActions').getBoundingClientRect().top}));
            assert(heading.subject<=heading.toolbar+1,'Mobile subject and reader actions overlap');
            await noOverflow('390px capture reader');await screenshot('capture-reader-mobile.png');
            await page.locator('#mobileReaderBack').click();await page.locator('#readingPane').waitFor({state:'hidden'});
            await settings(runtime.mailbox_id);assert.equal(await page.locator('#capturePassword').inputValue(),'');
            await noOverflow('390px capture Settings');await screenshot('capture-settings-mobile.png');await closeSettings();
            receipt.checks.push('UI create is default-off; UI enable binds real listener; UI self-test reads captured Bcc envelope and retained MIME');
            await signOut();
        } else {
            const runtime=JSON.parse(fs.readFileSync(path.join(directory,'runtime-private.json'),'utf8'));
            await page.locator('#accountFilter').selectOption(String(runtime.mailbox_id));
            await page.locator('#emailList').getByText(fixture.after_close_subject,{exact:true}).click();
            await page.locator('#viewSubject').filter({hasText:fixture.after_close_subject}).waitFor({state:'visible'});
            await envelope(fixture.bcc_recipient,fixture.run_id);
            assert((await page.locator('#viewCaptureEnvelope').innerText()).includes(fixture.envelope_sender));
            const frame=page.frameLocator('#emailIframe');await frame.locator('h2').filter({hasText:'Captured HTML acceptance'}).waitFor();
            assert((await frame.locator('body').innerText()).includes(fixture.after_close_body));
            assert.equal(await frame.locator('script,[onerror],[onclick]').count(),0);
            assert.equal(await frame.locator('body').evaluate(()=>window.__CAPTURE_UNSAFE),undefined);
            assert.equal(await page.locator('#imagesBlockedBar').isVisible(),true);assert.deepEqual(externalRequests,[]);
            assert.equal(await page.locator('#emailIframe').getAttribute('sandbox'),'allow-same-origin');
            await rawOriginal(fixture.after_close_raw_sha256);
            const attachment=page.waitForEvent('download');await page.locator('#attachmentsBar').getByRole('button',{name:/capture-fixture.txt/}).click();
            const downloaded=await attachment,target=path.join(directory,'capture-fixture-downloaded.txt');await downloaded.saveAs(target);
            assert.equal(fs.readFileSync(target,'utf8'),'Disposable SMTP attachment bytes.\n');
            await screenshot('after-close-reader-desktop.png');
            await settings(runtime.mailbox_id);assert.equal(await page.locator('#captureMailbox').inputValue(),String(runtime.mailbox_id));
            await page.locator('#captureRunId').fill(fixture.run_id);await page.getByRole('button',{name:'Find run messages',exact:true}).click();
            await page.locator('#captureEvents').getByRole('button',{name:'Read captured message',exact:true}).waitFor();
            const deleting=page.waitForResponse(response=>new URL(response.url()).pathname.endsWith('/messages') && response.request().method()==='DELETE');
            await page.getByRole('button',{name:'Delete this test run',exact:true}).click();const deleted=await deleting;assert.equal(deleted.status(),200);assert.equal((await deleted.json()).deleted,1);
            await page.locator('#captureRunId').fill(runtime.self_test.run_id);await page.getByRole('button',{name:'Find run messages',exact:true}).click();
            await page.locator('#captureEvents').getByRole('button',{name:'Read captured message',exact:true}).waitFor();
            await page.locator('#captureRunId').fill(fixture.run_id);await page.getByRole('button',{name:'Find run messages',exact:true}).click();
            await page.locator('#captureEvents').getByText('No captured messages match this run.',{exact:true}).waitFor();
            await closeSettings();await page.locator('#accountFilter').selectOption(String(fixture.normal_account_id));
            await page.locator('#emailList').getByText(fixture.normal_subject,{exact:true}).waitFor();
            receipt.checks.push('After-close SMTP mail is readable after fresh sign-in with envelope-only Bcc, safe HTML, matching original MIME and attachment');
            receipt.checks.push('Targeted run cleanup removes only the selected run; self-test and normal source remain');
            await signOut();
        }
        assert.deepEqual(receipt.page_errors,[]);assert.deepEqual(externalRequests,[]);
        await closeBrowser();receipt.completed_at=new Date().toISOString();save(phase+'-receipt.json',receipt);
        console.log(phase+' passed; owned browser exited and disconnected');
    } catch(error) {
        if(page && !page.isClosed())await page.screenshot({path:path.join(directory,phase+'-failure.png'),fullPage:true}).catch(()=>{});
        save(phase+'-failure.json',{type:error.name,message:redact(error.message),page_errors:receipt.page_errors});
        throw error;
    } finally {await closeBrowser();}
})().then(()=>process.exit(0),error=>{console.error(redact(error.stack));process.exit(1);});
