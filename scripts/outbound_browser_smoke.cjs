/* Actual SQLCipher HTTP + loopback SMTP/IMAP, disposable fixture recipients.
 * The packaged local UI is also served on a distinct origin. Browser bindings
 * represent the native profile bridge; this is not physical Android evidence.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
const directory = path.resolve(process.argv[2]);
const fixture = JSON.parse(fs.readFileSync(path.join(directory, 'fixture.json'), 'utf8'));
const server = process.env.OGYGIA_SMOKE_SERVER || 'http://127.0.0.1:8782';
const localUI = process.env.OGYGIA_SMOKE_UI || 'http://127.0.0.1:8783';

(async () => {
    const browser = await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',headless:true});
    const context = await browser.newContext({acceptDownloads:true,viewport:{width:1280,height:900}});
    context.setDefaultTimeout(20000);
    await context.exposeBinding('__fixtureLoadProfile',async () => (await context.request.get(server+'/fixture/profile')).json());
    await context.exposeBinding('__fixtureSaveProfile',async (_,profile) => (await context.request.post(server+'/fixture/profile',{data:profile})).json());
    await context.exposeBinding('__fixtureForgetProfile',async () => (await context.request.delete(server+'/fixture/profile')).json());
    await context.addInitScript(() => {
        window.pywebview={api:{load_remote_profile:()=>window.__fixtureLoadProfile(),save_remote_profile:profile=>window.__fixtureSaveProfile(profile),forget_remote_profile:()=>window.__fixtureForgetProfile()}};
    });
    let page = await context.newPage();
    const requests=[],failures=[],timings=[],checks=[];
    const attach = target => {
        target.on('pageerror',error=>failures.push(error.message));
        target.on('dialog',dialog=>dialog.accept(dialog.defaultValue()));
        target.on('request',request=>{
            const url=new URL(request.url());
            if(url.origin===server) {
                const entry={path:url.pathname,method:request.method(),cookie:false,body:url.pathname.endsWith('/submissions')?request.postDataJSON():undefined};requests.push(entry);
                request.allHeaders().then(headers=>{entry.cookie=Boolean(headers.cookie);}).catch(()=>{});
            }
            assert(!Object.values(fixture.keys).some(key=>request.url().includes(key.secret)),'Credential leaked in URL');
        });
    };
    attach(page);
    const auth = name => ({Authorization:'Bearer '+fixture.keys[name].secret});
    const receipt = async () => (await context.request.get(server+'/fixture/receipt')).json();
    const mode = async value => assert.equal((await context.request.post(server+'/fixture/mode',{data:{mode:value}})).status(),200);
    async function signIn(name,{owner=false,local=false,remember=false}={}) {
        await page.evaluate(async () => {if(!document.getElementById('mainApp').classList.contains('hidden'))await lockVault();});
        await page.evaluate(({local})=>switchSource(local?'local':'remote'),{local});
        if(local) {await page.locator('#vaultSelect').selectOption(path.basename(fixture.vault,'.cbox'));}
        else {
            await page.locator('#remoteServerUrl').fill(server);await page.locator('#remoteCredentialKind').selectOption(owner?'owner':'agent');
            if(owner)await page.locator('#remoteVaultName').fill(fixture.vault);
            await page.locator('#trustRemotePassword').setChecked(remember);
        }
        await page.locator('#unlockPassword').fill(owner||local?fixture.password:fixture.keys[name].secret);await page.locator('#unlockBtn').click();
        await page.waitForFunction(()=>!document.getElementById('mainApp').classList.contains('hidden'));
        await page.waitForFunction(()=>accounts.length>0);
        await page.waitForFunction(()=>hasPermission('read') || (!hasPermission('draft') && !hasPermission('send')) || (!document.getElementById('outboundListSummary').textContent.includes('Loading') && Boolean(document.getElementById('outboundRows'))));
        console.log('Connected fixture: '+(local?'served local owner':owner?'remote owner':name));
    }
    async function compose(subject,body='Fixture outgoing body') {
        await page.getByRole('button',{name:'New message',exact:true}).click();
        await page.locator('#composerTo').waitFor();
        assert.equal(await page.evaluate(()=>document.activeElement?.id),'composerTo','Composer focus must stay inside the new dialog after loading');
        await page.locator('#composerTo').fill('recipient@example.test');await page.locator('#composerSubject').fill(subject);await page.locator('#composerBody').fill(body);
    }
    async function saved() {await page.waitForFunction(()=>outboundComposer?.id && !outboundComposer.dirty && !outboundComposer.conflict);return page.evaluate(()=>({id:outboundComposer.id,revision:outboundComposer.revision}));}
    async function closeComposer() {
        assert.equal(await page.evaluate(async()=>{const launcher=document.getElementById('composerDialog')?._previousFocus;await closeComposer();return !launcher?.isConnected || document.activeElement===launcher;}),true,'Closing composer restores its connected launcher focus');
        await page.locator('#composerDialog').waitFor({state:'detached'});
    }
    async function awaitJob(name,subject,status='accepted',filing='filed',jobId=null) {
        let result;
        for(let attempt=0;attempt<100;attempt++){
            const response=await context.request.get(server+'/agent/outbound/outbox?account_id='+fixture.accounts[0],{headers:auth(name)});
            assert.equal(response.status(),200);const data=await response.json();result=data.outbox.find(row=>row.subject===subject && (!jobId || row.id===jobId));
            if(result?.status===status && (!filing || result.filing_status===filing))return result;
            await new Promise(resolve=>setTimeout(resolve,100));
        }
        throw Error('Fixture submission did not reach '+status+'/'+filing+': '+JSON.stringify(result));
    }
    async function denyDirect(sources) {
        const before=requests.length;
        const denied=await page.evaluate(async sources=>{
            const results=[];for(const source of sources){try{await eval(source);results.push('allowed');}catch(error){results.push(error.status || error.name);}}return results;
        },sources);
        assert(denied.every(value=>value===403),'Unexpected direct-handler authority: '+JSON.stringify(denied));
        assert.equal(requests.slice(before).filter(request=>request.path.includes('/outbound/')).length,0,'Denied handler sent an outbound request');
    }
    async function connected(kind) {
        await page.waitForFunction(kind=>!document.getElementById('mainApp').classList.contains('hidden') && clientMode===kind,kind);
        await page.waitForFunction(()=>accounts.length>0);
        if(kind==='agent')assert.deepEqual(await page.evaluate(()=>({accounts:clientCapabilities.account_ids,senders:clientCapabilities.sender_ids,permissions:[...clientCapabilities.permissions].sort()})),
            {accounts:[fixture.accounts[0]],senders:[fixture.accounts[0]+':primary'],permissions:['draft','read','send']});
    }
    async function coldReconnect(kind) {
        const oldPage=page;page=await context.newPage();attach(page);await page.goto(localUI+'?client=desktop');await connected(kind);await oldPage.close();
        assert.equal(await page.evaluate(()=>outboundComposer),null);
    }
    async function warmReconnect(kind) {
        await compose('Fixture '+kind+' volatile lifecycle','Fixture unsaved '+kind+' body');await page.evaluate(()=>handleNativeBackground());
        assert.equal(await page.evaluate(()=>outboundComposer),null);assert.equal(await page.locator('#composerDialog').count(),0);
        await page.evaluate(()=>handleNativeForeground());await connected(kind);assert.equal(await page.evaluate(()=>outboundComposer),null);
    }
    async function explicitLockStaysSignedOut() {
        await page.evaluate(()=>lockVault());const before=requests.length;await page.evaluate(async()=>{handleNativeBackground();handleNativeForeground();await attemptAutomaticLogin();});
        assert.equal(await page.locator('#mainApp').isVisible(),false);assert.equal(await page.locator('#lockScreen').isVisible(),true);
        assert.equal(requests.slice(before).filter(request=>request.path==='/auth/login' || request.path==='/agent/client/bootstrap').length,0);
    }
    try {
        // Served owner uses the actual cookie-authenticated local backend.
        await page.goto(server);await signIn(null,{local:true});
        // First-time account, with no SMTP/sender configuration: exercise the
        // visible setup path that preconfigured fixture accounts cannot cover.
        await page.evaluate(()=>showAccountsPanel());await page.locator('#addAccountBtn').click();
        await page.locator('#accountTabImap[aria-selected="true"]').waitFor();assert.equal(await page.locator('#accountTabSmtp').isDisabled(),true);
        assert.equal(await page.locator('#accountsModal #accountFormWrap').count(),0);
        await page.locator('#acctName').fill('First-time compose fixture');await page.locator('#acctHost').fill('127.0.0.1');await page.locator('#acctPort').fill('1');
        await page.locator('#acctUser').fill('new@example.test');await page.locator('#acctPass').fill('fixture-only');await page.locator('#acctSsl').uncheck();
        await page.getByRole('button',{name:'Save IMAP settings',exact:true}).click();
        await page.waitForFunction(()=>document.getElementById('accountSaveStatus').textContent.includes('IMAP settings saved.'));
        await page.waitForFunction(()=>!document.getElementById('accountTabSmtp').disabled);
        await page.locator('#accountTabImap').focus();await page.locator('#accountTabImap').press('ArrowRight');
        await page.locator('#accountTabSmtp[aria-selected="true"]').waitFor();await page.locator('#smtpHost').waitFor();
        await page.locator('#accountTabSmtp').press('ArrowLeft');await page.locator('#accountTabImap[aria-selected="true"]').waitFor();
        const freshId = await page.evaluate(()=>accountSettingsState.accountId);
        assert(Number.isInteger(freshId));
        await page.evaluate(()=>closeAccountSettings());
        let imapLoadFailures=1;
        await page.route('**/api/accounts/'+freshId+'/settings',async route=>{
            if(route.request().method()==='GET'&&imapLoadFailures-- >0)await route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'Fixture transient settings read'})});
            else await route.continue();
        });
        await page.evaluate(id=>editAccount(id),freshId);
        const oldRetry=await page.locator('#accountImapPanel').getByRole('button',{name:'Retry',exact:true}).elementHandle();
        await page.locator('#accountTabSmtp').click();await page.locator('#smtpHost').waitFor();await page.locator('#accountTabImap').click();
        await page.locator('#acctName').waitFor();assert.equal(await page.locator('#acctName').inputValue(),'First-time compose fixture');
        assert.equal(await page.locator('#accountImapPanel').getByRole('button',{name:'Retry',exact:true}).count(),0);
        await oldRetry.evaluate(node=>node.onclick());assert.equal(await page.locator('#accountImapPanel #accountFormWrap').count(),1);
        await page.unroute('**/api/accounts/'+freshId+'/settings');
        await page.evaluate(()=>closeAccountSettings());await page.evaluate(()=>closeAccountsModal());
        checks.push('IMAP transient read recovery via tab revisit removes stale Retry and preserves connected reusable form');
        await page.evaluate(async id=>{await loadAccounts();handleAccountFilter(String(id));},freshId);
        await page.getByRole('button',{name:'New message',exact:true}).click();
        await page.locator('#composerSetupSender').waitFor();
        assert.match(await page.locator('#outboundFeedbackDialog').innerText(),/Set up a sender identity/);
        await page.locator('#composerSetupSender').click();await page.locator('#accountTabSmtp[aria-selected="true"]').waitFor();await page.locator('#smtpHost').fill('127.0.0.1');
        await page.locator('#smtpPort').fill(String(fixture.smtp_port));await page.locator('#smtpTls').selectOption('loopback');await page.locator('#smtpAuth').selectOption('none');
        await page.locator('#accountTabImap').click();await page.locator('#acctName').fill('Retained IMAP edit');
        await page.locator('#accountTabSmtp').click();assert.equal(await page.locator('#smtpHost').inputValue(),'127.0.0.1');assert.equal(await page.locator('#smtpPort').inputValue(),String(fixture.smtp_port));
        await page.locator('#accountTabImap').click();assert.equal(await page.locator('#acctName').inputValue(),'Retained IMAP edit');
        await page.locator('#acctName').fill('First-time compose fixture');await page.getByRole('button',{name:'Save IMAP settings',exact:true}).click();
        await page.waitForFunction(()=>!accountSettingsState.dirty.imap && !accountSettingsState.busy);
        await page.locator('#accountTabSmtp').click();
        await page.setViewportSize({width:420,height:900});
        await page.screenshot({path:path.join(directory,'account-settings-smtp-mobile.png')});
        for (const viewport of [{width:320,height:760},{width:860,height:420},{width:1280,height:900}]) {
            await page.setViewportSize(viewport);
            const layout=await page.evaluate(()=>{const dialog=document.querySelector('#accountSettingsDialog section'),tabs=document.querySelector('#accountSettingsDialog [role="tablist"]'),box=dialog.getBoundingClientRect(),tabbox=tabs.getBoundingClientRect();return {fits:box.x>=0&&box.right<=innerWidth&&box.y>=0&&box.bottom<=innerHeight,tabHeight:tabs.querySelector('button').getBoundingClientRect().height,tabVisible:tabbox.bottom<=innerHeight};});
            assert(layout.fits&&layout.tabVisible&&layout.tabHeight>=48,'Unified settings tabs must fit and remain touchable');
        }
        checks.push('one account editor, IMAP-create-before-SMTP, keyboard tabs, retained edits, 320/420/mobile-landscape/desktop touchable layout');
        await page.locator('#accountSettingsDialog').getByRole('button',{name:'Save settings',exact:true}).click();await page.locator('#smtpCompose').waitFor();
        await page.locator('#smtpTest').click();await page.waitForFunction(()=>document.getElementById('smtpStatus').textContent.includes('verified'));
        await page.locator('#smtpCompose').click();await page.locator('#composerSubject').fill('First-time saved draft');await saved();
        await page.setViewportSize({width:420,height:900});
        assert.equal(await page.evaluate(()=>window.ogygiaHandleNativeBack()),true);
        await page.locator('#composerDialog').waitFor({state:'detached'});
        await page.evaluate(()=>showOutboundList('drafts'));await page.locator('#outboundRows article').filter({hasText:'First-time saved draft'}).getByRole('button',{name:'Open',exact:true}).click();
        assert.equal(await page.locator('#composerSubject').inputValue(),'First-time saved draft');await closeComposer();
        await page.evaluate(async id=>{showAccountsPanel();await editAccount(id);},freshId);
        await page.route('**/api/accounts/'+freshId+'/test-connection',async route=>{await new Promise(resolve=>setTimeout(resolve,250));await route.continue();});
        await page.locator('#testSavedAccountConnectionBtn').click();assert.match(await page.locator('#accountConnectionStatus').innerText(),/Testing/);
        await page.waitForFunction(()=>document.getElementById('accountConnectionStatus').textContent.includes('failed'));
        assert.match(await page.locator('#accountConnectionStatus').innerText(),/IMAP connection failed:/);
        await page.screenshot({path:path.join(directory,'account-connection-feedback-mobile.png')});
        assert.equal(await page.evaluate(()=>window.ogygiaHandleNativeBack()),true);await page.locator('#accountSettingsDialog').waitFor({state:'detached'});
        assert.equal(await page.locator('#settingsModal').isVisible(),true);
        assert.equal(await page.evaluate(()=>window.ogygiaHandleNativeBack()),true);await page.locator('#settingsModal').waitFor({state:'detached'});
        await page.unroute('**/api/accounts/'+freshId+'/test-connection');
        await page.evaluate(async id=>{await api('/accounts/'+id,{method:'DELETE'});await loadAccounts();handleAccountFilter('');selectFolder('INBOX');},freshId);
        await page.setViewportSize({width:1280,height:900});
        checks.push('first-time zero-identity click opens explicit sender setup, real saved SMTP no-send test, draft save/reopen, mobile form feedback and popup-first native Back contract');
        const beforeOwner=requests.length;await compose('Fixture served owner');await saved();await closeComposer();
        assert(requests.slice(beforeOwner).some(request=>request.path==='/api/outbound/drafts' && request.cookie));
        checks.push('served local owner cookie draft/autosave');
        await page.evaluate(async account_id=>api('/outbound/drafts',{method:'POST',body:JSON.stringify({account_id,sender_id:'primary',to:['recipient@example.test'],cc:[],bcc:[],subject:'Fixture second account navigation',body:'Fixture account two draft',html_body:'',mode:'new'})}),fixture.accounts[1]);
        await page.getByRole('button',{name:'Drafts',exact:true}).click();
        await page.waitForFunction(ids=>ids.every(id=>[...document.querySelectorAll('#outboundRows article')].some(row=>Number(row.dataset.accountId)===id)),fixture.accounts);
        assert.equal(await page.locator('#outboundListDialog').count(),0);assert.equal(await page.locator('#outboundListAccount').count(),0);
        assert.equal(await page.locator('#accountFilter').inputValue(),'');assert.equal(await page.locator('#mailListControls').isVisible(),false);
        assert.equal(await page.locator('#outboundRows').evaluate(node=>node.parentElement.id),'emailList');
        await page.locator('#accountFilter').selectOption(String(fixture.accounts[1]));
        await page.waitForFunction(id=>[...document.querySelectorAll('#outboundRows article')].length>0 && [...document.querySelectorAll('#outboundRows article')].every(row=>Number(row.dataset.accountId)===id),fixture.accounts[1]);
        await page.locator('#accountFilter').selectOption('');
        await page.waitForFunction(ids=>ids.every(id=>[...document.querySelectorAll('#outboundRows article')].some(row=>Number(row.dataset.accountId)===id)),fixture.accounts);
        assert.equal(await page.locator('#accountFilter').inputValue(),'');
        await page.getByRole('button',{name:'Outbox',exact:true}).click();await page.waitForFunction(()=>currentOutboundView==='outbox');
        assert.equal(await page.locator('#paginationBar').isVisible(),false);assert.equal(await page.locator('#bulkActionBar').isVisible(),false);
        await page.getByRole('button',{name:'Sent',exact:true}).click();await page.waitForFunction(()=>currentOutboundView===null && currentFolder==='Sent');
        assert.equal(await page.locator('#mailListControls').isVisible(),true);
        await page.getByRole('button',{name:'INBOX',exact:true}).click();await page.waitForFunction(()=>currentOutboundView===null && currentFolder==='INBOX');
        checks.push('main Drafts/Outbox sidebar and shared list, All accounts shows both fixture accounts, global scoped filter/All round trip, Inbox mail controls and distinct Sent folder');
        await page.evaluate(()=>lockVault());await page.close();page=await context.newPage();attach(page);await page.goto(localUI);

        await signIn('read');await denyDirect(['openComposer()','showOutboundList("drafts")','showOutboundList("outbox")','showSmtpSettings('+fixture.accounts[0]+')']);
        assert.equal(await page.getByRole('button',{name:'New message',exact:true}).isVisible(),false);
        const backendDenied=await context.request.post(server+'/agent/outbound/drafts',{headers:auth('read'),data:{account_id:fixture.accounts[0],sender_id:'primary',to:['recipient@example.test'],subject:'Fixture denied',body:'Fixture',mode:'new'}});assert.equal(backendDenied.status(),403);
        checks.push('read-only UI/handlers zero outbound requests and backend 403');

        await signIn('draft');await compose('Fixture draft only');const draftOnly=await saved();await denyDirect(['submitComposer()','showOutboundList("outbox")']);
        assert.equal(await page.locator('#composerSend').isVisible(),false);await closeComposer();
        await page.getByRole('button',{name:'Drafts',exact:true}).click();await page.locator('#outboundRows').getByRole('button',{name:'Open',exact:true}).first().click();
        assert.equal(await page.locator('#composerSubject').inputValue(),'Fixture draft only');await closeComposer();await page.evaluate(()=>removeOutboundDialog('outboundListDialog'));
        checks.push('draft-only encrypted autosave/reopen and no send');

        await signIn('compose');
        // API-supported HTML-only drafts become visible, reviewable plain text.
        // Opening never renders source HTML or silently overwrites its revision.
        const htmlSource='<p>Fixture HTML <strong>visible &amp; safe</strong></p><p>Second line<br>Last line</p><script>window.__fixtureHtmlRan=true</script><style>body{display:none}</style><img src="'+server+'/fixture/html-remote-probe"><div hidden>Fixture hidden text</div>';
        assert.equal(await page.evaluate(html=>outboundHtmlToPlainText(html),htmlSource),'Fixture HTML visible & safe\n\nSecond line\nLast line');
        const htmlCreated=await context.request.post(server+'/agent/outbound/drafts',{headers:auth('compose'),data:{account_id:fixture.accounts[0],sender_id:'primary',to:['html@example.test'],cc:[],bcc:[],subject:'Fixture API HTML-only draft',body:'',html_body:htmlSource,origin_email_id:null,mode:'new'}});assert.equal(htmlCreated.status(),201);const htmlDraft=await htmlCreated.json();
        await page.getByRole('button',{name:'Drafts',exact:true}).click();await page.locator('#outboundRows article').filter({hasText:'Fixture API HTML-only draft'}).getByRole('button',{name:'Open',exact:true}).click();
        // The API strips unsupported div/hidden markup, so its remaining text
        // is also made visible for review rather than retained as hidden HTML.
        const visibleHtmlPlain=await page.locator('#composerBody').inputValue();assert.equal(visibleHtmlPlain,'Fixture HTML visible & safe\n\nSecond line\nLast line\nFixture hidden text');assert.equal(await page.locator('#composerHtmlNotice').isVisible(),true);assert.equal(await page.evaluate(()=>window.__fixtureHtmlRan),undefined);
        await page.screenshot({path:path.join(directory,'outbound-html-draft.png')});await page.waitForTimeout(800);assert.equal(requests.filter(request=>request.path==='/fixture/html-remote-probe').length,0);
        const beforeHtmlSave=await (await context.request.get(server+'/agent/outbound/drafts/'+htmlDraft.id,{headers:auth('compose')})).json();assert.equal(beforeHtmlSave.revision,htmlDraft.revision);assert.equal(beforeHtmlSave.body,'');assert.equal(beforeHtmlSave.html_body,htmlDraft.html_body);
        await closeComposer();
        const afterHtmlClose=await (await context.request.get(server+'/agent/outbound/drafts/'+htmlDraft.id,{headers:auth('compose')})).json();assert.equal(afterHtmlClose.revision,htmlDraft.revision);assert.equal(afterHtmlClose.html_body,htmlDraft.html_body);
        checks.push('closing an untouched HTML conversion leaves the real SQLCipher draft revision and rich content unchanged');
        await page.locator('#outboundRows article').filter({hasText:'Fixture API HTML-only draft'}).getByRole('button',{name:'Open',exact:true}).click();
        await page.locator('#composerSave').click();await saved();const convertedDraft=await (await context.request.get(server+'/agent/outbound/drafts/'+htmlDraft.id,{headers:auth('compose')})).json();assert.equal(convertedDraft.body,visibleHtmlPlain);assert.equal(convertedDraft.html_body,'');
        await page.locator('#composerBody').fill(visibleHtmlPlain+'\nFixture reviewed plain edit');const htmlSendBefore=(await receipt()).smtp_transactions;await page.locator('#composerSend').click();await awaitJob('compose','Fixture API HTML-only draft');
        const htmlSentReceipt=await receipt(),htmlSent=htmlSentReceipt.messages.find(mail=>mail.subject==='Fixture API HTML-only draft'),htmlWireBody=htmlSent.body.replace(/\r\n/g,'\n');assert.equal(htmlSentReceipt.smtp_transactions,htmlSendBefore+1);assert(htmlWireBody.includes(visibleHtmlPlain));assert(htmlWireBody.includes('Fixture reviewed plain edit'));assert(!htmlSent.mime.includes('Content-Type: text/html'));assert(!htmlSent.mime.includes('__fixtureHtmlRan'));
        checks.push('API-created HTML-only draft opens as inert visible plain text, review notice/no opening overwrite, acknowledged plain save and edited real SMTP MIME');await page.evaluate(()=>removeOutboundDialog('outboundListDialog'));
        await compose('Fixture integrated send','Fixture exact snapshot');await page.locator('#composerCc').fill('copy@example.test');await page.locator('#composerBcc').fill('blind@example.test');
        await page.locator('#composerFiles').setInputFiles({name:'fixture-upload.txt',mimeType:'text/plain',buffer:Buffer.from('fixture uploaded attachment')});
        await page.waitForFunction(()=>outboundComposer?.attachments.length===1);const target=await saved();
        const attachmentId=await page.evaluate(()=>outboundComposer.attachments[0].id);
        const downloadWait=page.waitForEvent('download');await page.evaluate(id=>downloadComposerAttachment(id),attachmentId);const download=await downloadWait;
        await download.saveAs(path.join(directory,'fixture-draft-attachment.txt'));assert.equal(fs.readFileSync(path.join(directory,'fixture-draft-attachment.txt'),'utf8'),'fixture uploaded attachment');
        await page.screenshot({path:path.join(directory,'outbound-desktop.png')});

        // Actual server CAS conflict: another same-principal request edits revision.
        const existing=await (await context.request.get(server+'/agent/outbound/drafts/'+target.id,{headers:auth('compose')})).json();
        const external={account_id:existing.account_id,sender_id:existing.sender_id,to:existing.to,cc:existing.cc,bcc:existing.bcc,subject:existing.subject,body:'Fixture external server text',html_body:'',origin_email_id:existing.origin_email_id,mode:existing.mode,revision:existing.revision};
        assert.equal((await context.request.put(server+'/agent/outbound/drafts/'+target.id,{headers:auth('compose'),data:external})).status(),200);
        await page.locator('#composerBody').fill('Fixture local conflicting text');await page.locator('#composerSave').click();await page.waitForFunction(()=>outboundComposer.conflict);
        assert.equal(await page.locator('#composerBody').inputValue(),'Fixture local conflicting text');
        let releaseReload;const reloadReached=new Promise(resolve=>releaseReload=resolve);let finishReload;
        const reloadRelease=new Promise(resolve=>finishReload=resolve);
        const reloadUrl=server+'/agent/outbound/drafts/'+target.id;
        await page.route(reloadUrl,async route=>{if(route.request().method()!=='GET')return route.continue();const response=await route.fetch();releaseReload();await reloadRelease;await route.fulfill({response});});
        await page.locator('#composerReload').click();await reloadReached;
        await page.locator('#composerBody').fill('Fixture edits typed during reload');finishReload();
        await page.waitForFunction(()=>document.getElementById('composerStatus').textContent.includes('newer local edits were kept'));
        assert.equal(await page.locator('#composerBody').inputValue(),'Fixture edits typed during reload');assert.equal(await page.evaluate(()=>outboundComposer.dirty && outboundComposer.conflict),true);
        await page.unroute(reloadUrl);
        checks.push('delayed actual HTTP reload preserves text typed after discard confirmation and keeps conflict/unsaved state');
        await page.locator('#composerReload').click();await page.waitForFunction(()=>document.getElementById('composerBody').value==='Fixture external server text');
        await page.locator('#composerBody').fill('Fixture exact snapshot');await saved();
        checks.push('actual HTTP CAS preserves local text and explicit reload/review');

        // Lose only the enqueue response after the real server has committed it.
        const countBefore=(await receipt()).smtp_transactions;let lost=false;
        await page.route(server+'/agent/outbound/submissions',async route=>{
            if(!lost){lost=true;const response=await route.fetch();assert.equal(response.status(),202);await route.abort('failed');}
            else await route.continue();
        });
        await page.locator('#composerSend').click();await page.waitForFunction(()=>Boolean(outboundComposer?.pendingSubmission) && !outboundComposer.submitting);
        const frozen=await page.evaluate(()=>JSON.stringify(outboundComposer.pendingSubmission));assert.equal(await page.locator('#composerBody').isDisabled(),true);
        await awaitJob('compose','Fixture integrated send');await page.locator('#composerSend').click();await page.locator('#composerDialog').waitFor({state:'detached'});await page.unroute(server+'/agent/outbound/submissions');
        const snapshots=requests.filter(request=>request.path==='/agent/outbound/submissions').map(request=>request.body);assert.deepEqual(snapshots.at(-2),snapshots.at(-1));assert.equal(JSON.stringify(snapshots.at(-1)),frozen);
        const integrated=(await receipt());assert.equal(integrated.smtp_transactions,countBefore+1);const sent=integrated.messages.find(mail=>mail.subject==='Fixture integrated send');
        assert.equal(sent.bcc_header,false);assert(sent.body.includes('Fixture exact snapshot'));assert.equal(sent.attachments[0].sha256,crypto.createHash('sha256').update('fixture uploaded attachment').digest('hex'));
        assert(integrated.envelope_commands.some(command=>command.command==='RCPT' && command.argument.includes('blind@example.test')));fs.writeFileSync(path.join(directory,'fixture-sent.eml'),sent.mime);
        checks.push('SMTP real To/Cc/Bcc envelope, hidden Bcc MIME, attachment bytes, Sent APPEND, exact idempotency retry one transaction');
        await page.evaluate(()=>removeOutboundDialog('outboundListDialog'));

        // Replies quote scoped plain text without loading/marking incoming mail.
        await page.evaluate(id=>{currentEmail={id,account_id:accounts[0].id};return composeFromCurrent('reply_all');},fixture.messages[0].id);
        assert((await page.locator('#composerTo').inputValue()).includes('source@example.test'));assert((await page.locator('#composerTo').inputValue()).includes('peer@example.test'));assert(!(await page.locator('#composerTo').inputValue()).includes('sender1@example.test'));
        assert((await page.locator('#composerCc').inputValue()).includes('copy@example.test'));assert((await page.locator('#composerBody').inputValue()).includes('> Fixture incoming plain quote'));
        await page.locator('#composerSubject').fill('Fixture reply all');await saved();await page.locator('#composerSend').click();const reply=await awaitJob('compose','Fixture reply all');
        const replyReceipt=(await receipt()).messages.find(mail=>mail.subject==='Fixture reply all');assert.equal(replyReceipt.in_reply_to,'<outbound-source-1@example.test>');assert(replyReceipt.references.includes('<fixture-parent@example.test>'));
        const sourceState=await (await context.request.get(server+'/agent/messages/'+fixture.messages[0].id,{headers:auth('compose')})).json();assert.equal(Boolean(sourceState.is_read),false);
        checks.push('reply-all recipient exclusion, safe scoped quote and MIME threading without mark-read');

        await signIn('read_send');await page.evaluate(id=>{currentEmail={id,account_id:accounts[0].id};return composeFromCurrent('forward');},fixture.messages[0].id);
        assert.equal(await page.evaluate(()=>outboundComposer.attachments.length),1);await page.locator('#composerTo').fill('forward@example.test');await page.locator('#composerSubject').fill('Fixture send-only forward');await page.locator('#composerSend').click();await awaitJob('read_send','Fixture send-only forward');
        const forward=(await receipt()).messages.find(mail=>mail.subject==='Fixture send-only forward');assert.equal(forward.attachments[0].filename,'fixture-source.txt');assert.equal(forward.attachments[0].sha256,crypto.createHash('sha256').update('fixture source attachment').digest('hex'));
        checks.push('send-only forward inline bounded authorized source attachment');

        await signIn('send');await denyDirect(['showOutboundList("drafts")','composeFromCurrent("reply")']);await compose('Fixture send-only memory');
        assert.equal(await page.evaluate(()=>outboundComposer.id),null);assert.equal(await page.locator('#composerSave').isVisible(),false);
        await closeComposer();assert.equal(await page.evaluate(()=>outboundComposer),null);checks.push('send-only memory mode/no draft or read requests/explicit discard');

        await compose('Fixture reserved file read');
        await page.evaluate(()=>{window.__fixturePendingFile=addComposerAttachments([{name:'fixture-delayed.txt',type:'text/plain',size:4,arrayBuffer:()=>new Promise(resolve=>{window.__fixtureReleaseFile=resolve;})}]);});
        await page.waitForFunction(()=>typeof window.__fixtureReleaseFile==='function');assert.equal(await page.locator('#composerSend').isDisabled(),true);
        const premature=await page.evaluate(async()=>{try{await submitComposer();return 'submitted';}catch(error){return error.message;}});assert(premature.includes('selected attachment'));
        assert.equal(await page.evaluate(()=>closeComposer()),false);
        await page.evaluate(async()=>{window.__fixtureReleaseFile(new Uint8Array([116,101,115,116]).buffer);await window.__fixturePendingFile;delete window.__fixtureReleaseFile;delete window.__fixturePendingFile;});
        await page.locator('#composerSend').click();await awaitJob('send','Fixture reserved file read');const reserved=(await receipt()).messages.find(mail=>mail.subject==='Fixture reserved file read');assert.equal(reserved.attachments[0].sha256,crypto.createHash('sha256').update('test').digest('hex'));
        checks.push('deferred real browser file read reserves attachment, blocks premature Send/close and includes exact bytes');

        // Concrete forbidden sender/account before upload byte reads or any HTTP.
        await signIn('foreign_sender');const deniedIdentity=await context.request.post(server+'/agent/outbound/drafts',{headers:auth('foreign_sender'),data:{account_id:fixture.accounts[0],sender_id:'primary',to:['recipient@example.test'],subject:'Fixture denied sender',body:'Fixture',mode:'new'}});assert.equal(deniedIdentity.status(),403);
        const foreignAccount=await context.request.get(server+'/agent/outbound/identities?account_id='+fixture.accounts[1],{headers:auth('compose')});assert.equal(foreignAccount.status(),403);
        await page.evaluate(()=>openComposer());assert.equal(await page.locator('#composerSender option').count(),1);assert.equal(await page.locator('#composerSender').inputValue(),'alias');
        const beforeUpload=requests.length;const blobDenied=await page.evaluate(async()=>{clientCapabilities.sender_ids=[];let read=false;try{await addComposerAttachments([{size:1,name:'fixture.txt',arrayBuffer(){read=true;return new ArrayBuffer(1);}}]);}catch(error){return {read,status:error.status};}});
        assert.deepEqual(blobDenied,{read:false,status:403});assert.equal(requests.slice(beforeUpload).filter(request=>request.path.includes('/outbound/')).length,0);await page.evaluate(()=>resetOutboundSession());checks.push('sender/account foreign target HTTP403 and zero-network/blob-read frontend denial');

        await signIn('manager');const beforeSettings=(await receipt()).smtp_transactions;await page.evaluate(id=>showSmtpSettings(id),fixture.accounts[0]);
        await page.locator('#smtpTest').click();await page.locator('#smtpStatus').filter({hasText:'No message was sent'}).waitFor();assert.equal((await receipt()).smtp_transactions,beforeSettings);
        await page.getByRole('button',{name:'Save settings',exact:true}).click();await page.locator('#smtpStatus').filter({hasText:'Settings saved'}).waitFor();await page.evaluate(()=>closeAccountSettings());
        checks.push('scoped SMTP masked settings/save and saved test performs no message send');

        await signIn('send');const senderPage=page;page=await context.newPage();attach(page);await page.goto(server);await signIn(null,{local:true});const ownerPage=page;page=senderPage;
        await mode('block_data');const beforeBlock=await receipt(),blockedBefore=beforeBlock.smtp_transactions;
        const dataCommandsBefore=beforeBlock.envelope_commands.filter(command=>command.command==='DATA').length;await compose('Fixture blocked SMTP');await page.locator('#composerSend').click();await page.locator('#composerDialog').waitFor({state:'detached'});
        // Observe DATA in the actual peer before measuring: it is captured before
        // its injected 2.5-second sleep, rather than merely after enqueueing.
        for(let attempt=0;attempt<100;attempt++){if((await receipt()).envelope_commands.filter(command=>command.command==='DATA').length>dataCommandsBefore)break;await new Promise(resolve=>setTimeout(resolve,20));}
        const inBlock=await receipt();assert(inBlock.envelope_commands.filter(command=>command.command==='DATA').length>dataCommandsBefore);assert.equal(inBlock.smtp_transactions,blockedBefore);
        const started=performance.now();assert.equal((await context.request.get(server+'/health')).status(),200);const healthMs=performance.now()-started;assert(healthMs<1500,'Health blocked on SMTP worker');timings.push({name:'health_during_smtp_data_delay_ms',ms:healthMs});
        const infoStarted=performance.now();const info=await ownerPage.evaluate(()=>api('/info'));assert(info && typeof info==='object');const infoMs=performance.now()-infoStarted;assert(infoMs<1500,'Vault info blocked on SMTP worker');timings.push({name:'api_info_during_smtp_data_delay_ms',ms:infoMs});
        const mailboxStarted=performance.now(),queryResponse=ownerPage.waitForResponse(response=>new URL(response.url()).pathname==='/api/query' && response.request().method()==='POST');await ownerPage.locator('#folderList button[data-folder-name="INBOX"]').click();assert.equal((await queryResponse).status(),200);
        await ownerPage.locator('.email-item[data-email-id="'+fixture.messages[0].id+'"]').waitFor();const mailboxMs=performance.now()-mailboxStarted;assert(mailboxMs<1500,'Mailbox navigation blocked on SMTP worker');timings.push({name:'mailbox_navigation_query_during_smtp_data_delay_ms',ms:mailboxMs});assert.equal((await receipt()).smtp_transactions,blockedBefore);
        await page.evaluate(()=>lockVault());await awaitJob('send','Fixture blocked SMTP');assert.equal((await receipt()).smtp_transactions,blockedBefore+1);await ownerPage.close();await mode('normal');checks.push('health, cookie-authenticated vault info and actual mailbox folder/query responsive during observed SMTP DATA block; queued worker completes after delegated sign-out');

        await signIn('send');await mode('drop_after_data');await compose('Fixture unknown SMTP');await page.locator('#composerSend').click();const unknown=await awaitJob('send','Fixture unknown SMTP','delivery_unknown',null);const unknownCount=(await receipt()).smtp_transactions;
        await page.evaluate(()=>showOutboundList('outbox'));await page.locator('#outboundRows').getByRole('button',{name:'Assume accepted',exact:true}).click();await awaitJob('send','Fixture unknown SMTP','accepted');assert.equal((await receipt()).smtp_transactions,unknownCount);await mode('normal');checks.push('actual post-DATA disconnect/unknown state and explicit assume-accepted does not replay SMTP');

        // Partial SMTP acceptance retries only refused addresses on explicit action.
        await mode('reject_rcpt');await page.evaluate(()=>removeOutboundDialog('outboundListDialog'));await compose('Fixture partial recipients');await page.locator('#composerTo').fill('accepted@example.test, refused@example.test');await page.locator('#composerSend').click();const partial=await awaitJob('send','Fixture partial recipients');
        assert.deepEqual(partial.accepted,['accepted@example.test']);assert('refused@example.test' in partial.refused);const partialBefore=await receipt();await mode('normal');await page.evaluate(()=>showOutboundList('outbox'));
        const partialRow=page.locator('#outboundRows article').filter({hasText:'Fixture partial recipients'});await partialRow.getByRole('button',{name:'Retry refused / safe recipients',exact:true}).click();
        await page.waitForFunction(()=>[...document.querySelectorAll('#outboundRows article')].filter(row=>row.textContent.includes('Fixture partial recipients')).length===2);
        const latest=(await context.request.get(server+'/agent/outbound/outbox',{headers:auth('send')}));const partialRows=(await latest.json()).outbox.filter(item=>item.subject==='Fixture partial recipients');
        assert.equal(partialRows.length,2);const retryJob=partialRows.find(item=>item.id!==partial.id);const retried=await awaitJob('send','Fixture partial recipients','accepted','filed',retryJob.id);assert.deepEqual(retried.accepted,['refused@example.test']);
        const partialAfter=await receipt();assert.equal(partialAfter.smtp_transactions,partialBefore.smtp_transactions+1);const retryEnvelope=partialAfter.envelope_commands.slice(partialBefore.envelope_commands.length).filter(command=>command.command==='RCPT');assert.equal(retryEnvelope.length,1);assert(retryEnvelope[0].argument.includes('refused@example.test'));
        checks.push('partial SMTP acceptance explicit refused-recipient retry control');

        await mode('filing_unknown');await page.evaluate(()=>removeOutboundDialog('outboundListDialog'));await compose('Fixture uncertain filing');await page.locator('#composerSend').click();const filing=await awaitJob('send','Fixture uncertain filing','accepted','filing_unknown');const filingCount=(await receipt()).smtp_transactions,sentCount=(await receipt()).sent_copies;
        await mode('normal');await page.evaluate(()=>showOutboundList('outbox'));const filingRow=page.locator('#outboundRows article').filter({hasText:'Fixture uncertain filing'});await filingRow.getByRole('button',{name:'Retry Sent filing only',exact:true}).click();await awaitJob('send','Fixture uncertain filing','accepted','filed');
        assert.equal((await receipt()).smtp_transactions,filingCount);assert.equal((await receipt()).sent_copies,sentCount);checks.push('uncertain actual IMAP APPEND filing retry Message-ID deduplicates and never resends SMTP');

        // Distinct-origin remote owner and a narrow 390px composer screenshot.
        await signIn(null,{owner:true,remember:true});assert.equal(new URL(page.url()).origin,localUI);await compose('Fixture remote owner mobile');await saved();await page.setViewportSize({width:390,height:844});
        await page.screenshot({path:path.join(directory,'outbound-390px.png')});assert(await page.locator('#composerTo').isVisible());assert(await page.locator('#composerSend').isVisible());
        const width=await page.locator('#composerDialog [role=dialog]').evaluate(node=>node.getBoundingClientRect().width);assert(width<=390);
        await page.goBack();await page.locator('#composerDialog').waitFor({state:'detached'});await page.evaluate(()=>handleNativeBackground());await page.evaluate(()=>handleNativeForeground());await page.waitForFunction(()=>!document.getElementById('mainApp').classList.contains('hidden'));
        assert.equal(await page.evaluate(()=>outboundComposer),null);checks.push('remote owner packaged local UI/390px modal/Back flush and native bridge background clear/reconnect');
        await page.setViewportSize({width:1280,height:900});await page.evaluate(async()=>{await showSettings('keys');showCreateApiKeyForm();});
        await page.locator('#apiKeyName').fill('Fixture typed owner sender');await page.locator('#apiKeyAccounts').fill(String(fixture.accounts[0]));await page.locator('#apiKeySenders').fill(fixture.accounts[0]+':primary');
        for(const id of ['apiKeyPermRead','apiKeyPermSync','apiKeyPermWrite'])await page.locator('#'+id).setChecked(false);
        await page.locator('#apiKeyPerm_draft').setChecked(true);await page.locator('#apiKeyPerm_send').setChecked(true);await page.evaluate(()=>createApiKey());
        const ownerGrant=await page.evaluate(async()=>{const result=await api('/keys');document.getElementById('apiKeyValue').textContent='';return result.keys.find(key=>key.name==='Fixture typed owner sender');});
        assert.equal(ownerGrant.sender_ids,fixture.accounts[0]+':primary');assert(ownerGrant.permissions.includes('draft') && ownerGrant.permissions.includes('send'));checks.push('actual owner UI typed key creation retains requested sender scope');
        await page.evaluate(()=>closeAccountsModal());await warmReconnect('remote');await coldReconnect('remote');await explicitLockStaysSignedOut();
        checks.push('DPAPI remembered owner adapted native warm/foreground and fresh WebView cold reconnect; explicit lock suppresses foreground login');
        await signIn('compose',{remember:true});await warmReconnect('agent');await coldReconnect('agent');await explicitLockStaysSignedOut();
        checks.push('DPAPI remembered scoped API key adapted native warm/foreground and fresh WebView cold reconnect retains account/sender/grants; explicit lock suppresses foreground login');
        // Lock suppression belongs to the running WebView. The retained trusted
        // profile reconnects in a new WebView; Forget is the durable removal.
        await coldReconnect('agent');checks.push('retained trusted API-key profile reconnects on cold startup after explicit running-WebView lock');
        await page.evaluate(()=>forgetRemoteProfile());assert.equal(await (await context.request.get(server+'/fixture/profile')).json(),null);
        const beforeForgottenCold=requests.length,forgottenPage=page;page=await context.newPage();attach(page);await page.goto(localUI+'?client=desktop');
        await page.waitForFunction(()=>desktopClientApi && document.getElementById('signInLoading').classList.contains('hidden'));
        assert.equal(await page.locator('#mainApp').isVisible(),false);assert.equal(await page.locator('#lockScreen').isVisible(),true);assert.equal(await page.evaluate(()=>savedRemoteProfile),null);
        assert.equal(requests.slice(beforeForgottenCold).filter(request=>request.path==='/auth/login' || request.path==='/agent/client/bootstrap').length,0);await forgottenPage.close();
        checks.push('Forget removes the actual protected saved profile and fresh WebView cold startup sends zero owner/key login requests');
        assert.equal(await page.evaluate(()=>JSON.stringify(localStorage).includes('Fixture exact snapshot')),false);
        assert.deepEqual(failures,[]);
        const final=await receipt();assert.deepEqual(final.smtp_errors,[]);assert.deepEqual(final.imap_errors,[]);
        fs.writeFileSync(path.join(directory,'outbound-browser-evidence.json'),JSON.stringify({passed:true,checks,timings,smtp_transactions:final.smtp_transactions,sent_copies:final.sent_copies,
            screenshots:['outbound-desktop.png','outbound-390px.png','outbound-html-draft.png'],fixture_mime:'fixture-sent.eml',
            platform_limit:'Actual Windows SQLCipher HTTP and socket SMTP/IMAP with local packaged UI; native profile lifecycle represented by browser bindings. No physical Android/device/provider claim.'},null,2));
        console.log('PASS: integrated outbound HTTP/browser/socket proof. Evidence contains fixture data only.');
    } catch(error) {
        console.error(error.stack);console.error('Page errors: '+JSON.stringify(failures));console.error('Recent paths: '+JSON.stringify(requests.slice(-15).map(request=>({path:request.path,method:request.method}))));
        if(!page.isClosed()){console.error('UI status: '+await page.locator('#statusText').textContent());await page.evaluate(()=>{const key=document.getElementById('apiKeyValue');if(key)key.textContent='';document.querySelectorAll('input[type=password]').forEach(node=>node.value='');}).catch(()=>{});await page.screenshot({path:path.join(directory,'outbound-failure.png')});}
        throw error;
    } finally {await Promise.race([browser.close(),new Promise(resolve=>setTimeout(resolve,5000))]);}
})().then(()=>process.exit(0),error=>{console.error(error.message);process.exit(1);});
