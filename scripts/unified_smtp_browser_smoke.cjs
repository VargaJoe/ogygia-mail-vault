/* Owned Edge acceptance; Python owns the isolated SQLCipher server and sinks. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const crypto=require('node:crypto');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
const directory=path.resolve(process.argv[2]),phase=process.argv[3];
assert(['setup','manual','auto','reenable','cold'].includes(phase));
const fixture=JSON.parse(fs.readFileSync(path.join(directory,'fixture.json'),'utf8'));
const save=(name,value)=>fs.writeFileSync(path.join(directory,name),JSON.stringify(value,null,2)+'\n');
const digest=bytes=>crypto.createHash('sha256').update(bytes).digest('hex');
const secrets=[fixture.password];
const redact=text=>secrets.reduce((value,secret)=>secret?value.split(secret).join('[private fixture credential]'):value,String(text));
const receipt={phase,checks:[],screenshots:[],page_errors:[],deliveries:[]};
let launcher,browser,context,page,closed=false;
const externalRequests=[];

async function closeBrowser(){
    if(closed || !launcher)return;closed=true;
    const process=launcher.process();
    const exited=process.exitCode!==null || process.signalCode!==null?Promise.resolve():new Promise(resolve=>process.once('exit',resolve));
    const disconnected=browser?.isConnected()?new Promise(resolve=>browser.once('disconnected',resolve)):Promise.resolve();
    const closing=launcher.close();let timer;
    try{await Promise.race([Promise.all([exited,disconnected]),new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('Owned browser did not exit')),15000);})]);}
    finally{clearTimeout(timer);}
    assert.equal(browser.isConnected(),false);
    assert(process.exitCode!==null || process.signalCode!==null);
    for(const stream of process.stdio)stream?.destroy?.();
    try{await Promise.race([closing,new Promise(resolve=>{timer=setTimeout(resolve,1500);})]);}finally{clearTimeout(timer);}
    receipt.browser={pid:process.pid,exited:true,disconnected:true,exit_code:process.exitCode,signal:process.signalCode};
}
async function get(route){const response=await context.request.get(fixture.server+'/api'+route);assert.equal(response.status(),200,route);return response.json();}
function responseFor(route,method){return page.waitForResponse(response=>new URL(response.url()).pathname==='/api'+route && response.request().method()===method);}
async function signIn(){
    await page.goto(fixture.server);
    await page.locator('#sourceLocal').click();
    const name=path.basename(fixture.vault,'.cbox');
    await page.locator('#vaultSelect option').filter({hasText:name}).waitFor({state:'attached'});
    await page.locator('#vaultSelect').selectOption(name);
    await page.locator('#unlockPassword').fill(fixture.password);
    await page.locator('#unlockBtn').click();
    await page.locator('#mainApp').waitFor({state:'visible'});
}
async function signOut(){
    await page.locator('[title="Lock / sign out"]').click();
    await page.locator('#lockScreen').waitFor({state:'visible'});
    assert.equal(await page.locator('#capturePassword').count(),0);
    receipt.checks.push('Owner signed out and credential-bearing account editor removed');
}
async function screenshot(name){await page.screenshot({path:path.join(directory,name),fullPage:true,animations:'disabled'});receipt.screenshots.push(name);}
async function noOverflow(label){
    const sizes=await page.evaluate(()=>({viewport:innerWidth,document:document.documentElement.scrollWidth,
        dialogs:[...document.querySelectorAll('[role="dialog"]')].filter(node=>node.getBoundingClientRect().width).map(node=>({width:node.clientWidth,scroll:node.scrollWidth}))}));
    assert(sizes.document<=sizes.viewport+1,label+' document overflow '+JSON.stringify(sizes));
    for(const dialog of sizes.dialogs)assert(dialog.scroll<=dialog.width+1,label+' dialog overflow '+JSON.stringify(sizes));
    receipt.checks.push(label+' has no horizontal overflow');
}
async function accounts(){
    await page.getByRole('button',{name:'Settings',exact:true}).click();
    await page.getByRole('tab',{name:'Accounts',exact:true}).click();
    await page.locator('#addAccountBtn').waitFor({state:'visible'});
}
async function closeAccount(){
    await page.locator('#accountSettingsDialog').getByRole('button',{name:'Close',exact:true}).click();
    await page.locator('#accountSettingsDialog').waitFor({state:'detached'});
}
async function closeSettings(){
    await page.getByRole('dialog',{name:'Settings',exact:true}).getByRole('button',{name:'Close',exact:true}).click();
    await page.locator('#settingsModal').waitFor({state:'detached'});
}
async function createProject(index){
    await page.locator('#addAccountBtn').click();
    await page.locator('#accountKind').selectOption('smtp_capture');
    await page.locator('#capture-name').waitFor({state:'visible'});
    await page.waitForFunction(()=>!document.getElementById('capture-name').disabled);
    assert.equal(await page.locator('#capture-enabled').isChecked(),false);
    assert.equal(await page.locator('#capture-allow_network').isChecked(),false);
    await page.locator('#capture-name').fill(fixture.project_names[index]);
    await page.locator('#capture-port').fill(String(fixture.smtp_port));
    const created=responseFor('/capture/mailboxes','POST');await page.locator('#captureSave').click();
    const response=await created;assert.equal(response.status(),201);const box=await response.json();
    assert.equal(box.enabled,false);assert.equal(box.port,fixture.smtp_port);assert.equal(box.host,'127.0.0.1');
    secrets.push(box.password);
    await page.locator('#captureCredential').waitFor({state:'visible'});
    assert.equal(await page.locator('#capturePassword').inputValue(),box.password);
    const runtime={id:box.id,username:box.username,password:box.password,name:box.name};
    await page.getByRole('button',{name:'Enable listener',exact:true}).click();
    await page.waitForFunction(()=>document.getElementById('captureListenerStatus').textContent.startsWith('running'));
    await page.locator('#accountTabSmtp').click();
    await page.locator('#smtpHost').waitFor({state:'visible'});
    assert.equal(await page.locator('#capturePassword').inputValue(),'');
    assert.equal(await page.locator('#smtpAuth option[value="imap"]').count(),0);
    assert.equal(await page.locator('#smtpSentEnabled').count(),0);
    await page.locator('#smtpHost').fill('127.0.0.1');
    await page.locator('#smtpPort').fill(String(fixture.sink_port));
    await page.locator('#smtpTls').selectOption('loopback');
    await page.locator('#smtpAuth').selectOption('none');
    await page.locator('#smtpTimeout').fill('5');
    await page.locator('#smtpIdentityId_0').fill(fixture.sender_id);
    await page.locator('#smtpIdentityAddress_0').fill(fixture.sender_address);
    await page.locator('#smtpIdentityName_0').fill('Synthetic relay acceptance');
    const saving=responseFor(`/outbound/accounts/${box.id}/smtp`,'PUT');await page.locator('#smtpSave').click();
    assert.equal((await saving).status(),200);
    await page.locator('#smtpStatus').filter({hasText:'Settings saved'}).waitFor();
    if(index===0){await page.locator('#smtpHost').scrollIntoViewIfNeeded();await noOverflow('Desktop common outgoing SMTP settings');await screenshot('unified-smtp-settings-desktop.png');}
    await page.locator('#accountTabRelay').click();
    await page.locator('#captureRelayPolicyForm').waitFor({state:'visible'});
    assert.equal(await page.locator('#captureRelayEnabled').isChecked(),false);
    assert.equal(await page.locator('#captureRelayAutomatic').isChecked(),false);
    const initial=await get(`/capture/mailboxes/${box.id}/relay`);assert.equal(initial.automatic,false);
    await page.locator('#captureRelayEnabled').check();
    await page.locator('#captureRelayMode').selectOption(index===0?'original':'fixed');
    if(index===0)await page.locator('#captureRelayAllowed').fill('*@qa.example.test');
    else await page.locator('#captureRelayDestinations').fill(fixture.fixed_destination);
    await page.locator('#captureRelaySender').selectOption(fixture.sender_id);
    const policySave=responseFor(`/capture/mailboxes/${box.id}/relay`,'PUT');await page.locator('#captureRelayPolicySave').click();
    const saved=await policySave;assert.equal(saved.status(),200);assert.equal((await saved.json()).automatic,false);
    await page.locator('#captureRelayPolicyStatus').filter({hasText:'Relay policy saved'}).waitFor();
    if(index===0){
        await noOverflow('Desktop Relay account tab');await screenshot('unified-relay-settings-desktop.png');
        await page.setViewportSize({width:390,height:844});await noOverflow('390px Relay account tab');await screenshot('unified-relay-settings-mobile.png');
        await page.setViewportSize({width:1440,height:1000});
    }
    await closeAccount();
    receipt.checks.push(`Accounts UI created project ${index+1} default-off, enabled shared listener, saved common outgoing SMTP and explicit manual relay policy`);
    return runtime;
}
async function originalDownload(message){
    await page.locator('[title="View raw headers / metadata"]').click();
    await page.locator('#rawHeadersModal').waitFor({state:'visible'});
    assert((await page.locator('#rawHeadersContent').innerText()).includes('Original MIME retained'));
    const downloading=page.waitForEvent('download');
    await page.locator('#rawHeadersContent').getByRole('button',{name:'Download original EML',exact:true}).click();
    const file=await downloading,target=path.join(directory,message.label.toLowerCase()+'-downloaded.eml');await file.saveAs(target);
    assert.equal(digest(fs.readFileSync(target)),message.sha256);
    await page.locator('#rawHeadersModal button[aria-label="Close email metadata dialog"]').click();
}
async function inspectMessage(project,message,index){
    await page.locator(`#accountFilter option[value="${project.id}"]`).waitFor({state:'attached'});
    await page.locator('#accountFilter').selectOption(String(project.id));
    await page.locator('#emailList').getByText(message.subject,{exact:true}).click();
    await page.locator('#viewSubject').filter({hasText:message.subject}).waitFor({state:'visible'});
    const envelope=page.locator('#viewCaptureEnvelope');await envelope.waitFor({state:'visible'});
    if(await envelope.getAttribute('open')===null)await envelope.locator('summary').click();
    const envelopeText=await envelope.innerText();
    for(const value of [message.run_id,message.mail_from,...message.recipients])assert(envelopeText.includes(value));
    assert(!(await page.locator('#viewRecipients').innerText()).includes(fixture.blind_recipient));
    assert.equal(await page.locator('#syncBtn').isDisabled(),true);
    const frame=page.frameLocator('#emailIframe');await frame.getByRole('heading',{name:'Unified SMTP rich content',exact:true}).waitFor();
    assert((await frame.locator('body').innerText()).includes(message.body_text));
    assert.equal(await frame.locator('script,[onerror],[onclick]').count(),0);
    assert.equal(await frame.locator('body').evaluate(()=>window.__UNIFIED_UNSAFE),undefined);
    assert.equal(await page.locator('#emailIframe').getAttribute('sandbox'),'allow-same-origin');
    const inline=frame.locator('img[alt="inline fixture"]');await inline.waitFor();
    assert(!(await inline.getAttribute('src')).startsWith('cid:'));
    await originalDownload(message);
    const downloading=page.waitForEvent('download');await page.locator('#attachmentsBar').getByRole('button',{name:/unified-fixture.bin/}).click();
    const attachment=await downloading,target=path.join(directory,message.label.toLowerCase()+'-attachment.bin');await attachment.saveAs(target);
    assert.equal(digest(fs.readFileSync(target)),message.attachment_sha256);
    const events=(await get(`/capture/mailboxes/${project.id}/messages?run_id=${encodeURIComponent(message.run_id)}&limit=100`)).items;
    assert.equal(events.length,1);assert.equal(events[0].account_id,project.id);
    const other=(await get(`/capture/mailboxes/${index===0?projects[1].id:projects[0].id}/messages?run_id=${encodeURIComponent(message.run_id)}&limit=100`)).items;
    assert.equal(other.length,0);
    if(index===0 && phase==='manual'){
        await noOverflow('Desktop rich capture reader');await screenshot('unified-rich-reader-desktop.png');
        await page.setViewportSize({width:390,height:844});
        await page.locator('#emailList').getByText(message.subject,{exact:true}).click();
        await page.locator('#readingPane.mobile-reader-open').waitFor({state:'visible'});
        await noOverflow('390px rich capture reader');await screenshot('unified-rich-reader-mobile.png');
        await page.setViewportSize({width:1440,height:1000});
    }
    return events[0];
}
async function previewMessage(project,message,index,event){
    const previewRequest=responseFor(`/capture/mailboxes/${project.id}/messages/${event.id}/relay-preview`,'POST');
    await page.locator('#captureRelayPreview').click();
    const previewResponse=await previewRequest;assert.equal(previewResponse.status(),200);const preview=await previewResponse.json();
    assert.equal(preview.from_address,fixture.sender_address);
    assert.equal(preview.headers.from,message.headers.From);assert.equal(preview.headers.message_id,message.headers['Message-ID']);
    assert.equal(preview.headers.reply_to,message.headers['Reply-To']);
    assert.equal(preview.subject,message.headers.Subject);
    assert.equal(preview.headers.to,message.headers.To);assert.equal(preview.headers.cc,message.headers.Cc);
    const dialog=page.locator('#captureRelayDialog');await page.locator('#captureRelaySend').waitFor({state:'visible'});
    const previewText=await dialog.innerText();
    for(const value of [...preview.recipients,...preview.skipped_recipients,message.headers.From])assert(previewText.includes(value));
    if(index===0){
        assert.equal(preview.mode,'original');assert.deepEqual(preview.recipients,[fixture.allowed_recipient,fixture.blind_recipient]);
        assert.deepEqual(preview.skipped_recipients,[fixture.skipped_recipient]);
    }else{assert.equal(preview.mode,'fixed');assert.deepEqual(preview.recipients,[fixture.fixed_destination]);}
    return {preview,dialog};
}
async function openAndRelease(project,message,index){
    const event=await inspectMessage(project,message,index);
    const {preview,dialog}=await previewMessage(project,message,index,event);
    assert.equal(preview.can_release,true);
    if(index===0 && phase==='manual'){
        await noOverflow('Desktop relay preview');await screenshot('unified-relay-preview-desktop.png');
        await page.setViewportSize({width:390,height:844});await noOverflow('390px relay preview');await screenshot('unified-relay-preview-mobile.png');
    }
    const releasing=responseFor(`/capture/mailboxes/${project.id}/messages/${event.id}/relay`,'POST');await page.locator('#captureRelaySend').click();
    const released=await releasing;assert.equal(released.status(),202);const job=await released.json();
    await page.locator('#captureRelayPreviewStatus').filter({hasText:'Relay queued in Outbox'}).waitFor();
    assert.equal(await page.locator('#captureRelaySend').isDisabled(),true);
    const deadline=Date.now()+20000;let final;
    do{final=await get(`/outbound/outbox/${encodeURIComponent(job.id)}`);if(final.status==='accepted')break;assert(!['failed','delivery_unknown'].includes(final.status),'Unexpected delivery state '+final.status);await new Promise(resolve=>setTimeout(resolve,150));}while(Date.now()<deadline);
    assert.equal(final.status,'accepted');assert.deepEqual(final.accepted,preview.recipients);assert.deepEqual(final.refused,{});
    receipt.deliveries.push({run_id:message.run_id,account_id:project.id,event_id:event.id,job_id:job.id,preview,final_status:final.status});
    await dialog.getByRole('button',{name:'Close',exact:true}).click();await dialog.waitFor({state:'detached'});
    await page.setViewportSize({width:1440,height:1000});
    receipt.checks.push('Actual viewer Preview + Send queued one accepted outbox delivery; original download, rich safe HTML, inline CID, attachment and project isolation verified');
}
async function observeAutomatic(message){
    const event=await inspectMessage(projects[0],message,0);
    assert(event.relay?.job_id,'Automatically delivered capture must identify its outbox job');
    const {preview,dialog}=await previewMessage(projects[0],message,0,event);
    const final=await get(`/outbound/outbox/${encodeURIComponent(event.relay.job_id)}`);
    assert.equal(final.status,'accepted');assert.equal(final.relay.automatic,true);
    assert.deepEqual(final.accepted,preview.recipients);assert.deepEqual(final.refused,{});
    receipt.deliveries.push({run_id:message.run_id,account_id:projects[0].id,event_id:event.id,job_id:final.id,preview,final_status:final.status,automatic:true});
    await dialog.getByRole('button',{name:'Close',exact:true}).click();await dialog.waitFor({state:'detached'});
    receipt.checks.push('Capture/API/reader/Outbox correlated the actual automatic delivery without clicking manual Send');
}
async function configureAutomatic(enabled){
    const before=(await get('/outbound/outbox')).outbox.length;
    await accounts();
    await page.locator(`#accountList [data-acct-id="${projects[0].id}"]`).getByRole('button',{name:'Account settings',exact:true}).click();
    await page.locator('#accountTabRelay').click();await page.locator('#captureRelayAutomatic').waitFor({state:'visible'});
    await page.locator('#captureRelayAutomatic').setChecked(enabled);
    const saving=responseFor(`/capture/mailboxes/${projects[0].id}/relay`,'PUT');await page.locator('#captureRelayPolicySave').click();
    const response=await saving;assert.equal(response.status(),200);assert.equal((await response.json()).automatic,enabled);
    await page.locator('#captureRelayPolicyStatus').filter({hasText:'Relay policy saved'}).waitFor();
    assert.equal((await get('/outbound/outbox')).outbox.length,before,'Saving automatic policy must not backfill historical captures');
    if(phase==='manual'){
        await page.setViewportSize({width:390,height:844});await noOverflow('390px automatic relay switch');await screenshot('unified-relay-automatic-mobile.png');
        await page.setViewportSize({width:1440,height:1000});
    }
    await closeAccount();await closeSettings();
    receipt.checks.push(`UI saved automatic ${enabled?'on':'off'}; existing outbox job count unchanged`);
}
let projects=[];
(async()=>{
    try{
        launcher=await chromium.launchServer({channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',headless:true});
        save(phase+'-owned-browser.json',{pid:launcher.process().pid,started_at:new Date().toISOString()});
        browser=await chromium.connect(launcher.wsEndpoint());
        receipt.runtime={channel:process.env.PLAYWRIGHT_CHANNEL || 'msedge',version:browser.version(),headless:true};
        context=await browser.newContext({acceptDownloads:true,viewport:{width:1440,height:1000}});context.setDefaultTimeout(20000);
        page=await context.newPage();page.on('pageerror',error=>receipt.page_errors.push(redact(error.message)));page.on('dialog',dialog=>dialog.accept());
        page.on('request',request=>{const url=new URL(request.url());if(['http:','https:'].includes(url.protocol) && !['127.0.0.1','localhost'].includes(url.hostname))externalRequests.push(url.hostname+url.pathname);});
        await signIn();
        if(phase==='setup'){
            await accounts();for(let index=0;index<2;index++)projects.push(await createProject(index));
            save('runtime-private.json',{projects});await closeSettings();
            const boxes=(await get('/capture/mailboxes')).items;assert.equal(boxes.length,2);assert(boxes.every(box=>box.status.state==='running' && box.port===fixture.smtp_port));
        }else{
            projects=JSON.parse(fs.readFileSync(path.join(directory,'runtime-private.json'),'utf8')).projects;
            secrets.push(...projects.map(project=>project.password));
            if(phase==='manual')for(let index=0;index<2;index++)await openAndRelease(projects[index],fixture.messages[index],index);
            else if(phase==='auto')await observeAutomatic(fixture.messages[3]);
            else if(phase==='reenable'){
                const event=await inspectMessage(projects[0],fixture.messages[4],0);assert(!event.relay?.job_id,'Capture made while automatic off must have no outbox job');
                assert.equal((await get('/outbound/outbox')).outbox.length,3);
            }else if(fixture.automatic){
                await observeAutomatic(fixture.messages[2]);
                const held=(await get(`/capture/mailboxes/${projects[0].id}/messages?run_id=${encodeURIComponent(fixture.messages[4].run_id)}&limit=100`)).items;
                assert.equal(held.length,1);assert(!held[0].relay?.job_id,'Re-enable and cold restart must not backfill the disabled-period capture');
                assert.equal((await get('/outbound/outbox')).outbox.length,4);
            }else await openAndRelease(projects[0],fixture.messages[2],0);
            await page.getByRole('button',{name:'Outbox',exact:true}).first().click();
            await page.locator('#accountFilter').selectOption('');
            await page.locator('#outboundRows').waitFor({state:'visible'});
            for(const delivery of receipt.deliveries){const row=page.locator(`[data-outbound-id="${delivery.job_id}"]`);await row.waitFor();assert((await row.innerText()).includes('SMTP: accepted'));}
            await noOverflow('Desktop integrated Outbox');await screenshot('unified-'+phase+'-outbox-desktop.png');
            if(fixture.automatic && ['manual','auto','reenable'].includes(phase))await configureAutomatic(phase!=='auto');
        }
        assert.deepEqual(receipt.page_errors,[]);assert.deepEqual(externalRequests,[]);
        await signOut();await closeBrowser();receipt.completed_at=new Date().toISOString();save(phase+'-receipt.json',receipt);
        console.log(phase+' passed; owned Edge process exited and disconnected');
    }catch(error){
        if(page && !page.isClosed())await page.screenshot({path:path.join(directory,phase+'-failure.png'),fullPage:true}).catch(()=>{});
        save(phase+'-failure.json',{type:error.name,message:redact(error.message),page_errors:receipt.page_errors});throw error;
    }finally{await closeBrowser();}
})().then(()=>process.exit(0),error=>{console.error(redact(error.stack));process.exit(1);});
