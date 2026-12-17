import vm from 'node:vm';

export class CookieJar {
  constructor() { this.entries = []; this.writes = []; this.blocked = false; this.beforeWrite = null; }
  read(location, now) {
    return this.entries.filter(c => c.expires > now &&
      (c.hostOnly ? c.domain === location.hostname : location.hostname === c.domain || location.hostname.endsWith('.' + c.domain)) &&
      (!c.secure || location.protocol === 'https:') && location.pathname.startsWith(c.path))
      .map(c => c.name + '=' + c.value).join('; ');
  }
  write(text, location, now) {
    this.writes.push({ text, host: location.hostname });
    if (this.beforeWrite) this.beforeWrite(text);
    if (this.blocked) return;
    const [pair, ...parts] = text.split(';');
    const equal = pair.indexOf('=');
    const attrs = Object.fromEntries(parts.map(p => {
      const [name, ...rest] = p.trim().split('=');
      return [name.toLowerCase(), rest.join('=') || true];
    }));
    const domain = attrs.domain ? attrs.domain.replace(/^\./, '') : location.hostname;
    if (!(location.hostname === domain || location.hostname.endsWith('.' + domain))) return;
    if (attrs.secure && location.protocol !== 'https:') return;
    const cookie = { name: pair.slice(0, equal), value: pair.slice(equal + 1), domain,
      hostOnly: !attrs.domain, path: attrs.path || '/', secure: !!attrs.secure,
      expires: attrs['max-age'] !== undefined ? now + Number(attrs['max-age']) * 1000 : attrs.expires ? Date.parse(attrs.expires) : Infinity };
    this.entries = this.entries.filter(c => !(c.name === cookie.name && c.domain === domain && c.path === cookie.path));
    if (cookie.expires > now) this.entries.push(cookie);
  }
}

export function consentBrowser(source, { url = 'https://vargajoe.hu/', jar = new CookieJar(),
  storage = new Map(), blockedStorage = false, now = Date.parse('2026-11-26T00:00:00Z'), document: additions = {} } = {}) {
  const location = new URL(url), handlers = new Map(), timers = new Map();
  let clock = now, serial = 0;
  const listen = (prefix, type, callback) => {
    const key = prefix + type;
    handlers.set(key, [...(handlers.get(key) || []), callback]);
  };
  const emit = (type, event = {}, prefix = 'document:') => (handlers.get(prefix + type) || []).forEach(f => f(event));
  const window = {
    addEventListener: (type, fn) => listen('window:', type, fn),
    setInterval: (fn, delay) => { const id = ++serial; timers.set(id, { fn, at: clock + delay, delay }); return id; },
    setTimeout: (fn, delay) => { const id = ++serial; timers.set(id, { fn, at: clock + delay }); return id; },
    clearTimeout: id => timers.delete(id),
  };
  const document = {
    addEventListener: (type, fn) => listen('document:', type, fn),
    get cookie() { return jar.read(location, clock); },
    set cookie(text) { jar.write(text, location, clock); },
    ...additions,
  };
  const localStorage = {
    getItem(key) { if (blockedStorage) throw Error('blocked'); return storage.get(key) ?? null; },
    setItem(key, value) { if (blockedStorage) throw Error('blocked'); storage.set(key, value); },
    removeItem(key) { if (blockedStorage) throw Error('blocked'); storage.delete(key); },
  };
  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [clock])); }
    static now() { return clock; }
  }
  const context = vm.createContext({ window, document, location, localStorage, URL, Date: FakeDate });
  vm.runInContext(source, context);
  return { window, document, location, storage, jar, context, emit, api: window.VJConsent,
    run: code => vm.runInContext(code, context),
    advance(ms) {
      const end = clock + ms;
      for (;;) {
        const next = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
        if (!next) break;
        clock = next[1].at;
        if (next[1].delay) next[1].at += next[1].delay;
        else timers.delete(next[0]);
        next[1].fn();
      }
      clock = end;
    },
    setTime: value => { clock = value; },
  };
}
