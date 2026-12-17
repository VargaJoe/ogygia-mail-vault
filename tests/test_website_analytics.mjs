// Run the shipped consent script behind a synthetic DOM boundary; no network is used.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import vm from 'node:vm';
import {analyticsConfig, analyticsMarkup} from '../website/analytics-config.mjs';
import {CookieJar, consentBrowser} from './helpers/consent-browser.mjs';

const script = await fs.readFile(new URL('../website/analytics.js', import.meta.url), 'utf8');
const consentScript = await fs.readFile(new URL('../website/consent.js', import.meta.url), 'utf8');
const consentKey = 'vj_analytics_consent';
const now = Date.parse('2026-11-26T00:00:00Z');
class BrowserDate extends Date {
  constructor(...args) { super(...(args.length ? args : [now])); }
  static now() { return now; }
}
const denied = {analytics_storage:'denied', ad_storage:'denied', ad_user_data:'denied', ad_personalization:'denied'};
const publicPages = [
  {path:'/', lang:'en', title:'Home'},
  {path:'/', lang:'hu', title:'Home'},
  {path:'/privacy', lang:'en', title:'Privacy'},
  {path:'/privacy', lang:'hu', title:'Privacy'},
];
const environment = {
  GA4_STREAM_CONFIGURED:'true', GA4_MEASUREMENT_ID:'G-SYNTHETIC01', GA4_APP_NAME:'ogygia',
  GA4_LINKER_DOMAINS:'ogygia.vargajoe.eu, ogygia.vargajoe.hu, peer.example.test',
  GA4_APP_HOSTS_JSON:JSON.stringify({'ogygia.vargajoe.eu':'ogygia',
    'ogygia.vargajoe.hu':'ogygia'}),
  OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify(publicPages),
};
const config = analyticsConfig(environment);
assert.ok(config, 'A complete synthetic stream configuration must enable approved pages');
assert.equal(analyticsConfig({}), null, 'No source-code deployment identity may enable analytics');
for (const key of Object.keys(environment)) {
  const incomplete = {...environment};
  delete incomplete[key];
  assert.equal(analyticsConfig(incomplete), null, `Missing ${key} must fail closed`);
  assert.equal(analyticsConfig({...environment, [key]:''}), null, `Empty ${key} must fail closed`);
  assert.equal(analyticsConfig({...environment, [key]:null}), null, `Non-string ${key} must fail closed`);
}
const invalidEnvironment = [
  ['GA4_STREAM_CONFIGURED','TRUE'], ['GA4_STREAM_CONFIGURED','false'], ['GA4_STREAM_CONFIGURED','1'],
  ['GA4_MEASUREMENT_ID','G-abc123'], ['GA4_MEASUREMENT_ID','G-A'], ['GA4_MEASUREMENT_ID','G-' + 'A'.repeat(21)],
  ['GA4_MEASUREMENT_ID','G-ABC123" onload="bad'], ['GA4_APP_NAME','Invalid Name'],
  ['GA4_APP_NAME','x'.repeat(41)], ['GA4_APP_NAME','other-app'], ['GA4_LINKER_DOMAINS','https://ogygia.vargajoe.eu'],
  ['GA4_LINKER_DOMAINS','ogygia.vargajoe.eu:443'], ['GA4_LINKER_DOMAINS','*.example.test'],
  ['GA4_LINKER_DOMAINS','ogygia.vargajoe.eu,'], ['GA4_LINKER_DOMAINS','-bad.example.test'],
  ['GA4_LINKER_DOMAINS',Array.from({length:11}, (_, n) => `host${n}.example.test`).join(',')],
  ['GA4_APP_HOSTS_JSON','bad JSON'], ['GA4_APP_HOSTS_JSON','null'], ['GA4_APP_HOSTS_JSON','[]'],
  ['GA4_APP_HOSTS_JSON','{}'], ['GA4_APP_HOSTS_JSON',JSON.stringify({'ogygia.vargajoe.eu':'other-app'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify({'Ogygia.vargajoe.eu':'ogygia', 'ogygia.vargajoe.hu':'ogygia'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify({'ogygia.vargajoe.eu':'not an app'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify({'ogygia.vargajoe.eu':'ogygia', 'ogygia.vargajoe.hu':'other-app'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify({'ogygia.vargajoe.eu':'ogygia', 'other.example.test':'ogygia'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify({...JSON.parse(environment.GA4_APP_HOSTS_JSON), 'extra.example.test':'ogygia'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify({'ogygia.vargajoe.eu:443':'ogygia', 'ogygia.vargajoe.hu':'ogygia'})],
  ['GA4_APP_HOSTS_JSON',JSON.stringify(Object.fromEntries(Array.from({length:41}, (_, n) =>
    [`host${n}.example.test`, 'ogygia'])))],
  ['OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON','bad JSON'], ['OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON','null'],
  ['OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON','{}'], ['OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON','[]'],
];
for (const [key, value] of invalidEnvironment) {
  assert.equal(analyticsConfig({...environment, [key]:value}), null, `Invalid ${key}: ${value}`);
}
for (const change of [{path:'/private'}, {path:'/downloads/test.apk'}, {path:'/privacy.html'}, {path:'/en/'}, {path:'/hu/'},
  {path:'/' + '?token=secret'}, {lang:'de'}, {lang:'EN'}, {title:'Privacy'},
  {title:''}, {title:'  '}, {title:'x'.repeat(81)}, {title:'<script>'}, {title:'Private\nvalue'},
  {title:'Control\u007fvalue'}]) {
  const pages = [{...publicPages[0], ...change}];
  assert.equal(analyticsConfig({...environment, OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify(pages)}), null,
    `Invalid public page: ${JSON.stringify(change)}`);
}
for (const pages of [[null], [publicPages[0], publicPages[0]], Array(5).fill(publicPages[0]),
  [{...publicPages[2], title:'Home'}]]) {
  assert.equal(analyticsConfig({...environment, OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify(pages)}), null);
}
assert.deepEqual(analyticsConfig({...environment, GA4_LINKER_DOMAINS:' OGYGIA.VARGAJOE.EU, ogygia.vargajoe.eu ',
  GA4_STREAM_CONFIGURED:' true '}).linkerDomains, ['ogygia.vargajoe.eu']);
const withExtraPageField = analyticsConfig({...environment,
  OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify([{...publicPages[0], privateValue:'must be omitted', sourcePage:'must be omitted'}])});
assert.deepEqual(withExtraPageField.pages, [publicPages[0]], 'Only approved public page fields enter browser configuration');
const allPages = ['/', '/privacy'].flatMap(path => ['en','hu'].map(lang =>
  ({path,lang,title:path === '/' ? 'Home' : 'Privacy'})));
assert.equal(analyticsConfig({...environment,
  OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify(allPages)}).pages.length, 4);

for (const [path, language] of [['/private','en'], ['/','de'], ['/privacy.html','hu'], ['index.html','en'], ['/en/','en'], ['/hu/','hu']]) {
  assert.deepEqual(analyticsMarkup(config, path, language), {head:'', banner:'', preferences:''});
}
assert.deepEqual(analyticsMarkup(null, '/', 'en'), {head:'', banner:'', preferences:''});
for (const {path, lang:language, title} of publicPages) {
  const markup = analyticsMarkup(config, path, language);
  assert.match(markup.head, /src="analytics\.js"/);
  assert.match(markup.head, /href="analytics\.css"/);
  assert.equal((markup.head.match(/<script\b/g) ?? []).length, 2);
  assert.ok(markup.head.indexOf('consent.js') < markup.head.indexOf('analytics.js'));
  assert.ok(markup.banner.includes(language === 'en' ? 'Your choice applies to all VargaJoe sites.' : 'A beállításod a vargajoe oldalakra vonatkozik.'));
  assert.doesNotMatch(markup.head, /googletagmanager/);
  assert.match(markup.banner, / hidden>/);
  assert.match(markup.banner, /data-consent="granted"/);
  assert.match(markup.banner, /data-consent="denied"/);
  assert.match(markup.banner, language === 'en' ? />Accept</ : />Elfogadom</);
  assert.match(markup.banner, language === 'en' ? />Decline</ : />Elutasítom</);
  assert.match(markup.banner, new RegExp(`lang="${language}"`));
  const browserConfig = JSON.parse(markup.head.match(/data-config="([^"]*)"/)[1]
    .replaceAll('&quot;', '"').replaceAll('&amp;', '&'));
  assert.deepEqual(browserConfig, {measurementId:config.measurementId, appName:'ogygia',
    linkerDomains:config.linkerDomains, appHosts:config.appHosts, page:{path, lang:language, title}});
}
const basedMarkup = analyticsMarkup(config, '/', 'en', '/test-base/');
assert.match(basedMarkup.head, /src="\/test-base\/analytics\.js"/);
assert.match(basedMarkup.head, /href="\/test-base\/analytics\.css"/);
// Exercise the serializer's HTML defense independently of configuration validation.
const serializationConfig = structuredClone(config);
serializationConfig.pages[0].title = 'Synthetic "title" & <tag>';
const markup = analyticsMarkup(serializationConfig, '/', 'en');
const serialized = /data-config="([^"]*)"/.exec(markup.head)?.[1];
assert.ok(serialized);
assert.doesNotMatch(serialized, /[<>\"]/);
assert.match(serialized, /&quot;/);
assert.match(serialized, /&amp;/);
assert.match(serialized, /&lt;tag&gt;/);
const decoded = serialized.replaceAll('&quot;', '"').replaceAll('&lt;', '<').replaceAll('&gt;', '>').replaceAll('&amp;', '&');
assert.equal(JSON.parse(decoded).page.title, serializationConfig.pages[0].title);

class Element {
  constructor(tagName, attributes = {}, parentElement = null) {
    this.tagName = tagName.toUpperCase();
    this.attributes = new Map(Object.entries(attributes));
    this.parentElement = parentElement;
    this.dataset = Object.fromEntries(Object.entries(attributes).filter(([name]) => name.startsWith('data-'))
      .map(([name, value]) => [name.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()), value]));
  }
  get href() { return this.getAttribute('href'); }
  set href(value) { this.attributes.set('href', String(value)); }
  hasAttribute(name) { return this.attributes.has(name); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  closest(selector) {
    assert.equal(selector, 'a[href]');
    for (let candidate = this; candidate; candidate = candidate.parentElement) {
      if (candidate.tagName === 'A' && candidate.hasAttribute('href')) return candidate;
    }
    return null;
  }
}
function anchor(href, attributes = {}) {
  return new Element('a', {...(href === undefined ? {} : {href}), ...attributes});
}

function browser(options = {}) {
  const windowListeners = new Map(), documentListeners = new Map(), appended = [], writes = [];
  const jar = options.jar ?? new CookieJar();
  jar.blocked = !!options.cookiesBlocked;
  const values = new Map(options.stored === undefined ? [] : [[consentKey, options.stored]]);
  function control(attributes = {}) {
    const listeners = [];
    return {
      addEventListener(type, callback) { listeners.push([type, callback]); },
      activate(type, event) {
        for (const [name, callback] of listeners) if (name === type) callback(event);
      },
      setAttribute(name, value) { attributes[name] = value; },
      getAttribute(name) { return attributes[name]; },
      focus() { document.activeElement = this; },
      get listenerCount() { return listeners.length; },
    };
  }
  const buttons = {granted:control({'aria-pressed':'false'}), denied:control({'aria-pressed':'false'})};
  const preferences = Object.assign(control({'aria-expanded':'false'}), {hidden:true});
  const heading = control();
  const banner = Object.assign(control(), {hidden:true, contains(element) {
    return element === heading || Object.values(buttons).includes(element);
  }, querySelector(selector) {
    const choice = /^\[data-consent="(granted|denied)"\]$/.exec(selector)?.[1];
    assert.ok(choice, `Unexpected consent selector: ${selector}`);
    return buttons[choice];
  }});
  const activeConfig = options.config ?? structuredClone(config);
  const document = {
    get cookie() { return jar.read(location, now); },
    set cookie(value) { jar.write(value, location, now); },
    currentScript:options.missingScript ? null : {dataset:{config:options.rawConfig ?? JSON.stringify({...activeConfig, page:activeConfig.pages[0]})}},
    documentElement:{lang:options.language ?? 'en'}, title:'Private live title, never measured',
    referrer:options.referrer ?? 'https://referrer.example.test/private/path?email=secret#private',
    getElementById(id) {
      return {'analytics-consent':options.missingBanner ? null : banner,
        'analytics-consent-title':heading, 'analytics-preferences':preferences}[id];
    },
    createElement(name) { assert.equal(name, 'script'); return {}; },
    head:{append(tag) { appended.push({tag, commandsAtAppend:window.dataLayer.length, pageUrlAtAppend:location.href}); }},
    addEventListener(name, callback) {
      const callbacks = documentListeners.get(name) ?? [];
      callbacks.push(callback); documentListeners.set(name, callbacks);
    },
  };
  const window = {setInterval() { return 1; }, addEventListener(name, callback) {
    const callbacks = windowListeners.get(name) ?? [];
    callbacks.push(callback); windowListeners.set(name, callbacks);
  }};
  const localStorage = {
    getItem(key) {
      if (options.storageReadThrows) throw new Error('Synthetic unavailable storage');
      return values.get(key) ?? null;
    },
    setItem(key, value) {
      if (options.storageWriteThrows) throw new Error('Synthetic unavailable storage');
      if (key !== 'vj-consent-migrated-v1') writes.push([key, value]);
      values.set(key, value);
    },
    removeItem(key) { values.delete(key); },
  };
  const location = new URL(options.url ?? 'https://ogygia.vargajoe.eu/?email=secret&lang=hu#private');
  const historyCalls = [];
  const history = {state:options.historyState ?? {route:'synthetic', nested:{preserve:true}}, replaceState(state, title, url) {
    const destination = new URL(url, location.href);
    assert.equal(destination.origin, location.origin, 'History replacement must remain on the current origin');
    historyCalls.push({state,title,url:destination.href, commandsBeforeReplace:window.dataLayer?.length ?? 0});
    this.state = state;
    location.href = destination.href;
  }};
  const context = vm.createContext({document, window, localStorage, location, history, URL, Element, Date:BrowserDate});
  vm.runInContext(consentScript, context, {filename:'consent.js'});
  function run() { vm.runInContext(script, context, {filename:'analytics.js'}); }
  run();
  return {window, banner, buttons, preferences, heading, appended, writes, run, location, history, historyCalls, jar, values,
    commands:() => Array.from(window.dataLayer ?? [], args => JSON.parse(JSON.stringify(Array.from(args)))),
    click(choice) { buttons[choice].focus(); buttons[choice].activate('click'); },
    openPreferences() {
      let prevented = false;
      preferences.activate('click', {preventDefault() { prevented = true; }});
      assert.ok(prevented, 'Opening preferences must not navigate');
    },
    focused:() => document.activeElement,
    storage(newValue, key = consentKey) {
      if (key !== consentKey && key !== null) return;
      if (newValue === 'granted' || newValue === 'denied') window.VJConsent.set(newValue);
      else { jar.entries = jar.entries.filter(cookie => !cookie.name.startsWith('vj-consent')); window.VJConsent.get(); }
    },
    dispatch(target, type = 'click', button = 0) {
      for (const callback of documentListeners.get(type) ?? []) callback({target, type, button});
    },
    listenerCount:() => [...Object.values(buttons), preferences, banner].reduce((count, item) => count + item.listenerCount, 0) +
      [...windowListeners.values(), ...documentListeners.values()].reduce((count, list) => count + list.length, 0),
  };
}
const pageViews = test => test.commands().filter(command => command[0] === 'event' && command[1] === 'page_view');
function assertDeniedDefault(test) {
  assert.deepEqual(test.commands()[0], ['consent', 'default', denied]);
}
function assertAdDenied(test) {
  for (const command of test.commands().filter(command => command[0] === 'consent')) {
    for (const key of ['ad_storage','ad_user_data','ad_personalization']) assert.equal(command[2][key], 'denied');
  }
}
function assertOneGrant(test, {path = '/', title = publicPages[0].title, referrer = 'https://referrer.example.test/',
  origin = 'https://ogygia.vargajoe.eu', language = 'en'} = {}) {
  assertDeniedDefault(test);
  assertAdDenied(test);
  const commands = test.commands();
  const guard = commands.findIndex(command => command[0] === 'set' && command[1]?.send_page_view === false);
  const js = commands.findIndex(command => command[0] === 'js');
  const setup = commands.findIndex(command => command[0] === 'config');
  const view = commands.findIndex(command => command[0] === 'event' && command[1] === 'page_view');
  assert.ok(guard > 0 && guard < js && js < setup && setup < view,
    'Global automatic-view suppression must precede js/config and the single explicit page_view');
  assert.equal(commands.filter(command => command[0] === 'js').length, 1);
  assert.equal(commands.filter(command => command[0] === 'config').length, 1);
  assert.deepEqual(commands[1], ['consent', 'update', {...denied, analytics_storage:'granted'}]);
  assert.deepEqual(commands.find(command => command[0] === 'set' && command[1] === 'ads_data_redaction'),
    ['set','ads_data_redaction',true]);
  assert.deepEqual(commands.find(command => command[0] === 'set' && command[1] === 'url_passthrough'),
    ['set','url_passthrough',false]);
  assert.deepEqual(commands.find(command => command[0] === 'set' && command[1] === 'linker'),
    ['set','linker',{domains:config.linkerDomains, accept_incoming:true, decorate_forms:false}]);
  const page = {page_location:origin + path, page_title:title, page_referrer:referrer,
    app_name:config.appName, lang:language};
  assert.deepEqual(commands[setup], ['config',config.measurementId,{...page, send_page_view:false,
    allow_google_signals:false, allow_ad_personalization_signals:false}]);
  assert.deepEqual(pageViews(test), [['event','page_view',{send_to:config.measurementId, ...page}]]);
  assert.equal(test.appended.length, 1);
  assert.equal(test.appended[0].tag.async, true);
  assert.equal(test.appended[0].tag.referrerPolicy, 'no-referrer');
  assert.equal(test.appended[0].tag.src, 'https://www.googletagmanager.com/gtag/js?id=G-SYNTHETIC01');
  assert.ok(test.appended[0].commandsAtAppend > view, 'Queue the explicit page_view before loading Google');
  assert.equal(test.banner.hidden, true);
  assert.equal(test.window['ga-disable-' + config.measurementId], false);
}

const pending = browser();
assertDeniedDefault(pending);
assert.equal(pending.banner.hidden, false);
assert.equal(pending.appended.length, 0, 'No Google tag may load before a consent choice');
assert.equal(pending.commands().length, 1);
pending.click('denied');
assert.equal(pending.window.VJConsent.get(), 'denied');
assert.equal(pending.banner.hidden, true);
assert.equal(pending.appended.length, 0);
assert.equal(pageViews(pending).length, 0);
assert.equal(pending.window['ga-disable-' + config.measurementId], true);
assert.deepEqual(pending.commands(), [['consent','default',denied]]);

const persistedDenial = browser({stored:'denied'});
assertDeniedDefault(persistedDenial);
assert.equal(persistedDenial.banner.hidden, true);
assert.equal(persistedDenial.appended.length, 0, 'Persisted denial must not contact Google');
assert.equal(persistedDenial.commands().length, 1);
assert.equal(persistedDenial.window['ga-disable-' + config.measurementId], true);
for (const stored of ['unknown', '', '{"analytics_storage":"granted"}']) {
  const invalid = browser({stored});
  assert.equal(invalid.banner.hidden, false);
  assert.equal(invalid.appended.length, 0, 'Unknown stored values must ask again');
}

const accepted = browser();
accepted.click('granted');
assertOneGrant(accepted);
assert.equal(accepted.window.VJConsent.get(), 'granted');
const beforeDuplicate = accepted.commands(), listenerCount = accepted.listenerCount();
accepted.run();
accepted.click('granted');
assert.deepEqual(accepted.commands(), beforeDuplicate, 'Duplicate script init and repeated Accept must not send again');
assert.equal(accepted.listenerCount(), listenerCount);
assert.equal(accepted.appended.length, 1);
const storedGrant = browser({stored:'granted'});
assertOneGrant(storedGrant);
assert.deepEqual(storedGrant.writes, [], 'Restoring consent does not rewrite storage');
const hungarianConfig = structuredClone(config);
hungarianConfig.pages = [publicPages[1]];
assertOneGrant(browser({stored:'granted', config:hungarianConfig, language:'hu',
  url:'https://ogygia.vargajoe.hu/?lang=en#private'}),
{origin:'https://ogygia.vargajoe.hu', language:'hu', title:publicPages[1].title});

for (const [landingHost, sourceHost, language, landingConfig, title] of [
  ['ogygia.vargajoe.eu', 'ogygia.vargajoe.hu', 'en', config, publicPages[0].title],
  ['ogygia.vargajoe.hu', 'ogygia.vargajoe.eu', 'hu', hungarianConfig, publicPages[1].title],
]) {
  const url = `https://${landingHost}/?vj_consent=granted&_gl=1%7Etest&source=example#downloads`;
  for (const stored of [undefined, 'denied', 'granted']) {
    const transferred = browser({url, stored, referrer:`https://${sourceHost}/`, language, config:landingConfig});
    if (stored === 'granted') assertOneGrant(transferred, {origin:`https://${landingHost}`, referrer:`https://${sourceHost}/`, language, title});
    else assert.equal(transferred.appended.length, 0, 'A cross-TLD URL grant cannot enable analytics or override denial');
    assert.equal(transferred.window.VJConsent.get(), stored ?? null);
    assert.deepEqual(transferred.writes, []);
    assert.deepEqual(transferred.historyCalls, [{state:transferred.history.state, title:'',
      url:`https://${landingHost}/?_gl=1%7Etest&source=example#downloads`, commandsBeforeReplace:0}]);
    if (stored === 'granted') assert.equal(transferred.appended[0].pageUrlAtAppend, transferred.location.href);
  }
}
const transferUrl = 'https://ogygia.vargajoe.eu/?vj_consent=granted&_gl=1%7Etest#downloads';
for (const referrer of ['', 'invalid URL', 'https://external.example.test/', 'https://peer.example.test/',
  'https://ogygia.vargajoe.eu/', 'http://ogygia.vargajoe.hu/', 'https://ogygia.vargajoe.hu:8443/',
  'https://ogygia.vargajoe.hu.external.example.test/', 'https://ogygia.vargajoe.hu@external.example.test/']) {
  const rejected = browser({url:transferUrl, referrer});
  assert.equal(rejected.banner.hidden, false);
  assert.equal(rejected.appended.length, 0);
  assert.deepEqual(rejected.writes, []);
  assert.equal(rejected.location.href, 'https://ogygia.vargajoe.eu/?_gl=1%7Etest#downloads');
}
for (const query of ['vj_consent=denied', 'vj_consent=granted&vj_consent=granted']) {
  const rejected = browser({url:`https://ogygia.vargajoe.eu/?${query}`, referrer:'https://ogygia.vargajoe.hu/'});
  assert.equal(rejected.banner.hidden, false);
  assert.equal(rejected.appended.length, 0);
  assert.equal(rejected.location.search, '');
}
const declinedExternal = browser({stored:'denied', url:transferUrl, referrer:'https://external.example.test/'});
assert.equal(declinedExternal.appended.length, 0);
assert.deepEqual(declinedExternal.writes, []);
assert.equal(declinedExternal.location.searchParams.has('vj_consent'), false);
const grantedRejectsDenialTransfer = browser({stored:'granted',
  url:'https://ogygia.vargajoe.eu/?vj_consent=denied', referrer:'https://ogygia.vargajoe.hu/'});
assertOneGrant(grantedRejectsDenialTransfer, {referrer:'https://ogygia.vargajoe.hu/'});
assert.deepEqual(grantedRejectsDenialTransfer.writes, []);
const blockedTransfer = browser({url:transferUrl, referrer:'https://ogygia.vargajoe.hu/',
  storageReadThrows:true, storageWriteThrows:true});
assert.equal(blockedTransfer.appended.length, 0);
assert.deepEqual(blockedTransfer.writes, []);

for (const url of ['https://ogygia.vargajoe.eu/index.html?token=secret#private',
  'https://ogygia.vargajoe.eu:443/?token=secret#private',
  'https://ogygia.vargajoe.eu/?gclid=secret&_gl=secret#private']) {
  assertOneGrant(browser({stored:'granted',url}));
}
const privacyConfig = structuredClone(config);
privacyConfig.pages = [publicPages[2]];
for (const path of ['/privacy', '/privacy.html']) {
  assertOneGrant(browser({stored:'granted', config:privacyConfig,
    url:'https://ogygia.vargajoe.eu' + path + '?token=secret#private'}),
  {path:'/privacy',title:publicPages[2].title});
}
const huPrivacyConfig = structuredClone(config);
huPrivacyConfig.pages = [publicPages[3]];
assertOneGrant(browser({stored:'granted', config:huPrivacyConfig, language:'hu',
  url:'https://ogygia.vargajoe.hu/privacy.html?token=secret#private'}),
{path:'/privacy', title:'Privacy', origin:'https://ogygia.vargajoe.hu', language:'hu'});
for (const [referrer, expected] of [['', ''], ['invalid URL', ''], ['file:///private/path', ''],
  ['data:text/plain,private', ''], ['https://referrer.example.test:8443/path?q=private#secret', 'https://referrer.example.test:8443/'],
  ['http://referrer.example.test/path?q=private', 'http://referrer.example.test/'],
  ['https://private:secret@referrer.example.test/path', 'https://referrer.example.test/']]) {
  assertOneGrant(browser({stored:'granted', referrer}), {referrer:expected});
}

for (const options of [
  {url:'https://unknown.example.test/'}, {url:'https://peer.example.test/'},
  {url:'http://ogygia.vargajoe.eu/'}, {url:'https://ogygia.vargajoe.eu:8443/'}, {url:'https://ogygia.vargajoe.eu/private'},
  {url:'https://ogygia.vargajoe.eu/privacy.html'}, {url:'https://ogygia.vargajoe.eu/hu/'}, {url:'https://ogygia.vargajoe.eu/en/'},
  {language:'hu'}, {language:'de'}, {missingBanner:true}, {missingScript:true}, {rawConfig:'invalid JSON'},
]) {
  const excluded = browser({...options, stored:'granted'});
  assert.equal(excluded.preferences.hidden, true, 'Excluded pages must not show the footer control');
  assert.equal(excluded.appended.length, 0, `Excluded document: ${JSON.stringify(options)}`);
  assert.deepEqual(excluded.commands(), []);
  assert.equal(excluded.window.OgygiaAnalytics, undefined);
  assert.equal(excluded.listenerCount(), 0);
}

const unavailable = browser({stored:'granted', storageReadThrows:true, storageWriteThrows:true});
assertDeniedDefault(unavailable);
assert.equal(unavailable.banner.hidden, false);
assert.equal(unavailable.appended.length, 0, 'Unreadable storage must ask before enabling analytics');
unavailable.click('granted');
assertOneGrant(unavailable);
assert.deepEqual(unavailable.writes, []);
const unavailableDenial = browser({storageReadThrows:true, storageWriteThrows:true});
unavailableDenial.click('denied');
assert.equal(unavailableDenial.banner.hidden, true);
assert.equal(unavailableDenial.appended.length, 0);

const synchronized = browser();
synchronized.storage('granted', 'unrelated-storage-key');
assert.equal(synchronized.appended.length, 0);
assert.equal(synchronized.banner.hidden, false);
synchronized.storage('granted');
assertOneGrant(synchronized);
assert.deepEqual(synchronized.writes, [], 'A storage notification must not write back or cause a loop');
synchronized.storage('granted');
assert.equal(pageViews(synchronized).length, 1);
synchronized.storage('denied');
assert.equal(synchronized.window['ga-disable-' + config.measurementId], true);
assert.deepEqual(synchronized.commands().at(-1), ['consent','update',denied]);
assert.equal(synchronized.banner.hidden, true);
synchronized.storage(null, null);
assert.equal(synchronized.banner.hidden, false, 'Cleared shared storage must reopen consent');
synchronized.storage('granted');
assert.equal(synchronized.window['ga-disable-' + config.measurementId], false);
assert.equal(pageViews(synchronized).length, 1, 'Restoring consent on one document must not duplicate its page_view');
assert.equal(synchronized.appended.length, 1);
assertAdDenied(synchronized);
synchronized.click('denied');
assert.equal(synchronized.window.VJConsent.get(), 'denied');
assert.deepEqual(synchronized.commands().at(-1), ['consent','update',denied]);
assert.equal(synchronized.window['ga-disable-' + config.measurementId], true);
const revoked = browser({stored:'granted'});
revoked.storage('unknown');
assert.equal(revoked.window['ga-disable-' + config.measurementId], true);
assert.equal(revoked.banner.hidden, false);
assert.deepEqual(revoked.commands().at(-1), ['consent','update',denied]);

const engagementEvents = test => test.commands().filter(command => command[0] === 'event' && command[1] !== 'page_view');
const consentingSwitch = browser({stored:'granted'});
const languageLink = anchor('https://ogygia.vargajoe.hu/?_gl=fresh&source=example#downloads', {'data-language':'hu'});
consentingSwitch.dispatch(languageLink, 'auxclick', 2);
assert.equal(new URL(languageLink.href).searchParams.has('vj_consent'), false);
consentingSwitch.dispatch(languageLink, 'auxclick', 1);
assert.equal(languageLink.href, 'https://ogygia.vargajoe.hu/?_gl=fresh&source=example#downloads');
assert.deepEqual(engagementEvents(consentingSwitch), []);
consentingSwitch.storage('denied');
consentingSwitch.dispatch(languageLink);
assert.equal(languageLink.href, 'https://ogygia.vargajoe.hu/?_gl=fresh&source=example#downloads');
for (const stored of [undefined, 'denied']) {
  const nonconsentingSwitch = browser({stored});
  const staleLink = anchor('https://ogygia.vargajoe.hu/?vj_consent=granted', {'data-language':'hu'});
  nonconsentingSwitch.dispatch(staleLink);
  assert.equal(new URL(staleLink.href).searchParams.has('vj_consent'), false);
  assert.deepEqual(engagementEvents(nonconsentingSwitch), []);
}
const activatedSwitch = browser();
const activatedLink = anchor('https://ogygia.vargajoe.hu:443/?_gl=preserved&vj_consent=denied#privacy', {'data-language':''});
activatedSwitch.dispatch(activatedLink);
assert.equal(new URL(activatedLink.href).searchParams.has('vj_consent'), false);
activatedSwitch.click('granted');
activatedSwitch.dispatch(activatedLink);
assert.equal(activatedLink.href, 'https://ogygia.vargajoe.hu/?_gl=preserved#privacy');
activatedSwitch.storage(null, null);
activatedSwitch.dispatch(activatedLink, 'auxclick', 1);
assert.equal(activatedLink.href, 'https://ogygia.vargajoe.hu/?_gl=preserved#privacy');
assert.deepEqual(engagementEvents(activatedSwitch), []);
for (const destination of ['https://ogygia.vargajoe.eu/', 'https://outside.example.test/',
  'https://peer.example.test/', 'http://ogygia.vargajoe.hu/', 'https://ogygia.vargajoe.hu:8443/',
  'https://username:private@ogygia.vargajoe.hu/']) {
  const ineligibleLink = anchor(destination, {'data-language':'hu'});
  browser({stored:'granted'}).dispatch(ineligibleLink);
  assert.equal(new URL(ineligibleLink.href).searchParams.has('vj_consent'), false);
}
const metadata = {send_to:config.measurementId, app_name:config.appName, lang:'en'};
const privateDestination = 'https://downloads.example.test/private/path?email=private-email&_gl=private-linker#private-key';
const privateDownload = anchor(privateDestination, {'data-download':'', 'data-platform':'windows-x64', 'data-version':'1.2.3-test.1'});
for (const consentState of [undefined, 'denied']) {
  const unconsented = browser({stored:consentState});
  unconsented.dispatch(privateDownload);
  unconsented.dispatch(privateDownload, 'auxclick', 1);
  assert.deepEqual(engagementEvents(unconsented), [], 'Consent is required for click and middle-click measurement');
  assert.equal(unconsented.appended.length, 0);
}
const beforeChoice = browser();
beforeChoice.click('denied');
beforeChoice.dispatch(privateDownload);
assert.deepEqual(engagementEvents(beforeChoice), []);

const clicks = browser({stored:'granted'});
let expectedClicks = 0;
function assertEngagement(target, eventName, parameters, type = 'click', button = 0) {
  clicks.dispatch(target, type, button);
  const events = engagementEvents(clicks);
  assert.equal(events.length, ++expectedClicks, 'Each eligible activation emits exactly one event');
  assert.deepEqual(events.at(-1), ['event',eventName,{...metadata,...parameters}]);
}
for (const platform of ['windows-x64','deployment']) {
  // These anchors and their child icons are created after analytics initialization.
  const lateAnchor = anchor(privateDestination, {'data-download':'', 'data-platform':platform,
    'data-version':'1.2.3-test.1', 'data-source-page':'private source', title:'private label'});
  assertEngagement(new Element('span', {}, lateAnchor), 'download_click',
    {link_host:'downloads.example.test', platform, version:'1.2.3-test.1'});
}
const releaseBase = 'https://github.com/VargaJoe/ogygia-mail-vault/releases/download/v0.2.0-alpha.4/';
assertEngagement(anchor(releaseBase + 'Ogygia-0.2.0-alpha.4-deployment.zip',
  {'data-download':'', 'data-platform':'deployment', 'data-version':'0.2.0-alpha.4'}),
  'download_click', {link_host:'github.com', platform:'deployment', version:'0.2.0-alpha.4'});
assertEngagement(anchor(releaseBase + 'SHA256SUMS', {'data-download':''}),
  'download_click', {link_host:'github.com'});
assertEngagement(anchor('/compliance/Synthetic-dependency-materials.zip?key=private-token#private-hash',
  {'data-download':''}), 'download_click', {link_host:'ogygia.vargajoe.eu'});
for (const platform of ['dependency-materials','linux-x64','android-arm64','windows-installer','', 'PRIVATE TOKEN']) {
  assertEngagement(anchor(privateDestination, {'data-download':'', 'data-platform':platform, 'data-version':'1.2.3'}),
    'download_click', {link_host:'downloads.example.test'});
}
for (const version of ['1.2.3?email=private-email', '1.2.3#private-key', 'private-email@example.test',
  'https://private.example.test/1.2.3', '', '1.2', 'v1.2.3', '1.2.3/private', '1.2.3\n', '1.2.3-' + 'x'.repeat(75)]) {
  assertEngagement(anchor(privateDestination, {'data-download':'', 'data-platform':'windows-x64', 'data-version':version}),
    'download_click', {link_host:'downloads.example.test', platform:'windows-x64'});
}
assertEngagement(anchor('https://private:secret@outside.example.test/private/path?email=private-email#private-key',
  {'data-platform':'windows-x64', 'data-version':'private-version'}), 'outbound_click', {link_host:'outside.example.test'});
assertEngagement(anchor('https://peer.example.test/private/path?token=private-token#private-key'),
  'outbound_click', {link_host:'peer.example.test'});
assertEngagement(anchor('http://outside.example.test/private/path?key=private-token'),
  'outbound_click', {link_host:'outside.example.test'});
assertEngagement(anchor('//outside.example.test/private/path#private-key'),
  'outbound_click', {link_host:'outside.example.test'});
for (const host of ['github.com', 'sub.github.com', 'github.com.evil.example.test']) {
  assertEngagement(anchor(`https://${host}/file/private-id#private-key`), 'outbound_click', {link_host:host});
}
assertEngagement(privateDownload, 'download_click', {link_host:'downloads.example.test', platform:'windows-x64', version:'1.2.3-test.1'},
  'auxclick', 1);
assertEngagement(anchor('https://outside.example.test/private/path#private-key'), 'outbound_click',
  {link_host:'outside.example.test'}, 'auxclick', 1);

for (const target of [
  anchor('/privacy?token=private-token#private-key'),
  anchor('/release.json?token=private-token#private-key'), anchor('/copy?token=private-token#private-key'),
  anchor('https://ogygia.vargajoe.eu/brand'), anchor('https://ogygia.vargajoe.hu/?lang=hu#private'),
  anchor('https://ogygia.vargajoe.hu:8443/private'),
  anchor('https://outside.example.test/private', {'data-language':'hu'}),
  anchor(privateDestination, {'data-download':'', 'aria-disabled':'true'}),
  anchor(undefined, {'data-download':''}), new Element('div'), {}, null,
  anchor('mailto:private-email@example.test'), anchor('javascript:void(0)'), anchor('file:///private/path'),
  anchor('data:text/plain,private-token'), anchor('blob:https://outside.example.test/private-id'), anchor('https://['),
]) {
  clicks.dispatch(target);
  assert.equal(engagementEvents(clicks).length, expectedClicks, 'Excluded activations must not emit events');
}
for (const button of [0,2,3]) {
  clicks.dispatch(privateDownload, 'auxclick', button);
  assert.equal(engagementEvents(clicks).length, expectedClicks, 'Only middle-button auxclick is eligible');
}
for (const button of [1,2,3]) {
  clicks.dispatch(privateDownload, 'click', button);
  assert.equal(engagementEvents(clicks).length, expectedClicks, 'Only left-button click is eligible');
}
const clickPayloads = JSON.stringify(engagementEvents(clicks));
assert.doesNotMatch(clickPayloads, /https?:|private-|private |[?#]|source_page|sourcePage|hub_app_click|site_id|link_url|page_location/,
  'Click payloads must contain only exact public metadata, never destinations, keys, labels or invented fields');
assert.equal(pageViews(clicks).length, 1, 'Engagement must not send additional page views');
clicks.run();
assertEngagement(privateDownload, 'download_click', {link_host:'downloads.example.test', platform:'windows-x64', version:'1.2.3-test.1'});
assert.equal(clicks.preferences.hidden, false);
clicks.openPreferences();
assert.equal(clicks.banner.hidden, false);
assert.equal(clicks.preferences.getAttribute('aria-expanded'), 'true');
assert.equal(clicks.buttons.granted.getAttribute('aria-pressed'), 'true');
assert.equal(clicks.focused(), clicks.heading);
clicks.banner.activate('keydown', {key:'Escape'});
assert.equal(clicks.banner.hidden, true);
assert.equal(clicks.focused(), clicks.preferences);
assert.deepEqual(clicks.writes, []);
clicks.openPreferences();
clicks.click('denied');
assert.equal(clicks.window.VJConsent.get(), 'denied');
assert.equal(clicks.preferences.getAttribute('aria-expanded'), 'false');
assert.equal(clicks.window['ga-disable-' + config.measurementId], true);
assert.deepEqual(clicks.commands().at(-1), ['consent','update',denied]);
clicks.dispatch(privateDownload);
clicks.dispatch(privateDownload, 'auxclick', 1);
assert.equal(engagementEvents(clicks).length, expectedClicks, 'Decline immediately stops future click measurement');
clicks.openPreferences();
assert.equal(clicks.buttons.granted.getAttribute('aria-pressed'), 'false');
assert.equal(clicks.buttons.denied.getAttribute('aria-pressed'), 'true');
clicks.click('granted');
assert.equal(clicks.window['ga-disable-' + config.measurementId], false);
assert.equal(clicks.appended.length, 1);
assert.equal(pageViews(clicks).length, 1);
const storageRevokedClicks = browser({stored:'granted'});
storageRevokedClicks.storage('denied');
storageRevokedClicks.dispatch(privateDownload);
assert.deepEqual(engagementEvents(storageRevokedClicks), []);
const huClicks = browser({stored:'granted', config:hungarianConfig, language:'hu', url:'https://ogygia.vargajoe.hu/'});
huClicks.dispatch(anchor('https://ogygia.vargajoe.eu/?lang=en#private'));
assert.deepEqual(engagementEvents(huClicks), [], 'HU-to-EN same-app switching must be excluded');
huClicks.dispatch(anchor('https://outside.example.test/private#private-key'));
assert.deepEqual(engagementEvents(huClicks), [['event','outbound_click', {...metadata, lang:'hu', link_host:'outside.example.test'}]]);

// Actual common-module cookie sharing, including interaction before a poll.
const sharedPage = browser({stored:'granted'});
const peer = consentBrowser(consentScript, {url:'https://crossamp.vargajoe.eu/', jar:sharedPage.jar, now});
sharedPage.jar.write('_ga=SYNTHETIC; Domain=.vargajoe.eu; Path=/', sharedPage.location, now);
peer.api.set('denied');
sharedPage.dispatch(privateDownload);
assert.deepEqual(engagementEvents(sharedPage), [], 'Sibling-site withdrawal must stop the next interaction');
assert.equal(sharedPage.window['ga-disable-' + config.measurementId], true);
assert.equal(sharedPage.jar.entries.some(cookie => cookie.name === '_ga'), false);
const oldHost = browser({stored:'granted', jar:sharedPage.jar});
assert.equal(oldHost.window.VJConsent.get(), 'denied', 'Legacy host grant must not replace shared denial');
assert.equal(oldHost.values.has(consentKey), false, 'Migration removes the old origin key');
assert.equal(oldHost.appended.length, 0);
const otherTld = browser({url:'https://ogygia.vargajoe.hu/?vj_consent=granted&_gl=kept#downloads',
  language:'hu', config:hungarianConfig, jar:sharedPage.jar, referrer:'https://ogygia.vargajoe.eu/'});
assert.equal(otherTld.window.VJConsent.get(), null, '.hu requires its own decision');
assert.equal(otherTld.appended.length, 0);
assert.equal(otherTld.location.href, 'https://ogygia.vargajoe.hu/?_gl=kept#downloads');
const cookiesBlocked = browser({cookiesBlocked:true});
cookiesBlocked.click('granted');
assert.equal(cookiesBlocked.appended.length, 0, 'A grant that cannot persist must not enable GA');
assert.equal(cookiesBlocked.banner.hidden, false);
cookiesBlocked.click('denied');
assert.equal(cookiesBlocked.window.VJConsent.get(), 'denied');
assert.equal(cookiesBlocked.banner.hidden, true);

console.log(JSON.stringify({analyticsVm:'passed', configuration:'complete-or-disabled',
  deniedBeforeChoice:true, grantPageViews:1, automaticPageViews:false, advertisingConsent:'always denied',
  sanitizedPageMetadata:true, duplicateInitialization:'guarded', storageUnavailable:'ask then apply choice',
  sharedStorageUpdates:'grant/revoke/clear verified', clickContracts:'exact download_click/outbound_click metadata',
  delegatedLateAnchors:true, middleClicks:true, sameAppLanguageSwitches:'excluded', clickConsentGating:true,
  fixtureData:'synthetic only',
  actualBrowserAndGa4Ingestion:'not verified by this VM test'}));
