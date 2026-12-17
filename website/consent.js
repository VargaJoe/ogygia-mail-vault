/* VargaJoe shared analytics preference, v1. No Google code or network requests.
 * Keep this file byte-identical across the participating public websites.
 * Adapters must check their own public production host/page before using it. */
(function () {
  "use strict";
  if (window.VJConsent) return;

  var host = location.hostname.toLowerCase();
  var parent = ["vargajoe.hu", "vargajoe.eu"].filter(function (domain) {
    return host === domain || host.endsWith("." + domain);
  })[0] || "";
  var productionDomain = location.protocol === "https:" && !location.port && !!parent;
  // Cookies ignore ports. Local names must differ even on the official host.
  var NAME = productionDomain ? "vj-consent" : "vj-consent-local";
  // Only explicit choices write this cookie. A racing legacy import cannot erase
  // a newer explicit denial. Both cookies have the same 180-day lifetime.
  var EXPLICIT = NAME + "-explicit";
  // Imported denials have a separate slot so concurrent legacy grants cannot
  // overwrite them. Explicit user choices always take precedence over this slot.
  var LEGACY_DENIED = NAME + "-legacy-denied";
  var DAYS = 180;
  var LIFETIME = DAYS * 86400000;
  // End this rollout's migration before its first 180-day choice can expire.
  // Never move this date forward in routine releases.
  var MIGRATION_END = Date.parse("2027-05-24T00:00:00Z");
  var MIGRATED = "vj-consent-migrated-v1";
  var LEGACY = ["vj-consent", "vj_analytics_consent"];
  var listeners = [], started = false, state = null, blockedDenial = false;

  function cookies() {
    try { return document.cookie.split(";").map(function (part) { return part.trim(); }); }
    catch (error) { return []; }
  }

  function values(name) {
    var prefix = name + "=";
    return cookies().filter(function (part) { return part.indexOf(prefix) === 0; })
      .map(function (part) { return part.slice(prefix.length); });
  }

  function parse(value) {
    try {
      var record = JSON.parse(decodeURIComponent(value));
      var now = Date.now();
      if (record.v !== 1 || (record.c !== "granted" && record.c !== "denied") ||
          (record.s !== "explicit" && record.s !== "legacy") ||
          !Number.isFinite(record.t) || !Number.isFinite(record.e) ||
          record.t > now + 300000 || record.e <= now || record.e <= record.t ||
          record.e - record.t > LIFETIME) return null;
      return record;
    } catch (error) { return null; }
  }

  function latest(name, explicitOnly) {
    return values(name).map(parse).filter(function (record) {
      return record && (!explicitOnly || record.s === "explicit");
    }).sort(function (a, b) { return b.t - a.t; })[0] || null;
  }

  function read() {
    if (blockedDenial) return "denied";
    // A malformed/expired explicit record never falls back to a legacy grant.
    var record;
    if (values(EXPLICIT).length) record = latest(EXPLICIT, true);
    else if (values(LEGACY_DENIED).length) {
      record = latest(LEGACY_DENIED, false);
      return record && record.c === "denied" && record.s === "legacy" ? "denied" : null;
    } else record = latest(NAME, false);
    return record ? record.c : null;
  }

  function write(name, record) {
    var encoded = encodeURIComponent(JSON.stringify(record));
    var attributes = "; Path=/; SameSite=Lax; Max-Age=" + Math.max(0, Math.floor((record.e - Date.now()) / 1000)) +
      "; Expires=" + new Date(record.e).toUTCString();
    if (location.protocol === "https:") attributes += "; Secure";
    if (productionDomain) attributes += "; Domain=." + parent;
    try {
      document.cookie = name + "=" + encoded + attributes;
      return values(name).indexOf(encoded) !== -1;
    } catch (error) { return false; }
  }

  function record(choice, source) {
    var now = Date.now();
    return { v: 1, c: choice, s: source, t: now, e: now + LIFETIME };
  }

  function migrate() {
    var old = null, done = false;
    try {
      done = localStorage.getItem(MIGRATED) === "1";
      LEGACY.forEach(function (key) {
        var choice = localStorage.getItem(key);
        if (choice === "denied" || (choice === "granted" && old !== "denied")) old = choice;
      });
      localStorage.setItem(MIGRATED, "1");
      LEGACY.forEach(function (key) { localStorage.removeItem(key); });
    } catch (error) { old = null; /* One-time import requires a writable migration marker. */ }
    if (!productionDomain || done || Date.now() >= MIGRATION_END ||
        values(NAME).length || values(EXPLICIT).length || values(LEGACY_DENIED).length || !old) return;
    var imported = record(old, "legacy");
    imported.e = Math.min(imported.e, MIGRATION_END);
    if (old === "denied") write(LEGACY_DENIED, imported);
    write(NAME, imported);
  }

  function notify() {
    listeners.slice().forEach(function (listener) { listener(state); });
  }

  function refresh() {
    var next = read();
    if (next !== state) { state = next; notify(); }
    return state;
  }

  function start() {
    if (started) return;
    started = true;
    migrate();
    state = read();
    // Cookie changes do not generate cross-origin storage events. Polling is a
    // fallback; focus/pageshow and input capture also re-read before interaction.
    window.setInterval(refresh, 1000);
    ["focus", "pageshow", "pagehide"].forEach(function (name) {
      window.addEventListener(name, refresh);
    });
    ["visibilitychange", "pointerdown", "click", "auxclick", "submit"].forEach(function (name) {
      document.addEventListener(name, refresh, true);
    });
    if (window.cookieStore && typeof window.cookieStore.addEventListener === "function") {
      window.cookieStore.addEventListener("change", refresh);
    }
  }

  window.VJConsent = Object.freeze({
    version: 1,
    isProductionDomain: function () { return productionDomain; },
    get: function () { start(); return refresh(); },
    set: function (choice) {
      if (choice !== "granted" && choice !== "denied") return this.get();
      start();
      var next = record(choice, "explicit");
      if (write(EXPLICIT, next)) {
        blockedDenial = false;
        write(NAME, next);
      } else if (choice === "denied") {
        // Revocation must still stop this page if persistence is blocked.
        blockedDenial = true;
      }
      state = read();
      notify(); // Also closes a reopened banner when the same choice is repeated.
      return state;
    },
    subscribe: function (listener) {
      if (typeof listener !== "function") return function () {};
      listeners.push(listener);
      return function () { listeners = listeners.filter(function (item) { return item !== listener; }); };
    }
  });
})();
