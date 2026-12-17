import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

const read = name => readFileSync(new URL(`../ogygia/static/src/js/${name}.js`,import.meta.url),'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const json = value => JSON.parse(JSON.stringify(value));
const identity = id => ({account_id:id,identities:[{id:'primary',address:`sender${id}@example.test`,name:'Fixture',signature:`Signature ${id}`}],smtp_configured:true});
const message = (id=1) => ({account_id:id,sender_id:'primary',to:['recipient@example.test'],cc:[],bcc:[],subject:'Subject',body:'Body',html_body:'',origin_email_id:null,mode:'new'});
const draft = (revision=1,values={}) => ({...message(),id:4,revision,attachments:[],...values});
const row = values => ({id:8,account_id:1,sender_id:'primary',subject:'Subject',revision:1,status:'queued',retryable:false,accepted:[],refused:{},filing_status:'not_requested',...values});
const response = (value,status=200) => ({ok:status<400,status,headers:{get:()=>null},json:async()=>value,blob:async()=>new Blob(['attachment'])});

function harness({grants=['draft','send','read','manage_keys','manage_accounts'],accountScope=[1,2],senderScope=null,handler=()=>undefined}={}) {
    const elements=new Map(),calls=[],timers=new Map(),listeners=new Map(),prompts=[],statuses=[],settingsEvents=[];
    let nextTimer=1,nextKey=1;
    const make = tag => {
        const classes=new Set(),attrs=new Map();
        const node={tagName:tag.toUpperCase(),value:'',checked:false,disabled:false,textContent:'',dataset:{},children:[],parentElement:null,
            classList:{add:name=>classes.add(name),remove:name=>classes.delete(name),contains:name=>classes.has(name),toggle(name,on){if(on ?? !classes.has(name))classes.add(name);else classes.delete(name);}},
            append(...children){for(const child of children){this.children.push(child);child.parentElement=this;}},appendChild(child){this.append(child);return child;},
            replaceChildren(...children){for(const child of [...this.children])child.remove?.();this.children=[];this.append(...children);},
            remove(){for(const child of [...this.children])child.remove?.();this.parentElement?.children.splice(this.parentElement.children.indexOf(this),1);if(this.id && elements.get(this.id)===this)elements.delete(this.id);},
            setAttribute(name,value){attrs.set(name,value);},getAttribute:name=>attrs.get(name) ?? null,removeAttribute:name=>attrs.delete(name),hasAttribute:name=>attrs.has(name),toggleAttribute(name,on){if(on)attrs.set(name,'');else attrs.delete(name);},
            addEventListener(name,fn){this['on'+name]=fn;},focus(){},click(){},
            closest(selector){if(selector==='.hidden')return classes.has('hidden')?this:this.parentElement?.closest(selector);return this.parentElement;},
            querySelectorAll(selector){const output=[];const walk=n=>{for(const child of n.children){if(selector.split(',').some(tag=>child.tagName===tag.toUpperCase()))output.push(child);walk(child);}};walk(this);return output;},
            querySelector(selector){if(selector.startsWith('#')) {const found=elements.get(selector.slice(1));for(let node=found;node;node=node.parentElement)if(node===this)return found;}return null;},
        };
        Object.defineProperty(node,'id',{get(){return this._id;},set(id){this._id=id;elements.set(id,this);}});
        Object.defineProperty(node,'innerHTML',{get(){return this._html ?? String(this.textContent).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');},set(value){this._html=value;for(const match of value.matchAll(/<(input|textarea|button|select|div|p)[^>]*\bid="([^"]+)"[^>]*>/g)){const child=make(match[1]);child.id=match[2];this.append(child);}}});
        return node;
    };
    const body=make('body');
    const context=vm.createContext({window:{ogygiaNative:null,location:{protocol:'http:'},addEventListener:(name,fn)=>listeners.set(name,fn),matchMedia:()=>({matches:false}),localStorage:{getItem(){throw Error('No message persistence allowed');},setItem(){throw Error('No message persistence allowed');}}},
        document:{body,activeElement:null,hidden:false,createElement:make,createTextNode:text=>({...make('span'),textContent:text}),getElementById:id=>elements.get(id) || null,querySelectorAll:()=>[],addEventListener(){}},
        URL,URLSearchParams,Blob,AbortController,AbortSignal,Uint8Array,crypto:{randomUUID:()=>`stable-key-${nextKey++}`},btoa:value=>Buffer.from(value,'binary').toString('base64'),console,
        setTimeout(fn,ms){const id=nextTimer++;timers.set(id,{fn,ms});return id;},clearTimeout:id=>timers.delete(id),setInterval:()=>nextTimer++,clearInterval(){},
        confirm:text=>{prompts.push(text);return context.confirmAnswer ?? true;},prompt:(text,initial)=>{prompts.push(text);return context.promptAnswer ?? initial;},alert:text=>statuses.push(text),
        setStatus:text=>statuses.push(text),isAbortError:error=>error?.name==='AbortError',
        async fetch(url,opts={}) {
            const path=url.replace(/^\/api/,'');calls.push({path,method:opts.method || 'GET',body:opts.body?JSON.parse(opts.body):null,signal:opts.signal});
            const supplied=await handler(path,opts);
            if(supplied!==undefined)return supplied?.json?supplied:response(supplied);
            if(path.startsWith('/outbound/identities?'))return response(identity(Number(new URL(path,'https://fixture').searchParams.get('account_id'))));
            if(path==='/outbound/outbox' || path==='/outbound/outbox?account_id=1')return response({outbox:[]});
            if(path==='/outbound/drafts' || path==='/outbound/drafts?account_id=1')return response({drafts:[]});
            if(path==='/query')return response({items:[],count:0,next_cursor:null});
            if(path.startsWith('/folders'))return response({folders:[{name:'INBOX',message_count:1,unread_count:0},{name:'Sent',message_count:1,unread_count:0}]});
            if(path.startsWith('/labels'))return response({labels:[]});
            throw Error('Unexpected request '+path);
        },
    });
    for (const id of ['accountFilter','emailList','folderList','labelsList','currentFolderMobile','emailCount','mailListControls','outboundListHeader','outboundListTitle','outboundListSummary','paginationBar','bulkActionBar','workspaceNotice','exportMenu','moveToMenu','emptyTrashBtn','folderSidebar','sidebarOverlay']) {
        const node=make('div');node.id=id;body.append(node);
    }
    for(const name of ['state','client-permissions','utils','accounts','api-keys','folders','labels','emails','workspace','outbound','outbound-navigation','capture'])vm.runInContext(read(name),context);
    context.setStatus=text=>statuses.push(text);
    context.refreshClientCapabilities=async()=>context.currentCapabilities;
    context._updateBulkBar=()=>{};context.refreshSearchIndexStatus=()=>{};
    context.closeReader=()=>vm.runInContext('currentEmailId=null;currentEmail=null;',context);
    const run=source=>vm.runInContext(source,context);
    // The SMTP helper is exercised in a supplied panel. The shared account
    // settings container has its own integration coverage.
    let settingsSession=null;
    context.resetAccountSettings=()=>{settingsSession=null;context.removeOutboundDialog('accountSettingsDialog');};
    context.openAccountSettings=async(accountId,options={})=>{
        assert.equal(options.tab,'smtp');context.resetAccountSettings();
        const {overlay,dialog}=context.createOutboundDialog('accountSettingsDialog','Account settings',context.resetAccountSettings);
        const panel=make('div');panel.id='smtpSettingsPanel';dialog.append(panel);
        const state={generation:run('clientLifecycleGeneration')};settingsSession=state;
        return context.renderSmtpSettingsPanel(accountId,panel,{
            composeOptions:options.composeOptions,
            isCurrent:()=>settingsSession===state && run('clientLifecycleGeneration')===state.generation && elements.get('accountSettingsDialog')===overlay,
            onDirty:()=>settingsEvents.push('dirty'),onSaved:()=>settingsEvents.push('saved'),setBusy:value=>settingsEvents.push(value?'busy':'idle'),
            openComposer:async()=>{settingsEvents.push('compose');},
        });
    };
    run(`clientMode='agent';clientCapabilities=${JSON.stringify({permissions:grants,account_ids:accountScope,sender_ids:senderScope})};accounts=[{id:1,name:'A'},{id:2,name:'B'}];`);
    return {context,run,calls,timers,elements,prompts,statuses,listeners,settingsEvents,get:id=>elements.get(id)};
}
async function until(predicate){for(let i=0;i<30 && !predicate();i++)await tick();assert.ok(predicate(),'Async boundary was not reached');}
async function seeded(ui,{dirty=false}={}) {
    await ui.context.openComposer();
    ui.run(`outboundComposer.id=4;outboundComposer.revision=1;outboundComposer.dirty=${dirty};rememberOutboundTarget(outboundDraftTargets,{id:4,account_id:1,sender_id:'primary',revision:1});`);
    return ui.run('outboundComposer');
}

test('old grants and forbidden direct handlers cause no outbound network, upload read or prompts',async()=>{
    const ui=harness({grants:['read']});
    for(const source of ['openComposer()','showOutboundList("drafts")','showOutboundList("outbox")','showSmtpSettings(1)','composeFromCurrent("reply")','submitComposer()','outboundAction(8,"cancel")','deleteOutboundDraft(4)'])await assert.rejects(Promise.resolve().then(()=>ui.run(source)),error=>error.status===403);
    let read=false;await assert.rejects(ui.context.addComposerAttachments([{arrayBuffer(){read=true;}}]));
    assert.equal(read,false);assert.deepEqual(ui.calls,[]);assert.deepEqual(ui.prompts,[]);
});

test('central transport checks conjunctive grants and sender/account metadata before the target fetch',async()=>{
    const ui=harness({grants:['send'],senderScope:['1:primary']});
    for(const [path,payload] of [['/outbound/context',{account_id:1,sender_id:'primary'}],['/outbound/submissions',{draft_id:4,revision:1}],['/outbound/submissions',{message:{...message(),sender_id:'other'}}],['/outbound/submissions',{message:message(2)}]])await assert.rejects(ui.context.api(path,{method:'POST',body:JSON.stringify(payload)}),error=>error.status===403);
    await assert.rejects(ui.context.api('/outbound/outbox/8/cancel',{method:'POST'}),error=>error.status===403);
    assert.deepEqual(ui.calls,[]);
});

test('draft-only creates acknowledged revision and cannot submit or view outbox',async()=>{
    const ui=harness({grants:['draft'],handler:path=>path==='/outbound/drafts'?draft():undefined});
    await ui.context.openComposer();
    assert.equal(ui.run('outboundComposer.dirty'),true);
    await ui.context.flushComposer();
    assert.equal(ui.run('outboundComposer.dirty'),false);assert.equal(ui.run('outboundComposer.revision'),1);
    const count=ui.calls.length;
    await assert.rejects(ui.context.submitComposer(),error=>error.status===403);
    await assert.rejects(ui.context.showOutboundList('outbox'),error=>error.status===403);
    assert.equal(ui.calls.length,count);
});

test('central relay transport requires both read and send plus a current account/sender preview target',async()=>{
    for(const grants of [['read'],['send'],['read','send']]){
        const ui=harness({grants,senderScope:['1:primary']});
        if(grants.length===1)ui.run("captureRelayTargets.set('1:8',{senderId:'primary',generation:clientLifecycleGeneration})");
        await assert.rejects(ui.context.api('/capture/mailboxes/1/messages/8/relay-preview',{method:'POST',body:'{}'}),error=>error.status===403);assert.deepEqual(ui.calls,[]);
    }
    const ui=harness({grants:['read','send','manage_accounts'],senderScope:['1:primary'],handler:()=>({sender_id:'primary'})});
    ui.run("captureRelayTargets.set('1:8',{senderId:'primary',generation:clientLifecycleGeneration})");
    await ui.context.api('/capture/mailboxes/1/messages/8/relay-preview',{method:'POST',body:'{}'});assert.equal(ui.calls.length,1);
    ui.run('clientCapabilities.sender_ids=[]');await assert.rejects(ui.context.api('/capture/mailboxes/1/messages/8/relay',{method:'POST',body:'{}'}),error=>error.status===403);assert.equal(ui.calls.length,1);
    await assert.rejects(ui.context.api('/capture/mailboxes/1/relay',{method:'PUT',body:'{}'}),error=>error.status===403);assert.equal(ui.calls.length,1);
});

test('HTML draft conversion stays visibly dirty until reviewed save; send uses the converted acknowledged revision',async()=>{
    const html='<p>API HTML body</p><script>unsafe()</script>';let stored=draft(1,{body:'',html_body:html});
    const ui=harness({handler:(path,opts)=>{
        if(path==='/outbound/drafts/4' && (opts.method || 'GET')==='GET')return stored;
        if(path==='/outbound/drafts/4' && opts.method==='PUT'){const payload=JSON.parse(opts.body),revision=stored.revision+1;stored=draft(revision,{...payload,revision});return stored;}
        if(path==='/outbound/submissions')return row();
    }});
    // DOM text extraction itself is checked with real inert browser templates
    // in the SQLCipher/socket smoke; this test exercises CAS/save/send plumbing.
    ui.context.outboundHtmlToPlainText=value=>{assert.equal(value,html);return 'API HTML body';};
    ui.run('rememberOutboundTarget(outboundDraftTargets,{id:4,account_id:1,sender_id:"primary",revision:1});');
    await ui.context.openComposer({accountId:1,draftId:4});assert.equal(ui.get('composerBody').value,'API HTML body');
    assert.equal(ui.run('outboundComposer.htmlConverted'),true);assert.equal(ui.run('outboundComposer.dirty'),true);assert.equal(ui.run('outboundComposer.message.html_body'),'');
    assert.equal([...ui.timers.values()].some(timer=>timer.ms===700),false,'Opening alone must not overwrite the server HTML draft');
    await ui.context.flushComposer();assert.equal(stored.body,'API HTML body');assert.equal(stored.html_body,'');
    ui.get('composerBody').value='Reviewed plain edit';ui.context.composerChanged();await ui.context.submitComposer();
    assert.equal(stored.body,'Reviewed plain edit');assert.equal(stored.html_body,'');
    const submitted=ui.calls.find(call=>call.path==='/outbound/submissions').body;assert.equal(submitted.revision,stored.revision);
});

test('HTML draft with no readable text cannot silently save or send blank; reload prefers an existing visible plain alternative',async()=>{
    let stored=draft(1,{body:'',html_body:'<img src="https://fixture.invalid/image">'});
    const ui=harness({handler:path=>path==='/outbound/drafts/4'?stored:undefined});ui.context.outboundHtmlToPlainText=()=>'';
    ui.run('rememberOutboundTarget(outboundDraftTargets,{id:4,account_id:1,sender_id:"primary",revision:1});');
    await ui.context.openComposer({accountId:1,draftId:4});assert.equal(ui.get('composerSend').disabled,true);const count=ui.calls.length;
    await assert.rejects(ui.context.flushComposer(),/Enter a message/);await assert.rejects(ui.context.submitComposer(),/Enter a message/);assert.equal(ui.calls.length,count);
    stored=draft(2,{body:'Existing reviewed plain alternative',html_body:'<p>Different hidden rich alternative</p>'});
    ui.context.outboundHtmlToPlainText=()=>{throw Error('Existing visible plain text must be preferred');};await ui.context.reloadComposerDraft();
    assert.equal(ui.get('composerBody').value,'Existing reviewed plain alternative');assert.equal(ui.run('outboundComposer.message.html_body'),'');assert.equal(ui.run('outboundComposer.dirty'),true);
});

test('closing or changing account from an untouched HTML conversion preserves the saved rich draft',async()=>{
    const original=draft(1,{body:'',html_body:'<p>Saved <b>rich</b> draft</p>'});
    for (const changeAccount of [false,true]) {
        const ui=harness({handler:path=>path==='/outbound/drafts/4'?original:undefined});
        ui.context.outboundHtmlToPlainText=()=> 'Saved rich draft';
        ui.run('rememberOutboundTarget(outboundDraftTargets,{id:4,account_id:1,sender_id:"primary",revision:1});');
        await ui.context.openComposer({accountId:1,draftId:4});
        assert.equal(ui.run('outboundComposer.conversionUnedited'),true);
        if (changeAccount) await ui.context.changeComposerAccount(2);
        else assert.equal(await ui.context.closeComposer(),true);
        assert.equal(ui.calls.some(call=>call.path==='/outbound/drafts/4' && call.method==='PUT'),false);
        assert.equal(original.revision,1);assert.equal(original.html_body,'<p>Saved <b>rich</b> draft</p>');
        if (changeAccount) assert.equal(ui.run('outboundComposer.accountId'),2);
        else assert.equal(ui.run('outboundComposer'),null);
    }
});

test('closing while HTML reload is pending rechecks preview protection after the queued read',async()=>{
    let pause=false,release;
    const original=draft(2,{body:'',html_body:'<p>Unchanged saved rich draft</p>'});
    const ui=harness({handler:async(path,opts)=>{
        if(path!=='/outbound/drafts/4')return;
        if(pause && (opts.method || 'GET')==='GET')await new Promise(resolve=>release=resolve);
        return original;
    }});
    ui.context.outboundHtmlToPlainText=()=> 'Unchanged saved rich draft';
    ui.run('rememberOutboundTarget(outboundDraftTargets,{id:4,account_id:1,sender_id:"primary",revision:1});');
    await ui.context.openComposer({accountId:1,draftId:4});pause=true;
    const reload=ui.context.reloadComposerDraft();await until(()=>release);
    const closing=ui.context.closeComposer();await tick();
    assert.equal(ui.calls.some(call=>call.method==='PUT'),false);
    release();await Promise.all([reload,closing]);
    assert.equal(ui.run('outboundComposer'),null);assert.equal(ui.calls.some(call=>call.method==='PUT'),false);
    assert.equal(original.html_body,'<p>Unchanged saved rich draft</p>');assert.equal(original.revision,2);
});

test('send-only composes in memory and retries an identical inline snapshot and idempotency key',async()=>{
    let attempts=0;
    const ui=harness({grants:['send'],handler:path=>{
        if(path==='/outbound/submissions'){if(++attempts===1)throw Error('Network lost after enqueue');return row();}
    }});
    await ui.context.openComposer();
    ui.get('composerTo').value='recipient@example.test';ui.get('composerBody').value='Exact text';ui.context.composerChanged();
    assert.equal([...ui.timers.values()].some(timer=>timer.ms===700),false);
    assert.throws(()=>ui.context.flushComposer(),error=>error.status===403);
    await ui.context.submitComposer();
    assert.equal(ui.run('Boolean(outboundComposer.pendingSubmission)'),true);assert.equal(ui.get('composerBody').disabled,true);
    assert.throws(()=>ui.context.composerChanged(),/pending submission/);
    await ui.context.submitComposer();
    const submissions=ui.calls.filter(call=>call.path==='/outbound/submissions');
    assert.equal(submissions.length,2);assert.deepEqual(submissions[0].body,submissions[1].body);assert.equal(submissions[0].body.message.body,'Exact text');
    assert.equal(ui.calls.some(call=>call.path.startsWith('/outbound/drafts')),false);assert.equal(ui.run('outboundComposer'),null);
});

test('send-only forward includes only authorized bounded context attachments with plain message content',async()=>{
    const ui=harness({grants:['read','send'],handler:path=>path==='/outbound/context'?{...message(),mode:'forward',origin_email_id:7,body:'> Safe quote',attachments:[{filename:'note.txt',content_type:'text/plain',data_base64:'Zml4dHVyZQ=='}]}:path==='/outbound/submissions'?row():undefined});
    ui.run('currentEmail={id:7,account_id:1};');await ui.context.composeFromCurrent('forward');await ui.context.submitComposer();
    const submission=ui.calls.find(call=>call.path==='/outbound/submissions').body;
    assert.equal(submission.message.html_body,'');assert.equal(submission.message.body,'> Safe quote');assert.equal(submission.message.attachments[0].data_base64,'Zml4dHVyZQ==');
    assert.equal(ui.calls.some(call=>call.path.startsWith('/messages')),false);
});

test('autosave serializes an edit made during creation and acknowledges only the latest revision',async()=>{
    let release,active=0,maxActive=0;
    const ui=harness({handler:async(path,opts)=>{
        if(path==='/outbound/drafts'){active++;maxActive=Math.max(maxActive,active);await new Promise(resolve=>release=resolve);active--;return draft(1);}
        if(path==='/outbound/drafts/4'){active++;maxActive=Math.max(maxActive,active);active--;return draft(2,{body:JSON.parse(opts.body).body});}
    }});
    await ui.context.openComposer();ui.get('composerBody').value='First';ui.context.composerChanged();
    const save=ui.context.flushComposer();await until(()=>release);
    assert.equal(ui.run('outboundComposer.revision'),null);assert.equal(ui.run('outboundComposer.dirty'),true);
    ui.get('composerBody').value='Newer';ui.context.composerChanged();const second=ui.context.flushComposer();release();await Promise.all([save,second]);
    const writes=ui.calls.filter(call=>['POST','PUT'].includes(call.method));
    assert.equal(maxActive,1);assert.equal(writes.length,2);assert.equal(writes[1].body.revision,1);assert.equal(writes[1].body.body,'Newer');assert.equal(ui.run('outboundComposer.revision'),2);assert.equal(ui.run('outboundComposer.dirty'),false);
});

test('CAS conflict preserves unsaved text and only an explicit reload adopts the server revision',async()=>{
    const ui=harness({handler:(path,opts)=>path==='/outbound/drafts/4'?(opts.method==='PUT'?response({detail:{code:'draft_conflict',message:'Changed',current_revision:3}},409):draft(3,{body:'Server text'})):undefined});
    const state=await seeded(ui);ui.get('composerBody').value='Unsaved local';ui.context.composerChanged();
    await assert.rejects(ui.context.flushComposer().catch(error=>{ui.context.composerError(state,error);throw error;}),error=>error.status===409);
    assert.equal(ui.run('outboundComposer.message.body'),'Unsaved local');assert.equal(ui.run('outboundComposer.revision'),1);assert.equal(ui.run('outboundComposer.conflict'),true);
    const count=ui.calls.length;await assert.rejects(ui.context.flushComposer(),/Reload and review/);assert.equal(ui.calls.length,count);
    await ui.context.reloadComposerDraft();assert.equal(ui.get('composerBody').value,'Server text');assert.equal(ui.run('outboundComposer.revision'),3);assert.equal(ui.run('outboundComposer.dirty'),false);
});

test('a delayed server reload preserves edits made after its explicit discard confirmation',async()=>{
    let release;
    const ui=harness({handler:async path=>{if(path==='/outbound/drafts/4'){await new Promise(resolve=>release=resolve);return draft(2,{body:'Server revision body'});}}});
    await seeded(ui,{dirty:true});ui.run('outboundComposer.conflict=true;');
    const reload=ui.context.reloadComposerDraft();await until(()=>release);
    ui.get('composerBody').value='New text typed while reload is pending';ui.context.composerChanged();
    release();await reload;
    assert.equal(ui.get('composerBody').value,'New text typed while reload is pending');
    assert.equal(ui.run('outboundComposer.message.body'),'New text typed while reload is pending');
    assert.equal(ui.run('outboundComposer.dirty'),true);assert.equal(ui.run('outboundComposer.conflict'),true);
    assert.equal(ui.run('outboundComposer.revision'),1);assert.equal(ui.run('outboundDraftTargets.get("4").revision'),1);
    assert.match(ui.get('composerStatus').children[0].textContent,/newer local edits were kept/);
    await assert.rejects(ui.context.flushComposer(),/Reload and review/);
    const retry=ui.context.reloadComposerDraft();await until(()=>ui.calls.filter(call=>call.path==='/outbound/drafts/4').length===2);
    release();await retry;assert.equal(ui.get('composerBody').value,'Server revision body');
    assert.equal(ui.run('outboundComposer.revision'),2);assert.equal(ui.run('outboundComposer.dirty'),false);
});

test('server reload waits for an in-flight save before requesting the current draft revision',async()=>{
    let release;let stored=draft(1);const order=[];
    const ui=harness({handler:async(path,opts)=>{
        if(path!=='/outbound/drafts/4')return;
        order.push(opts.method || 'GET');
        if(opts.method==='PUT'){await new Promise(resolve=>release=resolve);stored=draft(2,{body:JSON.parse(opts.body).body});}
        return stored;
    }});
    await seeded(ui);ui.get('composerBody').value='Explicitly saved newer text';ui.context.composerChanged();
    const save=ui.context.flushComposer();await until(()=>release);
    const reload=ui.context.reloadComposerDraft();await tick();assert.deepEqual(order,['PUT']);
    release();await Promise.all([save,reload]);assert.deepEqual(order,['PUT','GET']);
    assert.equal(ui.get('composerBody').value,'Explicitly saved newer text');assert.equal(ui.run('outboundComposer.revision'),2);
});

test('queued reload confirmations cannot discard edits made after both confirmations',async()=>{
    const releases=[];
    const ui=harness({handler:async path=>{if(path==='/outbound/drafts/4'){await new Promise(resolve=>releases.push(resolve));return draft(2,{body:'Server revision body'});}}});
    await seeded(ui,{dirty:true});ui.run('outboundComposer.conflict=true;');
    const first=ui.context.reloadComposerDraft();await until(()=>releases.length===1);
    const second=ui.context.reloadComposerDraft();
    ui.get('composerBody').value='Typed after both confirmations';ui.context.composerChanged();
    releases[0]();await first;await until(()=>releases.length===2);releases[1]();await second;
    assert.equal(ui.get('composerBody').value,'Typed after both confirmations');
    assert.equal(ui.run('outboundComposer.message.body'),'Typed after both confirmations');
    assert.equal(ui.run('outboundComposer.dirty'),true);assert.equal(ui.run('outboundComposer.conflict'),true);
    assert.equal(ui.run('outboundComposer.revision'),1);
});

test('late save after teardown cannot repopulate content, target caches or a new composer',async()=>{
    let release;
    const ui=harness({handler:async path=>{if(path==='/outbound/drafts'){await new Promise(resolve=>release=resolve);return draft();}}});
    await ui.context.openComposer();ui.get('composerBody').value='Secret old session';ui.context.composerChanged();const old=ui.run('outboundComposer'),input=ui.get('composerBody');
    const save=ui.context.flushComposer();await until(()=>release);ui.run('clientLifecycleGeneration++;resetOutboundSession();');
    assert.equal(input.value,'');assert.equal(old.message,null);assert.deepEqual(json(old.attachments),[]);assert.equal(old.abort.signal.aborted,true);
    await ui.context.openComposer({accountId:2});release();await assert.rejects(save,error=>error.name==='AbortError');
    assert.equal(ui.run('outboundComposer.accountId'),2);assert.equal(ui.get('composerBody').value,'Signature 2');assert.equal(ui.run('outboundDraftTargets.size'),0);
});

test('account change flushes the previous draft and creates a separate composer with no copied text',async()=>{
    const ui=harness({handler:path=>path==='/outbound/drafts'?draft():undefined});
    await ui.context.openComposer();ui.get('composerBody').value='Only account one';ui.context.composerChanged();const old=ui.run('outboundComposer');
    await ui.context.changeComposerAccount(2);
    assert.equal(old.message,null);assert.equal(ui.run('outboundComposer.accountId'),2);assert.equal(ui.get('composerBody').value,'Signature 2');assert.equal(ui.calls.find(call=>call.method==='POST').body.account_id,1);
});

test('late reply context cannot overwrite a composer opened for another account',async()=>{
    let release;
    const ui=harness({handler:async path=>{if(path==='/outbound/context'){await new Promise(resolve=>release=resolve);return {...message(),body:'Stale quoted body'};}}});
    const first=ui.context.openComposer({accountId:1,originEmailId:7,mode:'reply'});await until(()=>release);
    await ui.context.openComposer({accountId:2});release();await first;
    assert.equal(ui.run('outboundComposer.accountId'),2);assert.equal(ui.get('composerBody').value,'Signature 2');
});

test('live sender narrowing denies retained composer uploads and download/remove handlers before reading blobs',async()=>{
    const ui=harness();await seeded(ui);ui.run("outboundComposer.attachments=[{id:3,filename:'secret.txt',size:4}];clientCapabilities.sender_ids=[];");
    const count=ui.calls.length;let read=false;
    for(const operation of [()=>ui.context.addComposerAttachments([{size:4,name:'x',arrayBuffer(){read=true;}}]),()=>ui.context.downloadComposerAttachment(3),()=>ui.context.removeComposerAttachment(0),()=>ui.context.submitComposer()])await assert.rejects(operation(),error=>error.status===403);
    assert.equal(read,false);assert.equal(ui.calls.length,count);
});

test('attachments save against the acknowledged parent revision and download through authenticated blob transport',async()=>{
    const ui=harness({handler:(path,opts)=>path==='/outbound/drafts/4/attachments' ? draft(2,{attachments:[{id:3,filename:'note.txt',content_type:'text/plain',size:4}]}) : path==='/outbound/drafts/4/attachments/3' ? response({}) : path==='/outbound/drafts/4/attachments/3?revision=2' ? draft(3):undefined});
    await seeded(ui);await ui.context.addComposerAttachments([{name:'note.txt',type:'text/plain',size:4,arrayBuffer:async()=>new Uint8Array([116,101,115,116]).buffer}]);
    const upload=ui.calls.find(call=>call.path==='/outbound/drafts/4/attachments');assert.equal(upload.body.revision,1);assert.equal(upload.body.data_base64,'dGVzdA==');assert.equal(ui.run('outboundComposer.revision'),2);
    // Download path authorization is checked even when the content response is a Blob.
    await ui.context.downloadComposerAttachment(3);await ui.context.removeComposerAttachment(0);
    assert.ok(ui.calls.find(call=>call.path==='/outbound/drafts/4/attachments/3'));assert.equal(ui.run('outboundComposer.revision'),3);
});

test('close first flushes a dirty draft and declining unsaved discard keeps the composer open',async()=>{
    const good=harness({handler:path=>path==='/outbound/drafts'?draft():undefined});await good.context.openComposer();await good.context.closeComposer();assert.equal(good.run('outboundComposer'),null);assert.equal(good.calls.filter(call=>call.method==='POST').length,1);
    const offline=harness({handler:path=>{if(path==='/outbound/drafts')throw Error('Offline');}});await offline.context.openComposer();offline.context.confirmAnswer=false;
    assert.equal(await offline.context.closeComposer(),false);assert.ok(offline.get('composerDialog'));assert.equal(offline.run('outboundComposer.dirty'),true);assert.match(offline.prompts[0],/not been acknowledged/);
});

test('unknown SMTP outcomes need explicit duplicate-risk resolution and accepted recipients cannot be retried',async()=>{
    const ui=harness({handler:path=>path==='/outbound/outbox/8/resolve'?row({status:'accepted'}):undefined});
    ui.run(`rememberOutboundTarget(outboundOutboxTargets,${JSON.stringify(row({status:'delivery_unknown'}))});`);ui.context.confirmAnswer=false;
    await ui.context.outboundAction(8,'resolve',{decision:'retry'});assert.equal(ui.calls.length,0);assert.match(ui.prompts[0],/duplicate-delivery/);
    ui.context.confirmAnswer=true;await ui.context.outboundAction(8,'resolve',{decision:'retry'});assert.deepEqual(ui.calls[0].body,{decision:'retry',acknowledge_duplicate_risk:true});
    ui.run(`rememberOutboundTarget(outboundOutboxTargets,${JSON.stringify(row({status:'failed',retryable:true,accepted:['accepted@example.test'],refused:{'refused@example.test':550}}))});`);ui.context.promptAnswer='accepted@example.test';const count=ui.calls.length;
    await assert.rejects(ui.context.outboundAction(8,'retry'),/Only refused recipients/);assert.equal(ui.calls.length,count);
});

test('key sender selections and central child writes cannot expand the live sender ceiling',async()=>{
    const ui=harness({senderScope:['1:primary']});
    assert.deepEqual(json(ui.context.validateKeySenderSelection('',[1])),['1:primary']);
    assert.throws(()=>ui.context.validateKeySenderSelection('1:other',[1]),error=>error.status===403);
    assert.throws(()=>ui.context.validateKeySenderSelection('2:primary',[1]),/selected account/);
    for(const sender_ids of [null,['1:other']])await assert.rejects(ui.context.api('/keys',{method:'POST',body:JSON.stringify({permissions:['send'],account_ids:[1],sender_ids})}),error=>error.status===403);
    assert.equal(ui.calls.length,0);
});

test('beforeunload warns only for unacknowledged or uncertain composer content',async()=>{
    const ui=harness();await seeded(ui);let warned=false;const event={preventDefault(){warned=true;}};
    ui.listeners.get('beforeunload')(event);assert.equal(warned,false);
    ui.get('composerBody').value='Unsaved';ui.context.composerChanged();ui.listeners.get('beforeunload')(event);assert.equal(warned,true);
    ui.context.resetOutboundSession();warned=false;ui.listeners.get('beforeunload')(event);assert.equal(warned,false);
});

test('browser Back flushes once before closing and rejected discard restores its history guard',async()=>{
    const ui=harness({handler:path=>path==='/outbound/drafts'?draft():undefined});
    const entries=[null];
    ui.context.window.history={state:null,pushState(value){entries.push(value);this.state=value;},replaceState(value){entries[entries.length-1]=value;this.state=value;},back(){entries.pop();this.state=entries.at(-1);queueMicrotask(()=>ui.listeners.get('popstate')());}};
    await ui.context.openComposer();ui.context.window.history.back();await until(()=>ui.run('outboundComposer')===null);
    assert.equal(ui.calls.filter(call=>call.method==='POST').length,1);
    const offline=harness({handler:path=>{if(path==='/outbound/drafts')throw Error('Offline');}});offline.context.confirmAnswer=false;
    offline.context.window.history={state:null,pushState(value){this.state=value;},replaceState(value){this.state=value;},back(){this.state=null;queueMicrotask(()=>offline.listeners.get('popstate')());}};
    await offline.context.openComposer();offline.context.window.history.back();await until(()=>offline.prompts.length===1);await tick();
    assert.ok(offline.run('outboundComposer'));assert.equal(offline.context.window.history.state.ogygiaComposerToken,offline.run('outboundComposer.token'));
});

test('SMTP saves a masked projection without changing blank password and tests saved connection without send',async()=>{
    const settings={host:'localhost',port:587,tls:'starttls',auth:'password',username:'fixture',timeout:15,identities:identity(1).identities,sent_enabled:true,sent_folder:'Exact Sent',sent_tls:'ssl',credential_configured:true};
    const ui=harness({handler:(path,opts)=>path==='/outbound/accounts/1/smtp'?(opts.method==='PUT'?settings:settings):path==='/outbound/accounts/1/smtp/test'?{message:'Verified'}:undefined});
    await ui.context.showSmtpSettings(1);const form=ui.get('smtpHost').parentElement;
    ui.get('smtpIdentityName_0').value='Edited fixture display name';
    await form.onsubmit({preventDefault(){}});
    const saved=ui.calls.find(call=>call.method==='PUT');assert.equal('password' in saved.body,false);assert.equal(saved.body.sent_folder,'Exact Sent');assert.equal(saved.body.sent_tls,'ssl');
    assert.equal(saved.body.identities[0].name,'Edited fixture display name');
    await ui.get('smtpTest').onclick();assert.ok(ui.calls.find(call=>call.path.endsWith('/smtp/test')));assert.equal(ui.calls.some(call=>call.path.includes('/submissions')),false);
    const password=ui.get('smtpPassword');password.value='fixture-secret';ui.context.resetOutboundSession();assert.equal(password.value,'');
});

test('SMTP settings delegation checks the live account before opening the shared container',async()=>{
    const ui=harness({accountScope:[2]});
    await assert.rejects(ui.context.showSmtpSettings(1),error=>error.status===403);
    assert.deepEqual(ui.calls,[]);assert.equal(ui.get('accountSettingsDialog'),undefined);assert.deepEqual(ui.settingsEvents,[]);
});

test('SMTP test accounts use separate outgoing auth and omit all remote IMAP Sent controls',async()=>{
    const settings={host:'127.0.0.1',port:2525,tls:'loopback',auth:'password',username:'fixture',identities:identity(1).identities};
    const ui=harness({handler:path=>path==='/outbound/accounts/1/smtp'?settings:undefined});ui.run("accounts[0].source_kind='smtp_capture'");
    await ui.context.showSmtpSettings(1);const form=ui.get('smtpHost').parentElement;
    assert.equal(ui.get('smtpSentEnabled'),undefined);assert.equal(ui.get('smtpSentFolder'),undefined);assert.doesNotMatch(form.innerHTML,/value="imap"/);
    ui.get('smtpAuth').value='imap';await form.onsubmit({preventDefault(){}});assert.match(ui.get('smtpStatus').textContent,/separate outgoing authentication/);assert.equal(ui.calls.some(call=>call.method==='PUT'),false);
    ui.get('smtpAuth').value='password';ui.get('smtpPassword').value='outgoing-fixture';await form.onsubmit({preventDefault(){}});
    const saved=ui.calls.find(call=>call.method==='PUT');assert.equal(saved.body.sent_enabled,false);assert.equal('sent_folder' in saved.body,false);assert.equal('sent_tls' in saved.body,false);assert.equal(saved.body.password,'outgoing-fixture');
});

test('SMTP identity add and remove mark the supplied panel dirty without marking its initial render',async()=>{
    const ui=harness({handler:path=>path==='/outbound/accounts/1/smtp'?{identities:identity(1).identities}:undefined});
    await ui.context.showSmtpSettings(1);assert.deepEqual(ui.settingsEvents,[]);assert.equal(ui.get('smtpDialog'),undefined);
    const add=ui.get('smtpAddIdentity').onclick;add();assert.ok(ui.get('smtpIdentityId_1'));assert.deepEqual(ui.settingsEvents,['dirty']);
    const remove=ui.get('smtpIdentityRemove_1').onclick;remove();assert.equal(ui.get('smtpIdentityId_1'),undefined);assert.deepEqual(ui.settingsEvents,['dirty','dirty']);
    ui.context.resetAccountSettings();add();remove();assert.deepEqual(ui.settingsEvents,['dirty','dirty']);
});

test('SMTP save freezes its snapshot, suppresses duplicate callbacks and releases the supplied busy state',async()=>{
    let release;
    const ui=harness({handler:async(path,opts)=>{
        if(path==='/outbound/accounts/1/smtp') {if(opts.method==='PUT')await new Promise(resolve=>release=resolve);return {identities:identity(1).identities};}
    }});
    await ui.context.showSmtpSettings(1,{accountId:1});const form=ui.get('smtpHost').parentElement;
    const port=ui.get('smtpPort');port.disabled=true;
    ui.get('smtpPassword').value='new-private-secret';
    const pending=form.onsubmit({preventDefault(){}});await until(()=>release);
    assert.equal(ui.get('smtpSave').disabled,true);assert.equal(ui.get('smtpHost').disabled,true);assert.equal(ui.get('smtpAddIdentity').disabled,true);
    await form.onsubmit({preventDefault(){}});ui.get('smtpAddIdentity').onclick();ui.get('smtpIdentityRemove_0').onclick();await ui.get('smtpTest').onclick();
    assert.equal(ui.calls.filter(call=>call.method==='PUT').length,1);assert.deepEqual(ui.settingsEvents,['busy']);
    assert.equal(ui.calls.find(call=>call.method==='PUT').body.password,'new-private-secret');
    release();await pending;
    assert.equal(ui.get('smtpSave').disabled,false);assert.equal(ui.get('smtpHost').disabled,false);assert.equal(port.disabled,true);assert.equal(ui.get('smtpPassword').value,'');
    assert.deepEqual(ui.settingsEvents,['busy','saved','idle']);assert.match(ui.get('smtpStatus').textContent,/Settings saved/);
    ui.get('smtpCompose').onclick();await tick();assert.deepEqual(ui.settingsEvents,['busy','saved','idle','compose']);
    assert.equal(ui.calls.some(call=>call.path.includes('/submissions')),false);
});

test('SMTP save and test failures remain inside the panel and recheck live permission before network',async()=>{
    const ui=harness({handler:(path,opts)=>{
        if(path==='/outbound/accounts/1/smtp') {if(opts.method==='PUT')throw Error('Save fixture unavailable');return {identities:identity(1).identities};}
        if(path.endsWith('/smtp/test'))throw Error('Connection fixture unavailable');
    }});
    await ui.context.showSmtpSettings(1);const form=ui.get('smtpHost').parentElement;
    ui.get('smtpPassword').value='keep-unacknowledged-secret';await form.onsubmit({preventDefault(){}});
    assert.equal(ui.get('smtpStatus').textContent,'Save fixture unavailable');assert.equal(ui.get('smtpPassword').value,'keep-unacknowledged-secret');assert.equal(ui.get('smtpSave').disabled,false);
    assert.deepEqual(ui.settingsEvents,['busy','idle']);await ui.get('smtpTest').onclick();assert.equal(ui.get('smtpStatus').textContent,'Connection fixture unavailable');
    ui.run('clientCapabilities.permissions=[];');const count=ui.calls.length;
    await form.onsubmit({preventDefault(){}});await ui.get('smtpTest').onclick();assert.equal(ui.calls.length,count);assert.match(ui.get('smtpStatus').textContent,/permission|allow|grant/i);
    assert.equal(ui.get('outboundFeedbackDialog'),undefined);assert.deepEqual(ui.statuses,[]);
});

test('SMTP test shows pending feedback, suppresses duplicates and ignores results after its context closes',async()=>{
    let release;
    const ui=harness({handler:async path=>{
        if(path==='/outbound/accounts/1/smtp')return {identities:identity(1).identities};
        if(path.endsWith('/smtp/test')) {await new Promise(resolve=>release=resolve);return {message:'Late verified result'};}
    }});
    await ui.context.showSmtpSettings(1);const button=ui.get('smtpTest'),status=ui.get('smtpStatus'),testSaved=button.onclick;
    const pending=testSaved();await until(()=>release);await testSaved();await ui.get('smtpHost').parentElement.onsubmit({preventDefault(){}});
    assert.equal(button.disabled,true);assert.equal(button.textContent,'Testing…');assert.match(status.textContent,/Testing the saved SMTP/);
    assert.equal(ui.calls.filter(call=>call.path.endsWith('/smtp/test')).length,1);
    assert.equal(ui.calls.some(call=>call.method==='PUT'),false);assert.equal(ui.get('smtpSave').disabled,true);
    ui.context.resetAccountSettings();release();await pending;await testSaved();
    assert.match(status.textContent,/Testing the saved SMTP/);assert.equal(button.disabled,true);assert.equal(ui.calls.filter(call=>call.path.endsWith('/smtp/test')).length,1);
    assert.equal(ui.calls.some(call=>call.path.includes('/submissions')),false);assert.deepEqual(ui.statuses,[]);
});

test('SMTP stale save releases busy state without clearing dirty state or writing to a replacement panel',async()=>{
    let release;
    const ui=harness({handler:async(path,opts)=>{
        if(path==='/outbound/accounts/1/smtp') {if(opts.method==='PUT')await new Promise(resolve=>release=resolve);return {host:'old-host',identities:identity(1).identities};}
        if(path==='/outbound/accounts/2/smtp')return {host:'current-host',identities:identity(2).identities};
    }});
    await ui.context.showSmtpSettings(1,{accountId:1});const form=ui.get('smtpHost').parentElement,status=ui.get('smtpStatus'),add=ui.get('smtpAddIdentity').onclick,compose=ui.get('smtpCompose').onclick;
    const pending=form.onsubmit({preventDefault(){}});await until(()=>release);await ui.context.showSmtpSettings(2);release();await pending;
    assert.equal(ui.get('smtpHost').value,'current-host');assert.equal(ui.get('smtpStatus').textContent,'');assert.equal(status.textContent,'Saving settings…');
    assert.deepEqual(ui.settingsEvents,['busy','idle']);const count=ui.calls.length;
    await form.onsubmit({preventDefault(){}});add();compose();assert.equal(ui.calls.length,count);assert.deepEqual(ui.settingsEvents,['busy','idle']);
});

test('SMTP loading failure is presented only in its supplied panel',async()=>{
    const ui=harness({handler:path=>{if(path==='/outbound/accounts/1/smtp')throw Error('Settings fixture unavailable');}});
    await ui.context.showSmtpSettings(1);
    assert.equal(ui.get('smtpSettingsPanel').children[0].textContent,'Settings unavailable: Settings fixture unavailable');
    assert.equal(ui.get('outboundFeedbackDialog'),undefined);assert.equal(ui.get('smtpHost'),undefined);assert.deepEqual(ui.statuses,[]);
});

test('SMTP local Retry recovers its panel and retained Retry callbacks cannot refetch after replacement or close',async()=>{
    let attempts=0;
    const ui=harness({handler:path=>{if(path==='/outbound/accounts/1/smtp') {if(++attempts===1)throw Error('Temporary fixture failure');return {host:'recovered-smtp.example.test'};}}});
    await ui.context.showSmtpSettings(1);const retry=ui.get('smtpRetry').onclick,panel=ui.get('smtpSettingsPanel');
    assert.equal(ui.get('smtpRetry').textContent,'Retry');await retry();
    assert.equal(ui.get('smtpSettingsPanel'),panel);assert.equal(ui.get('smtpHost').value,'recovered-smtp.example.test');assert.equal(ui.get('smtpRetry'),undefined);
    await retry();assert.equal(attempts,2);assert.deepEqual(ui.settingsEvents,[]);
    const closed=harness({handler:path=>{if(path==='/outbound/accounts/1/smtp')throw Error('Temporary fixture failure');}});
    await closed.context.showSmtpSettings(1);const staleRetry=closed.get('smtpRetry').onclick;closed.context.resetAccountSettings();await staleRetry();
    assert.equal(closed.calls.length,1);assert.equal(closed.get('outboundFeedbackDialog'),undefined);assert.deepEqual(closed.statuses,[]);
});

test('an older empty list snapshot cannot revoke a newly acknowledged composer draft',async()=>{
    let release, lists=0;
    const ui=harness({handler:async(path,opts)=>{
        if(path==='/outbound/drafts') {
            if(opts.method==='POST')return draft();
            if(++lists===1)return {drafts:[]};
            await new Promise(resolve=>release=resolve);return {drafts:[]};
        }
        if(path==='/outbound/drafts/4' && opts.method==='PUT')return draft(2);
    }});
    await ui.context.showOutboundList('drafts');await ui.context.openComposer();
    const refresh=ui.context.showOutboundList('drafts');await until(()=>release);
    await ui.context.flushComposer();release();await refresh;
    assert.equal(ui.run('outboundDraftTargets.has("4")'),true);
    ui.run('outboundComposer.message.subject="Newer text";outboundComposer.dirty=true;');
    await ui.context.flushComposer();assert.equal(ui.run('outboundComposer.revision'),2);
    assert.ok(ui.calls.some(call=>call.path==='/outbound/drafts/4' && call.method==='PUT'));
});

test('late SMTP settings failure after close or logout cannot reopen an error dialog',async()=>{
    for (const close of ['document.getElementById("accountSettingsDialog")._close()', 'resetOutboundSession()']) {
        let reject;
        const ui=harness({handler:async path=>{if(path==='/outbound/accounts/1/smtp')await new Promise((_,fail)=>reject=fail);}});
        const pending=ui.context.showSmtpSettings(1).catch(ui.context.outboundFail);
        await until(()=>reject);ui.run(close);reject(new Error('Late fixture failure'));await pending;
        assert.equal(ui.get('accountSettingsDialog'),undefined);assert.equal(ui.get('smtpDialog'),undefined);assert.equal(ui.get('outboundFeedbackDialog'),undefined);
        assert.deepEqual(ui.statuses,[]);
    }
});

test('late SMTP settings cannot replace a newer account and retained callbacks cannot write after teardown',async()=>{
    let release;
    const ui=harness({handler:async path=>{if(path==='/outbound/accounts/1/smtp'){await new Promise(resolve=>release=resolve);return {host:'oldhost'};}if(path==='/outbound/accounts/2/smtp')return {host:'newhost'};}});
    const first=ui.context.showSmtpSettings(1);await until(()=>release);await ui.context.showSmtpSettings(2);release();await first;assert.equal(ui.get('smtpHost').value,'newhost');
    const callback=ui.get('smtpHost').parentElement.onsubmit,count=ui.calls.length;ui.context.resetOutboundSession();await callback({preventDefault(){}});assert.equal(ui.calls.length,count);
});

test('quoted recipient display names preserve commas and escaped quotes as one mailbox',()=>{
    const ui=harness();
    assert.deepEqual(json(ui.context.parseComposerRecipients('"Doe, Jane" <jane@example.test>, "A \\"quoted\\" name" <second@example.test>')),['"Doe, Jane" <jane@example.test>','"A \\"quoted\\" name" <second@example.test>']);
});

test('selected attachment reading is reserved before Send and close and is included after completion',async()=>{
    let release;
    const ui=harness({grants:['send'],handler:path=>path==='/outbound/submissions'?row():undefined});
    await ui.context.openComposer();ui.get('composerTo').value='recipient@example.test';ui.context.composerChanged();
    const uploading=ui.context.addComposerAttachments([{size:4,name:'fixture.txt',type:'text/plain',arrayBuffer:()=>new Promise(resolve=>release=resolve)}]);
    await until(()=>release);
    let warning=false;ui.listeners.get('beforeunload')({preventDefault(){warning=true;}});assert.equal(warning,true);
    assert.equal(ui.get('composerSend').disabled,true);assert.equal(await ui.context.closeComposer(),false);
    const count=ui.calls.length;await assert.rejects(ui.context.submitComposer(),/selected attachment/);assert.equal(ui.calls.length,count);
    release(new Uint8Array([116,101,115,116]).buffer);await uploading;await ui.context.submitComposer();
    assert.equal(ui.calls.find(call=>call.path==='/outbound/submissions').body.message.attachments[0].data_base64,'dGVzdA==');
});

test('clean saved draft with a pending attachment mutation warns before unload',async()=>{
    let release;
    const ui=harness({handler:async path=>{if(path==='/outbound/drafts/4/attachments/3?revision=1'){await new Promise(resolve=>release=resolve);return draft(2);}}});
    await seeded(ui);ui.run("outboundComposer.attachments=[{id:3,filename:'fixture.txt',size:4}];");
    const pending=ui.context.removeComposerAttachment(0);await until(()=>release);assert.equal(ui.run('outboundComposer.dirty'),false);
    let warned=false;ui.listeners.get('beforeunload')({preventDefault(){warned=true;}});assert.equal(warned,true);
    release();await pending;warned=false;ui.listeners.get('beforeunload')({preventDefault(){warned=true;}});assert.equal(warned,false);
});

test('owner key creation uses typed key administration and preserves selected sender scope',async()=>{
    const ui=harness({handler:(path,opts)=>path==='/keys'?(opts.method==='POST'?{key:'disposable-fixture-key'}:{keys:[]}):undefined});
    ui.run("clientMode='local';");
    for(const id of ['apiKeyFormWrap','apiKeyCreated','apiKeyValue','apiKeyList','apiKeyName','apiKeyAccounts','apiKeyPermRead','apiKeyPermSync','apiKeyPermWrite','vaultTransferButton']){
        const node=ui.context.document.createElement('input');node.id=id;ui.context.document.body.append(node);
    }
    ui.context.showCreateApiKeyForm();ui.get('apiKeyName').value='Fixture sender key';ui.get('apiKeyAccounts').value='1';ui.get('apiKeySenders').value='1:primary';ui.get('apiKeyPerm_draft').checked=true;ui.get('apiKeyPerm_send').checked=true;
    await ui.context.createApiKey();await tick();
    const created=ui.calls.find(call=>call.method==='POST');assert.equal(created.path,'/keys');assert.deepEqual(created.body.permissions,['draft','send']);assert.deepEqual(created.body.sender_ids,['1:primary']);assert.deepEqual(created.body.account_ids,[1]);
});

test('queued work exposes explicit resume and accepted partial/pending filing expose separate controls',async()=>{
    const ui=harness({handler:path=>path==='/outbound/outbox'?{outbox:[row({status:'queued'}),row({id:9,status:'accepted',retryable:false,refused:{'refused@example.test':550},filing_status:'pending'})]}:path==='/outbound/outbox/8/resume'?row():undefined});
    await ui.context.showOutboundList('outbox');const buttons=ui.context.document.body.querySelectorAll('button');
    assert.ok(buttons.find(button=>button.textContent==='Resume explicitly'));
    assert.ok(buttons.find(button=>button.textContent==='Retry refused / safe recipients'));
    assert.ok(buttons.find(button=>button.textContent==='Retry Sent filing only'));
    await ui.context.outboundAction(8,'resume');assert.ok(ui.calls.find(call=>call.path==='/outbound/outbox/8/resume'));
});

test('All accounts Drafts uses the main pane, retains both accounts, and scopes through the shared filter',async()=>{
    const ui=harness({handler:path=>path==='/outbound/drafts'?{drafts:[draft(1,{id:4}),draft(2,{id:5,account_id:2})]}:path==='/outbound/drafts?account_id=2'?{drafts:[draft(2,{id:5,account_id:2})]}:undefined});
    await ui.context.showOutboundList('drafts');
    assert.equal(ui.run('filterAccountId'),null);assert.equal(ui.run('currentOutboundView'),'drafts');
    assert.equal(ui.get('outboundRows').parentElement,ui.get('emailList'));
    assert.equal(ui.get('outboundRows').children.length,2);assert.equal(ui.get('outboundListDialog'),undefined);
    assert.equal(ui.get('outboundListAccount'),undefined);assert.ok(ui.get('mailListControls').classList.contains('hidden'));
    assert.match(ui.get('outboundListSummary').textContent,/All accounts · 2 drafts/);
    await ui.context.handleAccountFilter('2');
    assert.equal(ui.run('filterAccountId'),2);assert.equal(ui.get('outboundRows').children.length,1);
    assert.match(ui.get('outboundListSummary').textContent,/B · 1 drafts/);
    await ui.context.handleAccountFilter('');assert.equal(ui.get('outboundRows').children.length,2);
    assert.equal(ui.calls.filter(call=>call.path==='/query').length,0);
});

test('draft-only and send-only navigation/filter do not request mail data, and read-only preserves imported Drafts',async()=>{
    for (const [grant,kind] of [['draft','drafts'],['send','outbox']]) {
        const ui=harness({grants:[grant],accountScope:[1]});
        ui.run('accounts=[{id:1,name:"Allowed"}];');ui.context.renderFolders([{name:'Drafts',message_count:1,unread_count:0}]);
        assert.match(ui.get('folderList').innerHTML,new RegExp(`data-outbound-view="${kind}"`));
        await ui.context.handleAccountFilter('1');await ui.context.handleAccountFilter('');
        assert.equal(ui.run('currentOutboundView'),kind);assert.equal(ui.run('filterAccountId'),null);
        assert.ok(ui.calls.every(call=>call.path.startsWith('/outbound/')));
        const before=ui.calls.length;await assert.rejects(ui.context.handleAccountFilter('2'),error=>error.status===403);assert.equal(ui.calls.length,before);
    }
    const readOnly=harness({grants:['read']});readOnly.context.renderFolders([{name:'Drafts',message_count:1,unread_count:0}]);
    assert.match(readOnly.get('folderList').innerHTML,/data-folder-name="Drafts"/);assert.doesNotMatch(readOnly.get('folderList').innerHTML,/data-outbound-view=/);
});

test('All Outbox preserves its global filter after actions and cannot refresh over a later navigation',async()=>{
    let release;const ui=harness({handler:path=>path==='/outbound/outbox'?{outbox:[row(),row({id:9,account_id:2})]}:path==='/outbound/outbox/8/resume'?new Promise(resolve=>release=()=>resolve(row())):undefined});
    await ui.context.showOutboundList('outbox');const first=ui.context.outboundAction(8,'resume');await until(()=>release);release();await first;
    assert.equal(ui.run('filterAccountId'),null);assert.equal(ui.get('outboundRows').children.length,2);
    const second=ui.context.outboundAction(8,'resume');await until(()=>release);await ui.context.showOutboundList('drafts');
    const before=ui.calls.length;release();await second;assert.equal(ui.calls.length,before);assert.equal(ui.run('currentOutboundView'),'drafts');
});

test('late mail/outbound requests cannot replace a newer view and Inbox restores mail controls',async()=>{
    let releaseMail,releaseDrafts;const ui=harness({handler:path=>path==='/query'?new Promise(resolve=>releaseMail=()=>resolve({items:[{id:99}],count:1,next_cursor:null})):path==='/outbound/drafts'?new Promise(resolve=>releaseDrafts=()=>resolve({drafts:[draft()]})):undefined});
    const mail=ui.context.loadEmails();await until(()=>releaseMail);
    const drafts=ui.context.showOutboundList('drafts');await until(()=>releaseDrafts);releaseMail();await mail;
    assert.equal(ui.run('emails.length'),0);assert.equal(ui.run('currentOutboundView'),'drafts');
    await ui.context.showOutboundList('outbox');const rows=ui.get('outboundRows');releaseDrafts();await drafts;assert.equal(ui.get('outboundRows'),rows);
    ui.context.loadEmails=async()=>{};await ui.context.selectFolder('INBOX');
    assert.equal(ui.run('currentOutboundView'),null);assert.equal(ui.get('mailListControls').classList.contains('hidden'),false);
    assert.ok(ui.get('outboundListHeader').classList.contains('hidden'));assert.equal(ui.get('folderSidebar').classList.contains('mobile-open'),false);
});

test('All outbound validates every account and sender before rendering any row',async()=>{
    for (const foreign of [draft(1,{id:5,account_id:2}),draft(1,{id:5,sender_id:'foreign'})]) {
        const ui=harness({accountScope:[1],senderScope:['1:primary'],handler:path=>path==='/outbound/drafts'?{drafts:[draft(),foreign]}:undefined});
        await ui.context.showOutboundList('drafts');assert.equal(ui.get('outboundRows').children.length,0);
        assert.match(ui.get('outboundRows').textContent,/Unavailable:/);assert.equal(ui.run('outboundDraftTargets.size'),0);
    }
});

test('zero sender identities show owner setup feedback and delegated owner guidance without a setup write',async()=>{
    for (const owner of [true,false]) {
        const ui=harness({grants:['draft','send'],handler:path=>path.startsWith('/outbound/identities?')?{account_id:1,identities:[],smtp_configured:false}:undefined});
        if(owner)ui.run("clientMode='local';");
        await assert.rejects(ui.context.openComposer(),error=>error.senderSetupRequired);
        const feedback=ui.get('outboundFeedbackDialog');assert.ok(feedback);assert.equal(ui.get('composerOpeningDialog'),undefined);
        const text=feedback.children[0].children.find(node=>node.tagName==='P').textContent;
        assert.match(text,owner?/Set up a sender identity/:/Ask the vault owner/);
        assert.equal(Boolean(ui.get('composerSetupSender')),owner);assert.equal(ui.calls.length,1);
    }
});

test('declining dirty memory-only account navigation keeps the filter, list and actions usable',async()=>{
    const ui=harness({grants:['send'],handler:path=>path==='/outbound/outbox'?{outbox:[row()]}:path==='/outbound/outbox/8/resume'?row():undefined});
    await ui.context.showOutboundList('outbox');const rows=ui.get('outboundRows'),token=ui.run('outboundListToken');
    await ui.context.openComposer();ui.context.confirmAnswer=false;
    await ui.context.showOutboundList('outbox',2);
    assert.equal(ui.run('filterAccountId'),null);assert.equal(ui.get('outboundRows'),rows);assert.equal(ui.run('outboundListToken'),token);
    assert.ok(ui.get('composerDialog'));const before=ui.calls.length;
    await ui.context.showOutboundList('outbox');assert.ok(ui.get('composerDialog'));assert.equal(ui.calls.length,before+1,'Refreshing the current view must not close the dirty composer');
});

test('session teardown prevents late outbound rows from repopulating the shared pane',async()=>{
    let release;const ui=harness({handler:path=>path==='/outbound/drafts'?new Promise(resolve=>release=()=>resolve({drafts:[draft()]})):undefined});
    const pending=ui.context.showOutboundList('drafts');await until(()=>release);
    ui.run('clientLifecycleGeneration++;resetOutboundSession();');ui.get('emailList').replaceChildren();release();await pending;
    assert.equal(ui.run('currentOutboundView'),null);assert.equal(ui.run('outboundDraftTargets.size'),0);assert.equal(ui.get('emailList').children.length,0);
    assert.equal(ui.get('outboundListHeader').classList.contains('hidden'),true);
});

test('nested dialog Escape is consumed before global mailbox shortcuts can close Settings',async()=>{
    const ui=harness();let closed=0,prevented=false,stopped=false;
    const {overlay}=ui.context.createOutboundDialog('accountSettingsDialog','Account settings',()=>{closed++;});
    overlay.onkeydown({key:'Escape',preventDefault(){prevented=true;},stopPropagation(){stopped=true;}});await tick();
    assert.equal(prevented,true);assert.equal(stopped,true);assert.equal(closed,1);
});
