import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
const source=name=>readFileSync(new URL(`../ogygia/static/src/js/${name}.js`,import.meta.url),'utf8');
const tick=()=>new Promise(setImmediate);
function harness({grants=null,handler=()=>({jobs:[]}),desktop=null,serviceMode='server',persistent=true,accountEditor=false}={}) {
    const calls=[],elements=new Map(),listeners=new Map(),prompts=[],clipboard=[];
    let active=null,servicesEnabled=persistent;
    const make=tag=>{
        const attrs=new Map(),classes=new Set();
        const node={tagName:tag.toUpperCase(),children:[],parentElement:null,value:'',textContent:'',disabled:false,checked:false,dataset:{},style:{},scrollTop:0,
            classList:{add(...v){v.forEach(x=>classes.add(x));},remove(...v){v.forEach(x=>classes.delete(x));},contains:v=>classes.has(v),toggle(v,on){if(on ?? !classes.has(v))classes.add(v);else classes.delete(v);}},
            append(...children){for(const child of children){child.remove?.();child.parentElement=this;this.children.push(child);}},appendChild(child){this.append(child);return child;},
            prepend(child){child.remove?.();child.parentElement=this;this.children.unshift(child);},before(child){const parent=this.parentElement;child.remove?.();child.parentElement=parent;parent.children.splice(parent.children.indexOf(this),0,child);},
            after(child){const parent=this.parentElement;child.remove?.();child.parentElement=parent;parent.children.splice(parent.children.indexOf(this)+1,0,child);},
            replaceChildren(...children){for(const child of [...this.children])child.remove();this.append(...children);},remove(){if(this.parentElement){this.parentElement.children.splice(this.parentElement.children.indexOf(this),1);this.parentElement=null;}},
            setAttribute(k,v){attrs.set(k,String(v));},getAttribute:k=>attrs.get(k) ?? null,hasAttribute:k=>attrs.has(k),removeAttribute:k=>attrs.delete(k),toggleAttribute(k,on){if(on)attrs.set(k,'');else attrs.delete(k);},
            addEventListener(name,fn){node['on'+name]=fn;},focus(){active=this;},
            closest(selector){if((selector==='.hidden' && classes.has('hidden')) || selector.toUpperCase()===this.tagName)return this;return this.parentElement?.closest(selector) || null;},
            querySelectorAll(selector){const out=[];const visit=parent=>{for(const c of parent.children){if(selector.split(',').some(s=>s.trim().toUpperCase()===c.tagName))out.push(c);visit(c);}};visit(this);return out;},
            querySelector(selector){if(selector.startsWith('#')) return elements.get(selector.slice(1)) || null;return this.querySelectorAll(selector)[0] || null;},
        };
        Object.defineProperties(node,{id:{get(){return this._id;},set(value){this._id=value;elements.set(value,this);}},className:{set(value){classes.clear();value.split(' ').filter(Boolean).forEach(c=>classes.add(c));}},isConnected:{get(){return this===body || Boolean(this.parentElement?.isConnected);}},firstElementChild:{get(){return this.children[0];}}});return node;
    };
    const body=make('body');const add=(tag,id,parent=body)=>{const node=make(tag);node.id=id;parent.append(node);return node;};
    const account=add('div','accountsModal'),home=add('div','accountsHome',account);add('header','accountsHeader',home);add('div','accountList',home);add('button','addAccountBtn',home);
    const formHome=add('div','accountFormHome'),accountForm=add('div','accountFormWrap',formHome);accountForm.classList.add('hidden');add('input','acctName',accountForm);
    const keys=add('div','keySection',home);add('div','apiKeyList',keys);const keyForm=add('div','apiKeyFormWrap',keys);add('input','apiKeyName',keyForm);add('input','apiKeyAccounts',keyForm);const created=add('div','apiKeyCreated',keys);add('code','apiKeyValue',created);
    for(const id of ['changePasswordModal','filtersModal']){const wrapper=add('div',id),inner=add('div',id+'Home',wrapper);add('header',id+'Header',inner);add('p',id+'Help',inner);if(id==='changePasswordModal'){const form=add('form','securityForm',inner);for(const key of ['currentMasterPassword','newMasterPassword','confirmMasterPassword'])add('input',key,form);}else{add('div','filterList',inner);add('button','addFilterBtn',inner);const form=add('div','filterFormWrap',inner);for(const key of ['filterEditId','filterFormTitle','filterName','filterField','filterOp','filterValue','filterAction','filterActionValue','filterActionValueWrap'])add('input',key,form);}}
    const document={body,addEventListener(){},createElement:make,createTextNode:text=>Object.assign(make('span'),{textContent:text}),getElementById:id=>elements.get(id) || null,querySelector:selector=>elements.get(selector.slice(1)) || null,
        querySelectorAll(selector){if(selector.startsWith('[id$='))return [...elements.values()].filter(n=>n.isConnected && /Modal$|Dialog$|Menu$/.test(n.id || ''));return [];},get activeElement(){return active;}};
    const context=vm.createContext({document,window:{addEventListener(name,fn){listeners.set(name,fn);}},navigator:{clipboard:{async writeText(text){clipboard.push(text);}}},AbortController,FormData,Blob,URL,crypto,encodeURIComponent,setTimeout,clearTimeout,
        clientLifecycleGeneration:1,clientMode:grants===null?'local':'agent',clientCapabilities:{permissions:grants || [],account_ids:[1]},remoteAccessToken:null,API:'/api',desktopClientApi:desktop,savedRemoteProfile:null,accounts:[{id:1,name:'Account A'}],filterAccountId:null,outboundComposer:null,accountSettingsState:null,
        currentOutboundView:null,currentFolder:'INBOX',searchAllFolders:false,currentLabel:null,sortOrder:'date_desc',parsedSearch:{},selectedIds:new Set(),currentEmailId:null,nativeBackClosePending:false,outboundHistoryCleanup:null,accountConnectionTestToken:0,
        confirm:text=>{prompts.push(text);return context.confirmAnswer ?? true;},isAbortError:error=>error?.name==='AbortError',outboundFail:error=>{throw error;},setStatus:text=>calls.push({status:text}),
        applyClientPermissions(){},async renderAccountList(){calls.push({load:'accounts'});},async loadApiKeys(){calls.push({load:'keys'});},async renderFilterList(){calls.push({load:'rules'});},async renderWorkspaceSync(){calls.push({load:'schedules'});},hideFilterForm(){},previewExistingRules(){},forgetRemoteProfile(){},
        async loadAccounts(){calls.push({load:'account-refresh'});},
        closeAccountSettings(){context.accountSettingsState=null;return true;},
        isCaptureAccount:account=>account?.source_kind==='smtp_capture',
        requireOutboundAccount(id){id=Number(id);if(!context.accounts.some(account=>Number(account.id)===id) || (grants!==null && !context.clientCapabilities.account_ids?.includes(id)))throw context.permissionError('Unavailable account.');return id;},
        requireOutboundSender(id,sender){context.requireOutboundAccount(id);if(!sender || (grants!==null && context.clientCapabilities.sender_ids!==null && !context.clientCapabilities.sender_ids?.includes(`${id}:${sender}`)))throw context.permissionError('Unavailable sender.');},
        populateAccountForm(account){calls.push({populate:account?.id ?? null});accountForm.classList.remove('hidden');},
        async renderSmtpSettingsPanel(id,panel,options){calls.push({smtp:id});panel.append(make('input'));options.onSaved();},
        createOutboundDialog(id,title,close){const overlay=add('div',id),dialog=add('section',id+'Panel',overlay);overlay._close=close;overlay._previousFocus=active;return{overlay,dialog};},removeOutboundDialog(id){elements.get(id)?.remove();},
        async api(path,opts={}){calls.push({path,opts});if(path==='/services'){if(opts.method==='PUT')servicesEnabled=JSON.parse(opts.body).enabled;return{mode:serviceMode,enabled:servicesEnabled,running:servicesEnabled || serviceMode==='local'};}return handler(path,opts);},async apiFetch(path,opts={}){calls.push({path,opts});const result=await handler(path,opts);return{ok:true,json:async()=>result};},apiDownload:async()=>{},
    });
    for(const name of ['client-permissions','api-keys','workspace','capture','settings','archive','modals','native-back','bulk'])vm.runInContext(source(name),context);
    if(accountEditor)vm.runInContext(source('account-settings'),context);
    // These isolated renderer regressions keep the Settings host fixture. The
    // accountEditor cases below exercise the production Accounts navigation.
    else context.renderCaptureAccountNavigation=(_state,panel)=>context.renderCaptureSettings(panel);
    context._renderSchedules=context.renderWorkspaceSync;context.renderFilterList=async()=>calls.push({load:'rules'});context.applyClientPermissions=()=>{};context.renderWorkspaceSync=async()=>calls.push({load:'schedules'});context.loadApiKeys=async()=>calls.push({load:'keys'});
    return{context,calls,prompts,clipboard,get:id=>elements.get(id),run:code=>vm.runInContext(code,context),button:text=>body.querySelectorAll('button').find(n=>n.textContent===text),listeners};
}
async function click(node){assert.ok(node,'Expected button');return node.onclick({preventDefault(){}});}

const captureMailbox=(overrides={})=>({id:12,account_id:12,name:'Checkout / staging',host:'127.0.0.1',port:1025,username:'capture-12',enabled:false,allow_network:false,max_message_bytes:10485760,max_messages:500,max_bytes:104857600,retention_hours:168,revision:1,status:{state:'disabled',message:'Listener is disabled.'},...overrides});

test('unified Accounts creates a test account without IMAP, unlocks sending and clears the one-time secret on tab/close',async()=>{
    const ui=harness({accountEditor:true,handler:(path,opts)=>{
        if(path==='/capture/mailboxes' && opts.method==='POST'){ui.context.accounts.push({id:12,name:'Staging',source_kind:'smtp_capture'});return captureMailbox({password:'one-time-fixture'});}
        return{items:[]};
    }});
    await ui.context.openAccountSettings();
    assert.equal(ui.get('accountKind').value,'imap');assert.equal(ui.get('accountTabSmtp').disabled,true);
    ui.get('accountKind').value='smtp_capture';await ui.get('accountKind').onchange();
    assert.equal(ui.get('accountFormWrap').parentElement.id,'accountFormHome');
    assert.equal(ui.get('accountTabImap').textContent,'Receive (SMTP test)');assert.equal(ui.get('capture-port').value,1025);
    assert.equal(ui.get('captureMailbox').parentElement.classList.contains('hidden'),true);
    ui.get('capture-name').value='Staging';ui.get('capture-name').oninput();
    await ui.get('captureForm').onsubmit({preventDefault(){}});
    const create=ui.calls.find(call=>call.opts?.method==='POST');assert.equal(create.path,'/capture/mailboxes');assert.equal('imap_host' in JSON.parse(create.opts.body),false);
    assert.equal(ui.get('capturePassword').value,'one-time-fixture');assert.equal(ui.get('accountTabSmtp').disabled,false);assert.equal(ui.get('accountKind').disabled,true);
    await ui.get('accountTabSmtp').onclick();assert.equal(ui.get('capturePassword').value,'');assert.ok(ui.calls.some(call=>call.smtp===12));
    assert.equal(ui.context.closeAccountSettings(),true);assert.equal(ui.run('captureSettingsState'),null);assert.equal(ui.run('accountSettingsState'),null);
});

test('unified Accounts kind switching and Back guard dirty edits; existing SMTP ports survive opening',async()=>{
    const ui=harness({accountEditor:true,handler:()=>({items:[captureMailbox({port:2525})]})});
    await ui.context.openAccountSettings();ui.run('accountSettingsState.dirty.imap=true');ui.context.confirmAnswer=false;
    ui.get('accountKind').value='smtp_capture';await ui.get('accountKind').onchange();assert.equal(ui.get('accountKind').value,'imap');
    ui.context.confirmAnswer=true;ui.get('accountKind').value='smtp_capture';await ui.get('accountKind').onchange();
    ui.get('capture-name').value='Unsaved project';ui.get('capture-name').oninput();ui.context.confirmAnswer=false;
    assert.equal(ui.context.window.ogygiaHandleNativeBack(),true);await tick();assert.equal(ui.get('capture-name').value,'Unsaved project');assert.ok(ui.run('accountSettingsState'));
    ui.context.confirmAnswer=true;ui.context.closeAccountSettings();ui.context.accounts.push({id:12,source_kind:'smtp_capture'});
    await ui.context.openAccountSettings(12);assert.equal(ui.get('capture-port').value,2525);assert.equal(ui.get('accountKind').isConnected,false);
    assert.equal(ui.calls.some(call=>call.path?.startsWith('/accounts/12/settings')),false);
});

test('SMTP test Settings compatibility entry navigates to the Accounts editor without a second form',async()=>{
    const ui=harness({accountEditor:true});
    await ui.context.showSettings('capture');assert.equal(ui.get('captureForm'),undefined);assert.ok(ui.button('Create SMTP test account'));
    await click(ui.button('Create SMTP test account'));assert.equal(ui.run('settingsState.tab'),'accounts');assert.equal(ui.get('accountKind').value,'smtp_capture');assert.ok(ui.get('captureForm').isConnected);
});

test('unified test account saves suppress duplicate callbacks and ignore late credentials after logout',async()=>{
    let resolve;const ui=harness({accountEditor:true,handler:(path,opts)=>opts.method==='POST'?new Promise(done=>resolve=done):{items:[]}});
    await ui.context.openAccountSettings(null,{kind:'smtp_capture'});ui.get('capture-name').value='Fixture';ui.get('capture-name').oninput();
    const submit=ui.get('captureForm').onsubmit,pending=submit({preventDefault(){}});await submit({preventDefault(){}});
    assert.equal(ui.calls.filter(call=>call.opts?.method==='POST').length,1);assert.equal(ui.context.closeAccountSettings(),false);
    const password=ui.get('capturePassword');ui.context.clientLifecycleGeneration++;ui.context.resetAccountSettings();resolve(captureMailbox({password:'late-fixture'}));await pending;
    assert.equal(password.value,'');assert.equal(ui.run('accountSettingsState'),null);assert.equal(ui.run('captureSettingsState'),null);
});

for(const operation of ['save','rotate']) test(`pending test-account ${operation} keeps Receive active until its deferred response, then tab changes clear secrets and preserve edits`,async()=>{
    let resolve;const ui=harness({accountEditor:true,handler:(path,opts)=>opts.method==='PUT' || path.endsWith('/rotate')?new Promise(done=>resolve=done):{items:[captureMailbox()]}});
    ui.context.accounts.push({id:12,source_kind:'smtp_capture'});await ui.context.openAccountSettings(12);
    if(operation==='save'){ui.get('capture-name').value='Saved project';ui.get('capture-name').oninput();}
    const pending=operation==='save'?ui.get('captureForm').onsubmit({preventDefault(){}}):click(ui.button('Rotate SMTP password'));
    assert.equal(typeof resolve,'function');assert.equal(ui.run('accountSettingsState.busy'),1);
    await ui.get('accountTabSmtp').onclick();await ui.get('accountTabRelay').onclick();
    assert.equal(ui.run('accountSettingsState.tab'),'imap');assert.equal(ui.get('accountTabImap').getAttribute('aria-selected'),'true');
    assert.equal(ui.get('accountImapPanel').classList.contains('hidden'),false);assert.equal(ui.get('capturePassword').value,'');
    assert.equal(ui.calls.some(call=>call.smtp===12 || call.path?.endsWith('/relay')),false);
    assert.match(ui.get('accountSettingsStatus').textContent,/Wait.*operation.*changing tabs/);
    resolve(captureMailbox({name:'Saved project',revision:2,password:operation==='rotate'?'deferred-rotation-secret':undefined}));await pending;
    assert.equal(ui.run('accountSettingsState.busy'),0);assert.equal(ui.run('accountSettingsState.tab'),'imap');
    assert.equal(ui.get('capturePassword').value,operation==='rotate'?'deferred-rotation-secret':'');
    if(operation==='rotate')assert.equal(ui.get('captureCredential').classList.contains('hidden'),false);
    ui.get('capture-name').value='Unsaved after response';ui.get('capture-name').oninput();
    await ui.get('accountTabSmtp').onclick();assert.equal(ui.run('accountSettingsState.tab'),'smtp');
    assert.equal(ui.get('capturePassword').value,'');assert.equal(ui.get('captureCredential').classList.contains('hidden'),true);
    await ui.get('accountTabImap').onclick();assert.equal(ui.get('capture-name').value,'Unsaved after response');assert.equal(ui.run('accountSettingsState.dirty.imap'),true);
    assert.deepEqual(ui.prompts,operation==='rotate'?['Replace the SMTP password for "Checkout / staging"? Existing senders must update their password.']:[]);
});

test('a failed existing test-account load cannot accidentally create a replacement and offers a guarded retry',async()=>{
    let attempts=0;const ui=harness({accountEditor:true,handler:()=>++attempts===1?Promise.reject(new Error('Offline')):{items:[captureMailbox({port:2525})]}});ui.context.accounts.push({id:12,source_kind:'smtp_capture'});
    await ui.context.openAccountSettings(12);assert.equal(ui.get('captureSave').disabled,true);assert.match(ui.get('captureStatus').textContent,/Offline/);
    await ui.get('captureForm').onsubmit({preventDefault(){}});assert.equal(ui.calls.some(call=>call.opts?.method==='POST'),false);
    const retry=ui.get('captureRetry').onclick;await retry();assert.equal(ui.get('capture-port').value,2525);assert.equal(ui.get('captureSave').disabled,false);
    ui.context.closeAccountSettings();const count=ui.calls.length;await retry();assert.equal(ui.calls.length,count);
});

test('relay policy keeps automatic forwarding off until explicit save, warns for wildcard delivery and freezes a revisioned snapshot',async()=>{
    let resolve;const policy={enabled:false,automatic:false,mode:'original',destinations:[],allowed_recipients:[],sender_id:'primary',revision:4};
    const ui=harness({accountEditor:true,handler:(path,opts)=>{
        if(path.endsWith('/smtp'))return{identities:[{id:'primary',address:'qa@example.test'}]};
        if(path.endsWith('/relay'))return opts.method==='PUT'?new Promise(done=>resolve=done):policy;
        return{items:[captureMailbox()]};
    }});ui.context.accounts.push({id:12,source_kind:'smtp_capture'});await ui.context.openAccountSettings(12);await ui.get('accountTabRelay').onclick();
    assert.equal(ui.get('captureRelayAutomatic').checked,false);assert.ok(ui.get('captureRelayPolicyForm').querySelectorAll('p').some(node=>/not backfilled.*have not started/.test(node.textContent)));assert.equal(ui.calls.some(call=>call.opts?.method==='PUT'),false);ui.get('captureRelayAutomatic').checked=true;
    ui.get('captureRelayAllowed').value='*';ui.get('captureRelayAllowed').oninput();assert.equal(ui.get('captureRelayAllowAllWarning').classList.contains('hidden'),false);
    ui.get('captureRelayEnabled').checked=true;ui.context.confirmAnswer=false;
    const submit=ui.get('captureRelayPolicyForm').onsubmit,pending=submit({preventDefault(){}});await submit({preventDefault(){}});
    assert.deepEqual(ui.prompts,[]);assert.equal(ui.get('captureRelayAllowAllWarning').classList.contains('hidden'),false);
    const write=ui.calls.find(call=>call.opts?.method==='PUT');assert.equal(JSON.parse(write.opts.body).revision,4);assert.equal(JSON.parse(write.opts.body).automatic,true);assert.equal(ui.get('captureRelayAllowed').disabled,true);assert.equal(ui.context.closeAccountSettings(),false);
    resolve({...policy,revision:5});await pending;assert.equal(ui.get('captureRelayAllowed').disabled,false);assert.equal(ui.run('accountSettingsState.dirty.relay'),false);
});

test('relay preview distinguishes envelope delivery from visible headers and retries using one idempotency key',async()=>{
    let submissions=0;const preview={event_id:8,account_id:1,policy_revision:3,mode:'original',sender_id:'primary',from_address:'qa@example.test',recipients:['allowed@example.test'],skipped_recipients:['blocked@example.test'],can_release:true,headers:{from:'qa@example.test',to:'allowed@example.test, blocked@example.test',cc:'visible@example.test'}};
    const ui=harness({handler:(path,opts)=>path.endsWith('/relay-preview')?preview:opts.method==='POST'?++submissions===1?Promise.reject(new Error('Network interrupted')):{id:9}:{sender_id:'primary'}});
    await ui.context.openCaptureRelayPreview({id:8,account_id:1});const details=ui.get('captureRelayDialog').querySelectorAll('dd').map(node=>node.textContent);
    assert.ok(details.includes('allowed@example.test'));assert.ok(details.includes('blocked@example.test'));assert.ok(details.includes('allowed@example.test, blocked@example.test'));
    await click(ui.get('captureRelaySend'));assert.match(ui.get('captureRelayPreviewStatus').textContent,/same delivery request/);await click(ui.get('captureRelaySend'));
    const sends=ui.calls.filter(call=>call.opts?.method==='POST' && call.path.endsWith('/relay'));assert.equal(sends.length,2);assert.equal(JSON.parse(sends[0].opts.body).idempotency_key,JSON.parse(sends[1].opts.body).idempotency_key);assert.equal(ui.get('captureRelaySend').disabled,true);
    assert.match(ui.get('captureRelayPreviewStatus').textContent,/Outbox/);
});

test('relay UI requires read and send, validates account/sender scope and cannot refill after teardown',async()=>{
    const denied=harness({grants:['read']});await assert.rejects(denied.context.openCaptureRelayPreview({id:8,account_id:1}),error=>error.status===403);assert.deepEqual(denied.calls,[]);
    assert.equal(denied.context.delegatedRoutePermission('/capture/mailboxes/1/messages/8/relay-preview',{method:'POST'}),'read send');
    assert.throws(()=>denied.context.delegatedRoutePermission('/capture/mailboxes/1/relay',{method:'PUT'}),error=>error.status===403);
    const scoped=harness({grants:['read','send'],handler:()=>({sender_id:'forbidden'})});scoped.context.clientCapabilities.sender_ids=['1:primary'];await scoped.context.openCaptureRelayPreview({id:8,account_id:1});
    assert.equal(scoped.calls.some(call=>call.path.endsWith('/relay-preview')),false);assert.match(scoped.get('captureRelayPreviewStatus').textContent,/Unavailable sender/);
    assert.throws(()=>scoped.context.validateDelegatedTarget('/capture/mailboxes/1/messages/8/relay',{method:'POST'}),error=>error.status===403);
    let resolve;const ui=harness({handler:()=>new Promise(done=>resolve=done)});const pending=ui.context.openCaptureRelayPreview({id:8,account_id:1});await tick();const panel=ui.get('captureRelayDialog');ui.context.clientLifecycleGeneration++;ui.context.resetCaptureRelayPreview();resolve({sender_id:'primary'});await pending;assert.equal(panel.isConnected,false);assert.equal(ui.calls.length,1);
});

test('fixed QA preview preserves original visible headers and a changed policy requires a new reviewed preview',async()=>{
    const original={from:'app@example.test',to:'original@example.test',cc:'visible@example.test',reply_to:'reply@example.test',message_id:'<original@example.test>'};
    const ui=harness({handler:(path,opts)=>path.endsWith('/relay-preview')?{policy_revision:2,mode:'fixed',sender_id:'primary',from_address:'smtp@example.test',recipients:['qa@example.test'],skipped_recipients:[],can_release:true,subject:'Original subject',headers:original}:opts.method==='POST'?Promise.reject(Object.assign(new Error('Relay policy changed'),{status:409})):{sender_id:'primary'}});
    await ui.context.openCaptureRelayPreview({id:8,account_id:1});const values=ui.get('captureRelayDialog').querySelectorAll('dd').map(node=>node.textContent);
    for(const value of ['app@example.test','smtp@example.test','qa@example.test',...Object.values(original)])assert.ok(values.includes(value),value);
    await click(ui.get('captureRelaySend'));assert.equal(ui.get('captureRelaySend').disabled,true);assert.match(ui.get('captureRelayPreviewStatus').textContent,/preview again/);const count=ui.calls.length;await click(ui.get('captureRelaySend'));assert.equal(ui.calls.length,count);
});

test('held relay previews explain disabled delivery and unmatched recipients without exposing internal codes',async()=>{
    for(const reason of ['relay_disabled','no_allowed_recipients']){
        const ui=harness({handler:path=>path.endsWith('/relay-preview')?{policy_revision:1,mode:'original',sender_id:'primary',recipients:[],skipped_recipients:['blocked@example.test'],can_release:false,reason,headers:{},previous_relay:{status:'held',reason}}:{sender_id:'primary'}});
        await ui.context.openCaptureRelayPreview({id:8,account_id:1});assert.equal(ui.get('captureRelaySend').disabled,true);
        assert.match(ui.get('captureRelayPreviewStatus').textContent,reason==='relay_disabled'?/Enable it.*Relay settings/:/No delivery targets.*allowed addresses/);
        assert.doesNotMatch(ui.get('captureRelayDialog').querySelectorAll('p').map(node=>node.textContent).join(' '),/relay_disabled|no_allowed_recipients/);
    }
});

test('SMTP capture creates a default-off authenticated source and clears one-time credentials across Settings navigation',async()=>{
    const ui=harness({handler:(path,opts)=>path==='/capture/mailboxes' && opts.method==='POST'?captureMailbox({password:'fixture-one-time-password'}):{items:[]}});
    await ui.context.showSettings('capture');
    assert.equal(ui.get('capture-enabled').checked,false);assert.equal(ui.get('capture-allow_network').checked,false);
    assert.equal(ui.get('capture-host').value,'127.0.0.1');assert.equal(ui.calls.some(call=>call.opts?.method==='POST'),false);
    ui.get('capture-name').value='Checkout / staging';ui.get('capture-name').oninput();
    await ui.get('captureForm').onsubmit({preventDefault(){}});
    const create=ui.calls.find(call=>call.path==='/capture/mailboxes' && call.opts.method==='POST');
    assert.deepEqual(JSON.parse(create.opts.body),{name:'Checkout / staging',host:'127.0.0.1',port:1025,max_message_bytes:10485760,max_messages:500,max_bytes:104857600,retention_hours:168,enabled:false,allow_network:false});
    assert.equal(ui.get('capturePassword').value,'fixture-one-time-password');assert.equal(ui.run('captureSettingsState.selected.password'),undefined);
    assert.equal(ui.run('captureSettingsState.items.some(item => "password" in item)'),false);
    await click(ui.button('Copy connection settings'));assert.equal(JSON.parse(ui.clipboard[0]).password,'fixture-one-time-password');
    await ui.context.selectSettingsTab('accounts');assert.equal(ui.get('capturePassword').value,'');
    await ui.context.selectSettingsTab('capture');assert.equal(ui.get('capturePassword').value,'');
    await click(ui.button('Copy Python sender example'));assert.match(ui.clipboard.at(-1),/getpass\.getpass/);assert.doesNotMatch(ui.clipboard.at(-1),/PASTE_GENERATED_PASSWORD|fixture-one-time-password/);
});

test('SMTP capture retains dirty configuration, uses the edit revision after a status refresh and guards Back',async()=>{
    let refreshes=0;
    const ui=harness({handler:(path,opts)=>path==='/capture/mailboxes' ? {items:[captureMailbox(++refreshes>1?{revision:2,name:'Changed elsewhere',status:{state:'running',message:'Bound'}}:{})]} : captureMailbox()});
    await ui.context.showSettings('capture');
    ui.get('capture-name').value='Unsaved edit';ui.get('capture-name').oninput();
    await click(ui.button('Refresh status'));
    assert.equal(ui.get('capture-name').value,'Unsaved edit');assert.equal(ui.run('captureSettingsState.selected.revision'),1);
    assert.match(ui.get('captureListenerStatus').textContent,/running/);
    await ui.context.selectSettingsTab('accounts');await ui.context.selectSettingsTab('capture');assert.equal(ui.get('capture-name').value,'Unsaved edit');
    ui.context.confirmAnswer=false;assert.equal(ui.context.window.ogygiaHandleNativeBack(),true);await tick();assert.ok(ui.run('settingsState'));
    assert.equal(ui.get('capture-name').value,'Unsaved edit');
    const before=ui.calls.filter(call=>call.path).length;await click(ui.button('Rotate SMTP password'));assert.equal(ui.calls.filter(call=>call.path).length,before);
    await ui.get('captureForm').onsubmit({preventDefault(){}});
    const save=ui.calls.find(call=>call.path==='/capture/mailboxes/12' && call.opts.method==='PUT');
    assert.equal(JSON.parse(save.opts.body).revision,1);assert.equal(JSON.parse(save.opts.body).name,'Unsaved edit');
    ui.context.closeSettings();assert.equal(ui.run('captureSettingsState'),null);
});

test('SMTP capture suppresses duplicate saves, freezes the form and drops late credentials after logout',async()=>{
    let resolve;
    const ui=harness({handler:(path,opts)=>opts.method==='POST'?new Promise(done=>resolve=done):{items:[]}});
    await ui.context.showSettings('capture');ui.get('capture-name').value='Fixture';ui.get('capture-name').oninput();
    const submit=ui.get('captureForm').onsubmit;
    const pending=submit({preventDefault(){}});await submit({preventDefault(){}});
    assert.equal(ui.calls.filter(call=>call.opts?.method==='POST').length,1);assert.equal(ui.get('capture-name').disabled,true);
    assert.equal(ui.context.closeSettings(),false,'A save in flight is guarded');
    const password=ui.get('capturePassword');ui.context.clientLifecycleGeneration++;ui.context.resetSettings();
    resolve(captureMailbox({password:'late-fixture-password'}));await pending;
    assert.equal(password.value,'');assert.equal(ui.run('captureSettingsState'),null);assert.equal(ui.calls.some(call=>call.load==='account-refresh'),false);
    const count=ui.calls.length;await submit({preventDefault(){}});assert.equal(ui.calls.length,count,'A retained callback cannot submit after teardown');
});

test('SMTP capture initial loading cannot race a create or refill a closed Settings panel',async()=>{
    let resolve;const ui=harness({handler:()=>new Promise(done=>resolve=done)});
    const opening=ui.context.showSettings('capture');await tick();
    assert.equal(ui.get('capture-name').disabled,true);ui.get('capture-name').value='Fixture';
    await ui.get('captureForm').onsubmit({preventDefault(){}});assert.equal(ui.calls.filter(call=>call.opts?.method==='POST').length,0);
    const panel=ui.get('settingsPanel-capture');ui.context.closeSettings();resolve({items:[captureMailbox()]});await opening;
    assert.equal(panel.children.length,0);assert.equal(ui.run('captureSettingsState'),null);
});

test('SMTP capture source navigation and retained event callbacks cannot override later navigation',async()=>{
    let release,mailLoads=0,reads=0;
    const event={id:8,email_id:40,run_id:'fixture',mail_from:'from@example.test',rcpt_to:['to@example.test']};
    const ui=harness({handler:path=>path==='/capture/mailboxes'?{items:[captureMailbox()]}:{event}});
    ui.context.outboundNavigationSeq=0;ui.context.openEmail=async()=>{reads++;};
    await ui.context.showSettings('capture');await click(ui.button('Send actual SMTP self-test'));
    const retained=ui.button('Read captured message');ui.context.closeSettings();await click(retained);assert.equal(reads,0);
    await ui.context.showSettings('capture');
    ui.context.loadAccounts=()=>new Promise(done=>release=done);ui.context.loadEmails=()=>{mailLoads++;};
    const navigating=click(ui.button('Open test mail'));await tick();ui.context.outboundNavigationSeq++;release();await navigating;
    assert.equal(mailLoads,0);assert.equal(ui.context.filterAccountId,null);
});

test('SMTP capture cleanup requires an exact run or a separate explicitly confirmed selected-mailbox clear',async()=>{
    const event={id:8,email_id:40,run_id:'smoke & retry',mail_from:'sender@example.test',rcpt_to:['to@example.test','hidden@example.test'],received_at:'2026-10-23T10:00:00Z',size:250};
    const ui=harness({handler:(path,opts)=>path==='/capture/mailboxes'?{items:[captureMailbox()]}:path.endsWith('/self-test')?{event}:opts.method==='DELETE'?{deleted:1}:{items:[event]}});
    await ui.context.showSettings('capture');await click(ui.button('Delete this test run'));
    assert.equal(ui.calls.some(call=>call.opts?.method==='DELETE'),false);assert.match(ui.get('captureStatus').textContent,/exact test run ID/);
    ui.get('captureRunId').value='smoke & retry';await click(ui.button('Find run messages'));
    assert.ok(ui.calls.some(call=>call.path?.includes('run_id=smoke%20%26%20retry')));
    await click(ui.button('Delete this test run'));
    assert.equal(ui.calls.filter(call=>call.opts?.method==='DELETE').at(-1).path,'/capture/mailboxes/12/messages?run_id=smoke%20%26%20retry');
    ui.context.confirmAnswer=false;await click(ui.button('Clear selected test mailbox…'));assert.equal(ui.calls.filter(call=>call.opts?.method==='DELETE').length,1);
    ui.context.confirmAnswer=true;await click(ui.button('Clear selected test mailbox…'));
    assert.equal(ui.calls.filter(call=>call.opts?.method==='DELETE').at(-1).path,'/capture/mailboxes/12/messages?clear_all=true');
    assert.match(ui.prompts.at(-1),/ALL captured messages.*Checkout \/ staging/);
    await click(ui.button('Send actual SMTP self-test'));assert.ok(ui.calls.some(call=>call.path==='/capture/mailboxes/12/self-test' && call.opts.method==='POST'));
    assert.match(ui.get('captureStatus').textContent,/accepted and captured/);assert.ok(ui.button('Read captured message'));
});

test('SMTP capture enable sends the complete saved configuration without public metadata or defaults replacing edited limits',async()=>{
    const saved=captureMailbox({name:'Payments / QA',port:2525,max_message_bytes:4000000,max_messages:25,max_bytes:8000000,retention_hours:24,revision:3});
    const ui=harness({handler:(path,opts)=>path==='/capture/mailboxes'?{items:[saved]}:{...saved,enabled:JSON.parse(opts.body).enabled,revision:4,status:{state:'running',message:'Bound'}}});
    await ui.context.showSettings('capture');await click(ui.button('Enable listener'));
    const write=ui.calls.find(call=>call.path==='/capture/mailboxes/12' && call.opts.method==='PUT');
    assert.deepEqual(JSON.parse(write.opts.body),{name:'Payments / QA',host:'127.0.0.1',port:2525,enabled:true,allow_network:false,max_message_bytes:4000000,max_messages:25,max_bytes:8000000,retention_hours:24,revision:3});
    assert.ok(ui.button('Disable listener'));assert.match(ui.get('captureListenerStatus').textContent,/running/);
});

test('SMTP capture administration stays owner-only while delegated event reads and purges keep account scopes',async()=>{
    const ui=harness({grants:['read']});await ui.context.showSettings('accounts');
    assert.equal(ui.get('settingsTab-capture'),undefined);await assert.rejects(ui.context.showSettings('capture'),error=>error.status===403);
    assert.equal(ui.calls.some(call=>call.path?.startsWith('/capture')),false);
    assert.equal(ui.context.delegatedRoutePermission('/capture/mailboxes/1/messages'),'read');
    assert.equal(ui.context.delegatedRoutePermission('/capture/mailboxes/1/messages',{method:'DELETE'}),'purge');
    assert.throws(()=>ui.context.delegatedRoutePermission('/capture/mailboxes',{method:'POST'}),error=>error.status===403);
    assert.throws(()=>ui.context.delegatedRoutePermission('/capture/mailboxes/1/rotate',{method:'POST'}),error=>error.status===403);
    assert.doesNotThrow(()=>ui.context.validateDelegatedTarget('/capture/mailboxes/1/messages'));
    assert.throws(()=>ui.context.validateDelegatedTarget('/capture/mailboxes/2/messages'),error=>error.status===403);
});

test('SMTP envelope renders Bcc separately from MIME headers using literal DOM text',()=>{
    const ui=harness(),anchor=ui.context.document.createElement('div');ui.context.document.body.append(anchor);
    const payload='<img src=x onerror=alert(1)>';
    ui.context.renderCaptureEnvelope({run_id:payload,mail_from:'from@example.test',rcpt_to:['to@example.test',payload],received_at:'2026-10-23',size:12},anchor);
    const panel=ui.get('viewCaptureEnvelope');assert.equal(panel.isConnected,true);assert.equal(panel.querySelector('img'),null);
    assert.equal(panel.querySelectorAll('dd')[0].textContent,payload);assert.match(panel.querySelectorAll('dd')[2].textContent,/to@example.test/);
    assert.match(panel.querySelector('p').textContent,/Bcc recipients.*MIME To\/Cc/);
    ui.context.renderCaptureEnvelope(null,anchor);assert.equal(panel.isConnected,false);
});

test('local background retention and durable authority use independent default-off controls',async()=>{
    let enabled=false;
    const saved=[];
    const desktop={async load_background_settings(){return{enabled,supported:true};},async save_background_settings(values){saved.push(values.enabled);enabled=values.enabled;}};
    const ui=harness({desktop,serviceMode:'local',persistent:false});
    await ui.context.showSettings('security');
    assert.ok(ui.button('Enable background running'));
    assert.ok(ui.button('Enable persistent service access'));
    assert.match(ui.get('settingsServices').querySelectorAll('p').at(-1).textContent,/continue until this app exits/);
    await click(ui.button('Enable background running'));
    assert.deepEqual(saved,[true]);
    assert.ok(ui.button('Enable persistent service access'));
    assert.equal(ui.calls.filter(call=>call.opts?.method==='PUT').length,0,'Retaining the process grants no persistent authority');
    await click(ui.button('Enable persistent service access'));
    assert.deepEqual(saved,[true],'Enabling durable authority does not change process retention');
    assert.equal(JSON.parse(ui.calls.find(call=>call.opts?.method==='PUT').opts.body).enabled,true);
    await click(ui.button('Disable background running'));
    assert.ok(ui.button('Disable persistent service access'));
    assert.deepEqual(saved,[true,false]);
});

test('unavailable tray cannot be enabled and delegated clients do not read server authority',async()=>{
    const desktop={async load_background_settings(){return{enabled:false,supported:false,reason:'No notification area is available.'};}};
    const ui=harness({grants:['read'],desktop});
    await ui.context.showSettings('security');
    assert.equal(ui.button('Enable background running').disabled,true);
    assert.match(ui.get('settingsDesktopBackground').querySelectorAll('p').at(-1).textContent,/No notification area/);
    assert.equal(ui.calls.some(call=>call.path==='/services'),false);
    assert.equal(ui.button('Enable persistent service access'),undefined);
});

test('a late native background response cannot render into a closed Settings session',async()=>{
    let resolve;
    const desktop={load_background_settings:()=>new Promise(done=>resolve=done)};
    const ui=harness({desktop,serviceMode:'local',persistent:false});
    const pending=ui.context.showSettings('security');
    await tick();
    ui.context.closeSettings();
    resolve({enabled:false,supported:true});
    await pending;
    assert.equal(ui.button('Enable background running'),undefined);
    assert.equal(ui.calls.some(call=>call.path==='/services'),false);
});

test('read-only Settings loads allowed sections only and direct tab/import/restore routes stay gated',async()=>{
    const ui=harness({grants:['read']});await ui.context.showSettings();
    assert.deepEqual(ui.calls,[{load:'accounts'}]);
    assert.equal(ui.get('settingsTab-keys'),undefined);assert.equal(ui.get('settingsTab-security'),undefined);
    await assert.rejects(ui.context.selectSettingsTab('keys'),e=>e.status===403);
    await ui.context.selectSettingsTab('archive');assert.equal(ui.get('archiveImportFile'),undefined);
    assert.equal(ui.button('Validate backup'),undefined);
    for(const [path,grant] of [['/archive/imports','import'],['/restores/id','restore'],['/restores/id/commit','restore']])assert.equal(ui.context.delegatedRoutePermission(path),grant);
    assert.throws(()=>ui.context.requirePermission('import'),e=>e.status===403);
});

test('Settings preserves edits across ARIA keyboard tab switches and refused close',async()=>{
    const ui=harness();await ui.context.showSettings('security');
    ui.get('currentMasterPassword').value='unsaved';ui.get('settingsPanel-security').oninput();
    ui.get('settingsTab-security').onkeydown({key:'ArrowRight',preventDefault(){}});await tick();
    assert.equal(ui.get('settingsTab-keys').getAttribute('aria-selected'),'true');assert.equal(ui.get('currentMasterPassword').value,'unsaved');assert.deepEqual(ui.prompts,[]);
    ui.context.confirmAnswer=false;assert.equal(ui.context.closeSettings(),false);assert.ok(ui.run('settingsState'));assert.equal(ui.prompts.length,1);
    ui.context.confirmAnswer=true;ui.context.closeSettings();assert.equal(ui.get('currentMasterPassword').value,'');assert.equal(ui.run('settingsState'),null);
});

test('owner service controls require explicit action and delegated Settings never requests service authority',async()=>{
    const owner=harness();await owner.context.showSettings('security');
    assert.equal(owner.calls.filter(c=>c.opts?.method==='PUT').length,0);
    await click(owner.button('Disable background services'));
    const changed=owner.calls.find(c=>c.path==='/services' && c.opts.method==='PUT');
    assert.deepEqual(JSON.parse(changed.opts.body),{enabled:false});
    assert.ok(owner.button('Enable background services'));
    const delegated=harness({grants:['read']});delegated.context.savedRemoteProfile={};
    await delegated.context.showSettings('security');
    assert.equal(delegated.calls.filter(c=>c.path==='/services').length,0);
    assert.equal(delegated.get('settingsServices').classList.contains('hidden'),true);
});

test('restore validation is side-effect free until the separate explicit commit',async()=>{
    const ui=harness({grants:['restore'],handler:path=>path==='/restores/validate'?{id:'validated',bytes:80,sha256:'fixture'}:{vault_name:'new.cbox',status:'committed'}});
    ui.context.clientCapabilities.account_ids=null;await ui.context.showSettings('archive');
    ui.get('archiveBackupPassword').value='fixture-password';ui.get('archiveRestoreFile').files=[new Blob(['fixture'])];ui.get('archiveRestoreName').value='new.cbox';ui.get('archiveRestorePassword').value='new-password-fixture';
    await click(ui.get('archiveRestoreValidate'));
    assert.deepEqual(ui.calls.filter(c=>c.path).map(c=>c.path),['/restores/validate']);assert.equal(ui.get('archiveRestoreCommit').classList.contains('hidden'),false);
    await click(ui.get('archiveRestoreCommit'));assert.equal(ui.calls.at(-1).path,'/restores/validated/commit');assert.equal(ui.get('archiveBackupPassword').value,'');
});

test('native Back and tab changes invalidate delayed restore validation without commit or secret resurrection',async()=>{
    for(const close of ['back','tab']){
        let release;const ui=harness({grants:['read','restore'],handler:path=>path==='/restores/validate'?new Promise(resolve=>release=()=>resolve({id:'late'})):{jobs:[]}});ui.context.clientCapabilities.account_ids=null;
        await ui.context.showSettings('archive');ui.get('archiveBackupPassword').value='fixture-password';ui.get('archiveRestoreFile').files=[new Blob(['fixture'])];
        const pending=click(ui.get('archiveRestoreValidate'));await tick();assert.ok(release);
        if(close==='back'){assert.equal(ui.context.window.ogygiaHandleNativeBack(),true);await tick();}else await ui.context.selectSettingsTab('accounts');
        release();await pending;assert.ok(!ui.calls.some(c=>c.path?.endsWith('/commit')));assert.equal(ui.get('archiveBackupPassword').value,'');
        assert.equal(ui.run('archiveView'),null);
    }
});

test('chunked import previews without commit and persists explicit job status after commit',async()=>{
    let status='uploading';const ui=harness({grants:['import'],handler:(path,opts)=>{
        if(path==='/archive/imports' && !opts.method)return{jobs:[]};
        if(path.endsWith('/preview'))status='previewing';if(path==='/archive/imports/fixture' && !opts.method)status=status==='previewing'?'ready':'completed';if(path.endsWith('/commit'))status='importing';
        return{id:'fixture',status,filename:'fixture.eml',total_bytes:20,uploaded_bytes:20,account_id:1,folder:'Imported',total:1,new:1,imported:status==='completed'?1:0};
    }});
    await ui.context.showSettings('archive');const file=new Blob(['From: a@example.test\r\n\r\nbody']);file.name='fixture.eml';ui.get('archiveImportFile').files=[file];
    await click(ui.get('archiveImportPreview'));await tick();assert.ok(ui.button('Import previewed messages'));assert.ok(!ui.calls.some(c=>c.path?.endsWith('/commit')));
    await click(ui.button('Import previewed messages'));await new Promise(resolve=>setTimeout(resolve,100));assert.equal(ui.run('archiveView.jobs.get("fixture").status'),'completed');
    assert.equal(ui.calls.filter(c=>c.path?.endsWith('/commit')).length,1);assert.ok(ui.calls.some(c=>c.path?.includes('/chunks?offset=0') && c.opts.body instanceof Blob));
    assert.ok(!ui.calls.some(c=>c.path?.endsWith('/advance')),'The browser observes jobs; it never drives server batches');
});

test('archive export observes server status and closing Settings sends no cancellation',async()=>{
    const ui=harness({grants:['read'],handler:(path,opts)=>{
        if(path==='/archive/exports')return opts.method==='POST'?{id:'export-fixture',status:'exporting'}:{jobs:[]};
        if(path==='/archive/exports/export-fixture')return{id:'export-fixture',status:'completed',processed:1,total:1,parts:[{ordinal:0,messages:1,sha256:'fixture',filename:'part.zip'}]};
        throw new Error('Unexpected route '+path);
    }});
    await ui.context.showSettings('archive');await click(ui.button('Create segmented EML-ZIP archive'));await tick();
    assert.equal(ui.run('archiveView.exports.get("export-fixture").status'),'completed');
    assert.ok(ui.calls.some(call=>call.path==='/archive/exports/export-fixture' && !call.opts.method));
    ui.context.closeSettings();
    assert.ok(!ui.calls.some(call=>call.path?.endsWith('/advance') || call.path?.endsWith('/cancel')));
});

test('Rules preview stays inside Settings, preserves edits and native Back restores its source tab and focus',async()=>{
    for(const grants of [['read'],['read','write']]) {
        const ui=harness({grants,handler:path=>path==='/rules/preview'?{message_ids:[7],items:[{id:7,status:'previewed'}]}:{operations:[]}});
        await ui.context.showWorkspacePanel('results');ui.context.closeWorkspacePanel();
        await ui.context.showSettings('rules');const preview=ui.get('applyExistingRulesBtn');assert.ok(preview,'Read access can preview rules');preview.focus();
        ui.get('settingsPanel-rules').oninput();await click(preview);
        const workspace=ui.get('workspaceModal');
        assert.equal(workspace.classList.contains('hidden'),false);assert.equal(ui.get('settingsModal').classList.contains('hidden'),false);
        assert.equal(workspace.parentElement,ui.get('settingsPanel-workspace'),'Operations are inside the same Settings surface');
        assert.equal(workspace.getAttribute('role'),null,'No nested modal dialog');
        assert.match(ui.get('workspacePanelBody').querySelector('pre').textContent,/previewed/);
        assert.equal(Boolean(ui.button('Apply rules to this preview')),grants.includes('write'));
        assert.ok(ui.run('settingsState.dirty.has("rules")'));
        assert.equal(ui.context.window.ogygiaHandleNativeBack(),true);await tick();
        assert.equal(workspace.classList.contains('hidden'),true);assert.equal(ui.get('settingsModal').classList.contains('hidden'),false);
        assert.equal(ui.context.document.activeElement,preview);assert.ok(ui.run('settingsState.dirty.has("rules")'));
        assert.equal(ui.prompts.length,0);
    }
});

test('one Settings surface retains configuration edits while mail operations remain permission scoped',async()=>{
    const ui=harness();await ui.context.showSettings('security');
    ui.get('currentMasterPassword').value='unsaved';ui.get('settingsPanel-security').oninput();
    await ui.context.selectSettingsTab('workspace');
    assert.equal(ui.run('settingsState.tab'),'workspace');
    assert.equal(ui.get('workspaceModal').parentElement,ui.get('settingsPanel-workspace'));
    assert.deepEqual(ui.get('workspaceTabs').children.map(n=>n.textContent),['Search','Sync jobs','Provider actions','Purge','Batch results']);
    ui.get('ws_subject').value='search draft';ui.get('settingsPanel-workspace').oninput();
    assert.equal(ui.run('settingsState.dirty.has("workspace")'),false,'An operational query is not a configuration edit');
    await ui.context.selectSettingsTab('security');
    assert.equal(ui.get('currentMasterPassword').value,'unsaved');
    assert.ok(ui.get('workspaceModal').closest('.hidden'));
    await ui.context.selectSettingsTab('workspace');assert.equal(ui.get('ws_subject').value,'search draft');
    await ui.context.selectSettingsTab('security');
    ui.context.confirmAnswer=false;assert.equal(ui.context.closeSettings(),false);
    assert.equal(ui.prompts.length,1);

    const purge=harness({grants:['purge']});await purge.context.showSettings();
    assert.equal(purge.run('settingsState.tab'),'workspace');
    assert.deepEqual(purge.get('workspaceTabs').children.map(n=>n.textContent),['Purge']);
    assert.equal(purge.calls.length,0,'A purge-only client makes no mail/configuration reads');
    await assert.rejects(purge.context.showWorkspacePanel('results'),e=>e.status===403);
});

test('archive-only access cannot open mail operations by tab or retained direct handler',async()=>{
    const ui=harness({grants:['import']});await ui.context.showSettings();
    assert.equal(ui.get('settingsTab-workspace'),undefined);
    await assert.rejects(ui.context.selectSettingsTab('workspace'),e=>e.status===403);
    await assert.rejects(ui.context.showWorkspacePanel('results'),e=>e.status===403);
    assert.equal(ui.run('settingsState.tab'),'archive');
});

test('late Rules history cannot append an apply action into Search or a replacement Settings session',async()=>{
    for(const destination of ['search','new-session']) {
        let release;
        const ui=harness({handler:path=>path==='/rules/preview'?{message_ids:[7]}:path==='/operations'?new Promise(resolve=>release=resolve):{}});
        await ui.context.showSettings('rules');const pending=ui.context.previewExistingRules();await tick();assert.ok(release);
        if(destination==='search') await ui.context.showWorkspacePanel('search');
        else {ui.context.resetSettings();await ui.context.showSettings('security');}
        release({operations:[]});await pending;
        assert.equal(ui.button('Apply rules to this preview'),undefined);
        assert.equal(ui.run('settingsState.tab'),destination==='search'?'workspace':'security');
        if(destination==='search') assert.ok(ui.get('ws_subject').isConnected);
    }
});

test('late bulk preview, apply and undo retain results without replacing a newly edited Settings tab',async()=>{
    for(const action of ['preview','apply','undo']) {
        let release;const notices=[];
        const ui=harness({handler:path=>path==='/bulk'||path.endsWith('/undo')?new Promise(resolve=>release=resolve):{operations:[]}});
        ui.context.showWorkspaceNotice=(message,result)=>notices.push({message,result});
        ui.context.clearSelection=()=>{};ui.context.loadEmails=ui.context.loadFolders=ui.context.loadLabels=async()=>{};
        await ui.context.showSettings('workspace');ui.run('selectedIds.add(7);workspacePreview={request:{message_ids:[7],action:"read"},result:{message_ids:[7]},idempotencyKey:"fixture"};workspaceLastOperation="fixture";');
        const pending=action==='preview'?ui.context.previewWorkspaceBulk('read'):action==='apply'?ui.context.applyWorkspaceBulk():ui.context.undoLastBulk();
        await tick();assert.ok(release);await ui.context.selectSettingsTab('security');
        ui.get('currentMasterPassword').value='new unsaved edit';ui.get('settingsPanel-security').oninput();
        release({items:[],count:1,operation_id:'done'});await pending;
        assert.equal(ui.run('settingsState.tab'),'security');assert.equal(ui.get('currentMasterPassword').value,'new unsaved edit');
        assert.ok(ui.run('settingsState.dirty.has("security")'));assert.equal(ui.run('workspaceResult.count'),1);assert.equal(notices.length,1);
    }
});

test('an intervening Settings open-close or mail navigation invalidates an older bulk preview navigation',async()=>{
    for(const navigation of ['settings','mail']) {
    let release;const notices=[];
    const ui=harness({handler:()=>new Promise(resolve=>release=resolve)});
    ui.context.showWorkspaceNotice=(message,result)=>notices.push({message,result});ui.run('selectedIds.add(7)');
    const pending=ui.context.previewWorkspaceBulk('read');await tick();assert.ok(release);
    if(navigation==='settings') {await ui.context.showSettings('security');assert.equal(ui.context.closeSettings(),true);}
    else ui.context.outboundNavigationSeq=1;
    release({items:[],count:1});await pending;
    assert.equal(ui.run('settingsState'),null);assert.equal(ui.run('workspaceResult.count'),1);assert.equal(notices.length,1);
    }
});

test('rapid Settings reopen waits for its owned browser Back cleanup instead of closing the new dialog',async()=>{
    const ui=harness();let requestedBack=false,opened=false;
    const history={state:{base:true},pushState(value){this.state=value;},replaceState(value){this.state=value;},back(){requestedBack=true;}};
    ui.context.window.history=history;await ui.context.showSettings('security');assert.equal(ui.context.closeSettings(),true);assert.equal(requestedBack,true);
    const reopening=ui.context.showSettings('rules').then(()=>{opened=true;});await tick();
    assert.equal(opened,false);assert.equal(ui.run('settingsState'),null);
    history.state={base:true};ui.listeners.get('popstate')();await reopening;
    assert.equal(ui.run('settingsState.tab'),'rules');assert.equal(history.state.ogygiaSettings,true);
    assert.equal(ui.run('settingsHistoryCleanup'),false);
});

test('overlapping bulk previews keep the newest target and cached Apply cannot execute a different preview',async()=>{
    const releases=new Map(),applied=[],notices=[];
    const ui=harness({handler:(path,opts)=>{
        if(path!=='/bulk')return{operations:[]};
        const body=JSON.parse(opts.body),id=body.message_ids[0];
        if(!body.dry_run){applied.push(id);return{items:[],count:1};}
        const preview={items:[{id}],message_ids:[id],count:1};
        return id===8?preview:new Promise(resolve=>releases.set(id,()=>resolve(preview)));
    }});
    ui.context.showWorkspaceNotice=(message,result)=>notices.push({message,result});
    ui.context.clearSelection=()=>{};ui.context.loadEmails=ui.context.loadFolders=ui.context.loadLabels=async()=>{};
    await ui.context.showSettings('workspace');ui.run('selectedIds.add(7)');
    const older=ui.context.previewWorkspaceBulk('read');await tick();
    ui.run('selectedIds=new Set([8])');await ui.context.previewWorkspaceBulk('read');
    const oldButton=ui.button('Apply this preview');assert.ok(oldButton);
    await ui.context.selectSettingsTab('security');releases.get(7)();await older;
    assert.equal(ui.run('workspacePreview.request.message_ids[0]'),8,'Older response cannot replace newer preview');
    await ui.context.selectSettingsTab('workspace');assert.match(ui.get('workspacePanelBody').querySelector('pre').textContent,/8/);
    ui.run('selectedIds=new Set([9])');const newer=ui.context.previewWorkspaceBulk('read');await tick();
    await ui.context.selectSettingsTab('security');releases.get(9)();await newer;
    await click(oldButton);assert.deepEqual(applied,[],'Retained Apply button cannot target a changed global preview');
    assert.equal(ui.run('settingsState.tab'),'security');
    await ui.context.selectSettingsTab('workspace');assert.match(ui.get('workspacePanelBody').querySelector('pre').textContent,/9/);
    await click(ui.button('Apply this preview'));assert.deepEqual(applied,[9]);
});

test('browser Back closes the operational Rules result before retained Settings edits',async()=>{
    const ui=harness({grants:['read'],handler:path=>path==='/rules/preview'?{message_ids:[7]}:{operations:[]}});
    const history={state:{base:true},pushState(value){this.state=value;},replaceState(value){this.state=value;}};ui.context.window.history=history;
    await ui.context.showSettings('rules');const preview=ui.get('applyExistingRulesBtn');preview.focus();ui.get('settingsPanel-rules').oninput();await click(preview);
    history.state={base:true};ui.listeners.get('popstate')();await tick();
    assert.equal(ui.get('workspaceModal').classList.contains('hidden'),true);assert.equal(ui.get('settingsModal').classList.contains('hidden'),false);
    assert.equal(ui.run('settingsState.dirty.has("rules")'),true);assert.equal(history.state.ogygiaSettings,true);assert.equal(ui.context.document.activeElement,preview);
});

test('only current importing-to-completed jobs refresh readable mail without resetting selection',async()=>{
    for(const [grants,phase,resultStatus,late] of [[['import','read'],'importing','completed',false],[['import'],'importing','completed',false],[['import','read'],'previewing','ready',false],[['import','read'],'importing','completed',true]]) {
        let release;const ui=harness({grants,handler:path=>path==='/archive/imports/job'?(late?new Promise(resolve=>release=()=>resolve({id:'job',status:resultStatus,imported:1,folder:'New local folder'})):{id:'job',status:resultStatus,imported:1,folder:'New local folder'}):{jobs:[]}});
        const refreshed=[];ui.context.loadFolders=async()=>refreshed.push('folders');ui.context.loadLabels=async()=>refreshed.push('labels');ui.context.loadEmails=async reset=>refreshed.push(['mail',reset]);ui.context.showWorkspaceNotice=message=>refreshed.push(['notice',message]);
        await ui.context.showSettings('archive');ui.run(`archiveView.jobs.set('job',{id:'job',status:'${phase}',folder:'New local folder'});`);
        const running=ui.context.driveArchiveImport(ui.run('archiveView'),'job');
        if(late){await tick();ui.context.closeSettings();release();}
        await running;
        if(grants.includes('read') && phase==='importing' && !late) {
            assert.deepEqual(refreshed.slice(0,3),['folders','labels',['mail',false]]);assert.match(refreshed[3][1],/complete: 1 imported/);
        } else assert.deepEqual(refreshed,[]);
    }
});

test('late rule save cannot clear dirty edits or hide a new Settings rule editor',async()=>{
    let release;const ui=harness({handler:path=>path==='/filters'?new Promise(resolve=>release=resolve):{jobs:[]}});
    await ui.context.showSettings('rules');ui.context.showFilterForm();ui.get('filterValue').value='old';ui.get('filterName').value='old rule';ui.get('settingsPanel-rules').oninput();
    const pending=ui.context.saveFilter({preventDefault(){}});await tick();assert.ok(release);assert.equal(ui.context.closeSettings(),false,'Pending save protects normal close');
    ui.context.resetSettings();await ui.context.showSettings('rules');ui.context.showFilterForm();ui.get('filterName').value='new unsaved rule';ui.get('settingsPanel-rules').oninput();
    release({});await pending;
    assert.equal(ui.get('filterName').value,'new unsaved rule');assert.equal(ui.get('filterFormWrap').classList.contains('hidden'),false);assert.equal(ui.get('filterName').disabled,false);assert.equal(ui.run('settingsState.dirty.has("rules")'),true);
});

test('late schedule saves cannot clear dirty inputs or rerender a replacement Settings session',async()=>{
    for(const managed of [false,true]) {
        let release;const ui=harness({handler:(path,options)=>options.method==='PUT' || options.method==='POST'?new Promise(resolve=>release=resolve):{settings:{},schedules:[]}});
        await ui.context.showSettings('accounts');await ui.context._renderSchedules(ui.get('settingsSchedules'),true);
        const save=ui.button(managed?'Save account schedule':'Save schedule');ui.get('wsInterval').value='300';ui.get('settingsPanel-accounts').oninput();const pending=click(save);await tick();assert.ok(release);
        assert.equal(ui.context.closeSettings(),false);
        ui.context.resetSettings();await ui.context.showSettings('accounts');await ui.context._renderSchedules(ui.get('settingsSchedules'),true);
        ui.get('wsInterval').value='777';ui.get('settingsPanel-accounts').oninput();const newer=ui.get('wsInterval');release({});await pending;
        assert.equal(ui.get('wsInterval'),newer);assert.equal(newer.value,'777');assert.equal(ui.run('settingsState.dirty.has("accounts")'),true);assert.equal(ui.run('settingsState.busy'),false);
    }
});
