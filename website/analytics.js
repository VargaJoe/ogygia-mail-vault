'use strict';
(() => {
  const script = document.currentScript;
  if (!script || window.OgygiaAnalytics) return;
  let config;
  try { config = JSON.parse(script.dataset.config); } catch { return; }
  const banner = document.getElementById('analytics-consent');
  const path = location.pathname === '/index.html' ? '/' : location.pathname.replace(/\.html$/, '');
  if (!banner || !config?.page || location.protocol !== 'https:' ||
      location.port || !Object.hasOwn(config.appHosts, location.hostname) || config.appHosts[location.hostname] !== config.appName ||
      path !== config.page.path ||
      document.documentElement.lang !== config.page.lang) return;
  const consent = window.VJConsent;
  if (!consent) return;
  window.OgygiaAnalytics = true;
  const transferKey = 'vj_consent';
  function stripLegacyGrant() {
    const incoming = new URL(location.href);
    const signals = incoming.searchParams.getAll(transferKey);
    if (!signals.length) return;
    incoming.searchParams.delete(transferKey);
    // Leave the incoming Google linker intact for gtag to consume after grant.
    try {
      history.replaceState(history.state, '', incoming.href);
    } catch { /* A legacy URL marker never grants permission. */ }
  }
  stripLegacyGrant();
  const denied = {analytics_storage:'denied', ad_storage:'denied', ad_user_data:'denied', ad_personalization:'denied'};
  window.dataLayer = window.dataLayer || [];
  function gtag() { window.dataLayer.push(arguments); }
  window.gtag = gtag;
  gtag('consent', 'default', {...denied});
  let active = false, initialized = false;
  const disabledKey = 'ga-disable-' + config.measurementId;
  const preferences = document.getElementById('analytics-preferences');
  const heading = document.getElementById('analytics-consent-title');
  const acceptButton = banner.querySelector('[data-consent="granted"]');
  const declineButton = banner.querySelector('[data-consent="denied"]');
  let openedFromFooter = false;
  function referrerOrigin() {
    try {
      const referrer = new URL(document.referrer);
      return ['http:', 'https:'].includes(referrer.protocol) ? referrer.origin + '/' : '';
    } catch { return ''; }
  }
  function grant() {
    if (active) return;
    active = true;
    window[disabledKey] = false;
    gtag('consent', 'update', {...denied, analytics_storage:'granted'});
    if (initialized) return;
    initialized = true;
    gtag('set', 'ads_data_redaction', true);
    gtag('set', 'url_passthrough', false);
    gtag('set', 'linker', {domains:config.linkerDomains, accept_incoming:true, decorate_forms:false});
    // Keep this global guard BEFORE js; config's guard alone duplicated live views.
    gtag('set', {send_page_view:false});
    gtag('js', new Date());
    const page = {
      page_location:location.origin + config.page.path,
      page_title:config.page.title,
      page_referrer:referrerOrigin(),
      app_name:config.appName,
      lang:config.page.lang
    };
    gtag('config', config.measurementId, {...page, send_page_view:false,
      allow_google_signals:false, allow_ad_personalization_signals:false});
    gtag('event', 'page_view', {send_to:config.measurementId, ...page});
    const tag = document.createElement('script');
    tag.async = true;
    tag.referrerPolicy = 'no-referrer';
    tag.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(config.measurementId);
    document.head.append(tag);
  }
  function decline() {
    window[disabledKey] = true;
    if (active) {
      gtag('consent', 'update', {...denied});
    }
    active = false;
    clearAnalyticsCookies();
  }
  function clearAnalyticsCookies() {
    const parent = location.hostname.endsWith('.vargajoe.hu') ? 'vargajoe.hu' : 'vargajoe.eu';
    const domains = ['', location.hostname, '.' + location.hostname, '.' + parent];
    let visible;
    try { visible = document.cookie.split(';'); } catch { return; }
    for (const part of visible) {
      const name = part.trim().split('=')[0];
      if (!/^_(?:ga(?:_|$)|gid$|gat(?:_|$))/.test(name)) continue;
      for (const domain of domains) {
        try { document.cookie = name + '=; Path=/; Max-Age=0; Secure; SameSite=Lax' +
          (domain ? '; Domain=' + domain : ''); } catch { /* Revocation still applies if cookie access is blocked. */ }
      }
    }
  }
  function applyChoice(choice) {
    if (choice === 'granted') grant(); else decline();
    acceptButton.setAttribute('aria-pressed', String(choice === 'granted'));
    declineButton.setAttribute('aria-pressed', String(choice === 'denied'));
    showBanner(choice !== 'granted' && choice !== 'denied');
  }
  function showBanner(visible) {
    const restoreFocus = !visible && openedFromFooter && banner.contains(document.activeElement);
    banner.hidden = !visible;
    preferences?.setAttribute('aria-expanded', String(visible));
    if (!visible) openedFromFooter = false;
    if (restoreFocus) preferences.focus();
  }
  function choose(choice) {
    consent.set(choice);
  }
  acceptButton.addEventListener('click', () => choose('granted'));
  declineButton.addEventListener('click', () => choose('denied'));
  if (preferences && heading) {
    preferences.addEventListener('click', event => {
      event.preventDefault();
      consent.get();
      openedFromFooter = true;
      showBanner(true);
      heading.focus();
    });
    banner.addEventListener('keydown', event => {
      if (event.key === 'Escape' && openedFromFooter) showBanner(false);
    });
    preferences.hidden = false;
  }
  consent.subscribe(applyChoice);
  applyChoice(consent.get());
  function clicked(event) {
    consent.get();
    if ((event.type === 'auxclick' && event.button !== 1) || (event.type === 'click' && event.button !== 0)) return;
    const anchor = event.target instanceof Element && event.target.closest('a[href]');
    if (!anchor || anchor.getAttribute('aria-disabled') === 'true') return;
    let destination;
    try { destination = new URL(anchor.href, location.href); } catch { return; }
    if (!['http:', 'https:'].includes(destination.protocol)) return;
    // Same-app domain switches do not count as outbound engagement.
    const ownApp = Object.hasOwn(config.appHosts, destination.hostname) &&
      config.appHosts[destination.hostname] === config.appName;
    if (anchor.hasAttribute('data-language')) {
      // Old language URLs cannot carry permission between .hu and .eu.
      destination.searchParams.delete(transferKey);
      if (anchor.href !== destination.href) anchor.href = destination.href;
      return;
    }
    if (!active) return;
    const download = anchor.hasAttribute('data-download') || destination.hostname === 'mega.nz';
    if (!download && (destination.origin === location.origin || ownApp)) return;
    const parameters = {send_to:config.measurementId, app_name:config.appName,
      link_host:destination.hostname, lang:config.page.lang};
    if (download) {
      const platform = anchor.dataset.platform;
      if (['windows-x64', 'deployment'].includes(platform)) {
        parameters.platform = platform;
        if (/^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$/.test(anchor.dataset.version ?? '') &&
            anchor.dataset.version.length <= 80) parameters.version = anchor.dataset.version;
      }
    }
    gtag('event', download ? 'download_click' : 'outbound_click', parameters);
  }
  document.addEventListener('click', clicked);
  document.addEventListener('auxclick', clicked);
})();
