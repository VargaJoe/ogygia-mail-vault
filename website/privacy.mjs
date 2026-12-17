import { analyticsMarkup } from './analytics-config.mjs';
import { languageDomains } from './routing.mjs';
import { pageCsp } from './page.mjs';

const escape = value => value.replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));

// Small, escaped Markdown subset for the two reviewed source documents.
// Raw HTML, arbitrary protocols and executable markup are never interpreted.
function inline(text) {
  return escape(text).replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\[([^\]]+)\]\((https:\/\/[^\s)]+|\/)\)/g, (_, label, href) =>
      `<a href="${href}"${href.startsWith('https:') ? ' target="_blank" rel="noopener noreferrer"' : ''}>${label}</a>`);
}

export function privacyComplete(documents) {
  return ['en', 'hu'].every(language => typeof documents[language] === 'string' &&
    documents[language].trim().length > 0);
}

function markdown(source) {
  return source.trim().split(/\n\s*\n/).map(block => {
    if (block.startsWith('# ')) return `<h1>${inline(block.slice(2))}</h1>`;
    if (block.startsWith('## ')) return `<h2>${inline(block.slice(3))}</h2>`;
    if (block.startsWith('- ')) return `<ul>${block.split('\n').map(line => `<li>${inline(line.replace(/^- /, ''))}</li>`).join('')}</ul>`;
    return `<p>${inline(block.replaceAll('\n', ' '))}</p>`;
  }).join('\n');
}

export function renderPrivacy(source, language, {final = false, analytics = null, draft = true, root = false} = {}) {
  const hu = language === 'hu';
  const base = root ? '' : '../';
  const home = final ? '/' : `${base}${language}/`;
  const urls = Object.fromEntries(['en','hu'].map(code => [code,
    final ? `${languageDomains[code]}/privacy` : `${base}${code}/privacy.html`]));
  const title = `Ogygia Mail Vault — ${hu ? 'Adatkezelés' : 'Privacy'}`;
  const tracking = analyticsMarkup(analytics, '/privacy', language, base);
  return `<!doctype html>
<html lang="${language}">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark">
  <meta http-equiv="Content-Security-Policy" content="${pageCsp(Boolean(tracking.head))}"><meta name="referrer" content="strict-origin-when-cross-origin">
  ${draft ? '<meta name="robots" content="noindex, nofollow">' : ''}
  <title>${title}</title><link rel="canonical" href="${languageDomains[language]}/privacy">
  <link rel="alternate" hreflang="en" href="${languageDomains.en}/privacy"><link rel="alternate" hreflang="hu" href="${languageDomains.hu}/privacy"><link rel="alternate" hreflang="x-default" href="${languageDomains.en}/privacy">
  <link rel="icon" href="${base}assets/ogygia-mark.svg" type="image/svg+xml"><link rel="stylesheet" href="${base}styles.css">
  ${tracking.head}
</head>
<body>
  <a class="skip-link" href="#main">${hu ? 'Ugrás a tartalomra' : 'Skip to content'}</a>
  ${draft ? `<div class="preview-banner"><strong>${hu ? 'Helyi előnézet' : 'Local preview'}</strong></div>` : ''}
  <header class="site-header wrap"><a class="brand" href="${home}"><img src="${base}assets/ogygia-lockup.svg" alt="Ogygia Mail Vault" width="225" height="64"></a><nav class="language-switch" aria-label="${hu ? 'Nyelvválasztás' : 'Language'}"><a href="${urls.en}" lang="en" hreflang="en" data-language="en"${!hu ? ' aria-current="page"' : ''}>EN</a><span aria-hidden="true">/</span><a href="${urls.hu}" lang="hu" hreflang="hu" data-language="hu"${hu ? ' aria-current="page"' : ''}>HU</a></nav></header>
  <main id="main" class="privacy-document wrap">${markdown(source).replace('href="/"', `href="${home}"`)}</main>
  <footer class="site-footer wrap"><p>Ogygia Mail Vault</p>${tracking.preferences}<a href="${home}">${hu ? 'Vissza a nyitóoldalra' : 'Back to home'}</a></footer>
  ${tracking.banner}
</body></html>\n`;
}
