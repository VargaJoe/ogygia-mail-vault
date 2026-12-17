/* Real SQLCipher fixture + local UI branding/remembered-sign-in visual proof.
 * Same fixture-directory / PLAYWRIGHT_MODULE_PATH / OGYGIA_SMOKE_SERVER/UI
 * contract as delegated_client_browser_smoke.cjs. Never use a production vault.
 */
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE_PATH||'playwright');
const dir=path.resolve(process.argv[2]);
const fixture=JSON.parse(fs.readFileSync(path.join(dir,'fixture.json'),'utf8'));
const server=process.env.OGYGIA_SMOKE_SERVER||'http://127.0.0.1:8782';
const ui=process.env.OGYGIA_SMOKE_UI||'http://127.0.0.1:8783';
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
(async()=>{
  const browser=await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL||'msedge',headless:true});
  try {
    const context=await browser.newContext({viewport:{width:420,height:860},locale:'hu-HU'});
    // Only the disposable loopback fixture exposes this reset endpoint.
    assert.equal((await context.request.delete(server+'/fixture/profile')).status(),200);
    const errors=[];
    let loadDelay=0;
    await context.exposeBinding('__loadProfile',async()=>{
      const wait=loadDelay;loadDelay=0;if(wait)await pause(wait);
      const r=await context.request.get(server+'/fixture/profile');assert.equal(r.status(),200);return r.json();
    });
    await context.addInitScript(()=>{
      window.pywebview={api:{load_remote_profile:()=>window.__loadProfile()}};
      window.__formFlashes=0;
      const sample=()=>{
        const form=document.getElementById('lockScreen'),veil=document.getElementById('signInLoading');
        if(form&&veil&&!form.classList.contains('hidden')&&veil.classList.contains('hidden'))window.__formFlashes++;
        requestAnimationFrame(sample);
      };requestAnimationFrame(sample);
    });
    const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));
    await page.setViewportSize({width:320,height:860});
    await page.goto(ui);
    await page.locator('#signInLoading').waitFor({state:'hidden'});
    assert(await page.locator('#lockScreen').isVisible());
    assert.equal(await page.evaluate(()=>navigator.language),'hu-HU');
    assert.equal(await page.locator('html').getAttribute('lang'),'en');
    assert.equal(await page.locator('#trustRemoteDeviceLabel').textContent(),'Remember sign-in on this device');
    assert.match(await page.evaluate(()=>formatDate('2001-01-02T12:00:00Z')),/Jan/);
    assert.equal(await page.locator('#lockScreen').evaluate(e=>e.inert),false);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'Manual login overflows at320');
    await page.setViewportSize({width:420,height:860});
    const icons=await page.locator('link[rel="icon"]').evaluateAll(xs=>xs.map(x=>x.href));
    for(const url of icons){const r=await context.request.get(url);assert.equal(r.status(),200);assert((await r.body()).length>100);}
    for(const img of await page.locator('img[src*="ogygia-lockup"]').all())assert(await img.evaluate(e=>e.complete&&e.naturalWidth>0));
    const lockup=await context.request.get(ui+'/static/brand/ogygia-lockup.svg');assert.equal(lockup.status(),200);
    await page.screenshot({path:path.join(dir,'login-branded.png')});
    await context.request.post(server+'/fixture/profile',{data:{server_url:server,vault_name:fixture.vault,
      credential_kind:'owner',remember_login:true,trust_password:true,password:fixture.password}});
    loadDelay=1200;
    await page.route('**/api/client/bootstrap',async route=>{await pause(900);await route.continue();});
    await page.setViewportSize({width:320,height:860});
    await page.reload();
    await page.locator('#signInLoading').waitFor({state:'visible'});
    await pause(250);
    assert.equal(await page.locator('#lockScreen').evaluate(e=>e.inert),true);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'Remembered loading overflows at320');
    await page.setViewportSize({width:420,height:860});
    await page.screenshot({path:path.join(dir,'remembered-startup.png')});
    await page.locator('#mainApp').waitFor({state:'visible'});
    assert.equal(await page.evaluate(()=>window.__formFlashes),0,'Remembered startup flashed the editable form');
    await page.screenshot({path:path.join(dir,'mailbox-branded.png')});
    for(const width of [320,420,640,768,1024,1280]){
      await page.setViewportSize({width,height:860});
      assert(await page.locator('#appBrand img').evaluate(e=>e.complete&&e.naturalWidth>0));
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'Branding overflows at '+width);
    }
    const vaultLabel=await page.locator('#vaultFileName').textContent();
    await page.locator('#vaultFileName').evaluate(e=>{e.textContent='long-vault-name-'.repeat(12)+'.cbox';});
    for(const width of [320,768,1024,1280]){
      await page.setViewportSize({width,height:860});
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'Long vault name overflows at '+width);
    }
    await page.locator('#vaultFileName').evaluate((e,label)=>{e.textContent=label;},vaultLabel);
    await page.screenshot({path:path.join(dir,'mailbox-desktop-branded.png')});
    await page.setViewportSize({width:420,height:860});
    await page.evaluate(()=>document.body.classList.add('android-client'));
    await page.setViewportSize({width:320,height:860});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,'Android header overflows at320');
    await page.setViewportSize({width:420,height:860});
    await page.screenshot({path:path.join(dir,'mailbox-android-branded.png')});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
    await page.evaluate(()=>document.body.classList.remove('android-client'));
    await page.evaluate(()=>window.ogygiaHandleNativeBackground());
    assert(await page.locator('#signInLoading').isVisible());
    await page.evaluate(()=>window.ogygiaHandleNativeForeground());
    await page.locator('#mainApp').waitFor({state:'visible'});
    assert.equal(await page.evaluate(()=>window.__formFlashes),0,'Foreground flashed the editable form');

    await page.unroute('**/api/client/bootstrap');
    let release,arrived;
    const waiting=new Promise(resolve=>{arrived=resolve;});
    await page.route('**/api/client/unlock',async route=>{
      const response=await route.fetch();arrived();
      await new Promise(resolve=>{release=resolve;});await route.fulfill({response});
    });
    await page.reload();await waiting;
    assert.equal(await page.locator('#signInLoadingMessage').textContent(),'Connecting to your vault…');
    assert.equal(await page.locator('#signInLoadingHint').textContent(),'Signing in with your saved credentials.');
    await page.getByRole('button',{name:'Use another sign-in',exact:true}).click();
    assert(await page.locator('#lockScreen').isVisible());
    assert.equal(await page.locator('#lockScreen').evaluate(e=>e.inert),false);
    release();await pause(500);
    assert(await page.locator('#mainApp').isHidden(),'Cancelled late owner reply entered the mailbox');
    assert.equal(await page.locator('#unlockBtn').isEnabled(),true);
    await page.unroute('**/api/client/unlock');

    await context.request.delete(server+'/fixture/profile');
    await page.goto(ui+'/mobile/');
    await page.locator('#signInLoading').waitFor({state:'hidden'});
    for(const img of await page.locator('img[src*="brand/ogygia-lockup"]').all())assert(await img.evaluate(e=>e.complete&&e.naturalWidth>0));
    const mobileBrand=await context.request.get(ui+'/mobile/brand/ogygia-mark.svg');assert.equal(mobileBrand.status(),200);
    const mobileLockup=await context.request.get(ui+'/mobile/brand/ogygia-lockup.svg');assert.equal(mobileLockup.status(),200);
    await page.screenshot({path:path.join(dir,'packaged-ui-branded.png')});
    assert.deepEqual(errors,[]);
    fs.writeFileSync(path.join(dir,'branding-proof.json'),JSON.stringify({pass:true,
      checks:['HTTP SVG/ICO','web/login/header marks','cold remembered owner startup no form flash',
        'native foreground no form flash','cancel and late owner reply','packaged relative brand URLs',
        'full lockup at 320/420/640/768/1024/1280 and Android header without overflow',
        'English UI and date formatting with hu-HU browser locale'],screenshots:6},null,2));
    console.log('PASS: real SQLCipher HTTP owner sign-in, startup/foreground/cancel UI, web/packaged branding; 0 page errors.');
    await context.close();
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
