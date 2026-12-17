// Public build settings only. Incomplete configuration leaves measurement off.
// No deployment identity or host has a source-code fallback.
export function analyticsConfig(environment = process.env) {
  const value = key => typeof environment[key] === 'string' ? environment[key].trim() : '';
  if (value('GA4_STREAM_CONFIGURED') !== 'true') return null;
  const measurementId = value('GA4_MEASUREMENT_ID');
  const appName = value('GA4_APP_NAME');
  const appId = name => typeof name === 'string' && /^[a-z][a-z0-9_-]{0,39}$/.test(name);
  const hostname = host => typeof host === 'string' && host.length <= 253 &&
    /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(host);
  const linkerDomains = [...new Set(value('GA4_LINKER_DOMAINS').split(',').map(host => host.trim().toLowerCase()))];
  if (!/^G-[A-Z0-9]{4,20}$/.test(measurementId) || appName !== 'ogygia' ||
      !linkerDomains.length || linkerDomains.length > 10 || linkerDomains.some(host => !hostname(host))) return null;
  try {
    const appHosts = JSON.parse(value('GA4_APP_HOSTS_JSON'));
    const pages = JSON.parse(value('OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON'));
    if (!appHosts || typeof appHosts !== 'object' || Array.isArray(appHosts) ||
        !Object.keys(appHosts).length || Object.keys(appHosts).length > 40 ||
        Object.entries(appHosts).some(([host, app]) => !hostname(host) || !appId(app)) ||
        Object.keys(appHosts).length !== 2 ||
        ['ogygia.vargajoe.eu', 'ogygia.vargajoe.hu'].some(host => appHosts[host] !== appName) ||
        !Array.isArray(pages) || !pages.length || pages.length > 4) return null;
    const seen = new Set();
    for (const page of pages) {
      if (!page || typeof page !== 'object' || !['/', '/privacy'].includes(page.path) ||
          !['hu', 'en'].includes(page.lang) || typeof page.title !== 'string' || !page.title.trim() ||
          page.title !== (page.path === '/' ? 'Home' : 'Privacy')) return null;
      const key = page.lang + page.path;
      if (seen.has(key)) return null;
      seen.add(key);
    }
    return {measurementId, appName, linkerDomains, appHosts,
      pages:pages.map(({path, lang, title}) => ({path, lang, title}))};
  } catch { return null; }
}

const escapeAttribute = value => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;').replaceAll('"', '&quot;');

export function analyticsMarkup(config, pathname, language, base = '') {
  const page = config?.pages.find(candidate => candidate.path === pathname && candidate.lang === language);
  if (!page) return {head:'', banner:'', preferences:''};
  const {measurementId, appName, linkerDomains, appHosts} = config;
  const browser = {measurementId, appName, linkerDomains, appHosts, page};
  const hu = language === 'hu';
  const preferencesLabel = hu ? 'Sütibeállítások' : 'Cookie preferences';
  return {
    head:`<link rel="stylesheet" href="${base}analytics.css"><script src="${base}consent.js" defer></script><script src="${base}analytics.js" data-config="${escapeAttribute(JSON.stringify(browser))}" defer></script>`,
    banner:`<aside id="analytics-consent" class="analytics-consent" lang="${language}" aria-labelledby="analytics-consent-title" hidden><h2 id="analytics-consent-title" tabindex="-1">${preferencesLabel}</h2><p>${hu ? 'Az oldal analitikai sütiket használ.' : 'This site uses analytics cookies.'}</p><p>${hu ? 'A beállításod a vargajoe oldalakra vonatkozik.' : 'Your choice applies to all VargaJoe sites.'}</p><div class="analytics-consent-actions"><button type="button" data-consent="granted" aria-pressed="false">${hu ? 'Elfogadom' : 'Accept'}</button><button type="button" data-consent="denied" aria-pressed="false">${hu ? 'Elutasítom' : 'Decline'}</button><a href="/privacy">${hu ? 'Adatkezelés' : 'Privacy'}</a></div></aside>`,
    preferences:`<a id="analytics-preferences" href="#analytics-consent" aria-controls="analytics-consent" aria-expanded="false" hidden>${preferencesLabel}</a>`
  };
}
