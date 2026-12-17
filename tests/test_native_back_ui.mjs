import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import vm from 'node:vm';

function harness() {
    const layers = [], closed = [];
    const sidebar = {open:false, classList:{contains:() => sidebar.open}};
    const context = vm.createContext({window:{}, Promise, outboundHistoryCleanup:null, currentEmailId:null,
        document:{querySelectorAll:()=>layers, getElementById:id=>id==='folderSidebar'?sidebar:null},
        closeAccountsModal:()=>{closed.push('accounts');layers.pop();}, closeModal:id=>{closed.push(id);layers.pop();},
        closeMobileSidebar:()=>{closed.push('sidebar');sidebar.open=false;}, closeReader:()=>{closed.push('reader');context.currentEmailId=null;},
        outboundFail:error=>closed.push(error.message),
    });
    vm.runInContext(readFileSync(new URL('../ogygia/static/src/js/native-back.js',import.meta.url),'utf8'),context);
    return {context, layers, closed, sidebar, back:()=>context.window.ogygiaHandleNativeBack(), layer:id=>({id,tagName:'DIV',closest:()=>null})};
}

test('Android Back dismisses Accounts, sidebar and reader before reporting root', () => {
    const ui=harness();ui.layers.push(ui.layer('accountsModal'));ui.sidebar.open=true;ui.context.currentEmailId=4;
    assert.equal(ui.back(),true);assert.deepEqual(ui.closed,['accounts']);
    assert.equal(ui.back(),true);assert.equal(ui.back(),true);assert.equal(ui.back(),false);
    assert.deepEqual(ui.closed,['accounts','sidebar','reader']);
});

test('Android Back dismisses an open action menu before closing the reader or reporting root', () => {
    const ui=harness();ui.context.currentEmailId=4;ui.layers.push(ui.layer('moveToMenu'));
    assert.equal(ui.back(),true);assert.deepEqual(ui.closed,['moveToMenu']);assert.equal(ui.context.currentEmailId,4);
    assert.equal(ui.back(),true);ui.layers.push(ui.layer('exportMenu'));
    assert.equal(ui.back(),true);assert.equal(ui.back(),false);
    assert.deepEqual(ui.closed,['moveToMenu','reader','exportMenu']);
});

test('Android Back consumes repeated events while asynchronous draft close runs and retains a refused close',async()=>{
    const ui=harness();let release, calls=0;
    const layer=ui.layer('composerDialog');layer._close=()=>{calls++;return new Promise(resolve=>release=resolve);};ui.layers.push(layer);
    assert.equal(ui.back(),true);assert.equal(ui.back(),true);await new Promise(setImmediate);assert.equal(calls,1);
    assert.equal(ui.back(),true);release(false);await new Promise(setImmediate);
    assert.equal(ui.back(),true);await new Promise(setImmediate);assert.equal(calls,2);
    ui.layers.pop();release(true);await new Promise(setImmediate);assert.equal(ui.back(),false);
});

test('native dialog Back closes through its cleanup hook; history cleanup consumes Back',()=>{
    const ui=harness();const layer=ui.layer('attachmentPreviewDialog');layer.tagName='DIALOG';layer.close=()=>ui.layers.pop();ui.layers.push(layer);
    assert.equal(ui.back(),true);assert.equal(ui.layers.length,0);
    ui.context.outboundHistoryCleanup={};assert.equal(ui.back(),true);ui.context.outboundHistoryCleanup=null;assert.equal(ui.back(),false);
});
