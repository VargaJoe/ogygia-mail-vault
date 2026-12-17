import { content } from './content.mjs';
import { languageDomains } from './routing.mjs';
import { analyticsMarkup } from './analytics-config.mjs';

const escape = value => String(value).replace(/[&<>"']/g, character => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character]));
const arrow = '<span aria-hidden="true">↗</span>';
const csp = "default-src 'none'; img-src 'self'; style-src 'self'; script-src 'self'; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";
export function pageCsp(analytics = false) {
  return analytics ? csp.replace("script-src 'self'", "script-src 'self' https://www.googletagmanager.com/gtag/js")
    .replace("connect-src 'none'", "connect-src https://www.google-analytics.com https://region1.google-analytics.com https://www.googletagmanager.com") : csp;
}

function downloadAttributes(asset, release) {
  const platform = { windows: 'windows-x64', deployment: 'deployment' }[asset.id];
  return ` data-download${platform ? ` data-platform="${platform}" data-version="${escape(release.version)}"` : ''}`;
}

function formatBytes(bytes, language, t) {
  if (bytes === null) return t.sizePending;
  const unit = bytes >= 1024 ** 3 ? 'GiB' : bytes >= 1024 ** 2 ? 'MiB' : bytes >= 1024 ? 'KiB' : 'B';
  const divisor = { GiB: 1024 ** 3, MiB: 1024 ** 2, KiB: 1024, B: 1 }[unit];
  return `${new Intl.NumberFormat(language, { maximumFractionDigits: unit === 'B' ? 0 : 2 }).format(bytes / divisor)} ${unit} · ${new Intl.NumberFormat(language).format(bytes)} ${t.bytesLabel}`;
}

function seo(language) {
  const t = content[language];
  const url = `${languageDomains[language]}/`;
  const image = `${languageDomains[language]}/assets/ogygia-social-preview.png`;
  return `<link rel="canonical" href="${url}">
  <link rel="alternate" hreflang="en" href="${languageDomains.en}/">
  <link rel="alternate" hreflang="hu" href="${languageDomains.hu}/">
  <link rel="alternate" hreflang="x-default" href="${languageDomains.en}/">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="Ogygia Mail Vault">
  <meta property="og:title" content="${escape(t.pageTitle)}">
  <meta property="og:description" content="${escape(t.metaDescription)}">
  <meta property="og:url" content="${url}">
  <meta property="og:locale" content="${language === 'hu' ? 'hu_HU' : 'en_GB'}">
  <meta property="og:locale:alternate" content="${language === 'hu' ? 'en_GB' : 'hu_HU'}">
  <meta property="og:image" content="${image}">
  <meta property="og:image:type" content="image/png">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="${escape(t.socialImageAlt)}">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="${escape(t.pageTitle)}">
  <meta name="twitter:description" content="${escape(t.metaDescription)}">
  <meta name="twitter:image" content="${image}">
  <meta name="twitter:image:alt" content="${escape(t.socialImageAlt)}">`;
}

function downloadCard(asset, release, language, t, base) {
  const platform = release.platforms.find(item => item.id === asset.platform);
  const title = language === 'hu' ? asset.title : t.assetTitles[asset.id];
  const platformTitle = language === 'hu' ? platform.title : t.platformTitles[asset.platform];
  return `<article class="download-card ${asset.id === 'windows' ? 'featured-download' : ''}" aria-labelledby="download-${escape(asset.id)}">
    <div class="download-top"><span class="file-icon" aria-hidden="true">${asset.id === 'windows' ? '⊞' : asset.id === 'deployment' ? '⌘' : asset.id === 'notices' ? '§' : '#'}</span><span class="pill ${asset.ready ? 'pill-ready' : 'pill-muted'}">${t[asset.ready ? 'ready' : 'pending']}</span></div>
    <h3 id="download-${escape(asset.id)}">${escape(title)}</h3>
    <p class="download-description">${t.descriptions[asset.id]}</p>
    <div class="asset-meta"><span>${escape(platformTitle)}</span><span>${escape(release.version)}</span></div>
    <div class="file-details"><code class="filename">${escape(asset.filename)}</code><span>${formatBytes(asset.bytes, language, t)}</span></div>
    ${asset.sha256 ? `<label class="hash-label" for="sha-${escape(asset.id)}">SHA-256 <span>${t.fullHash}</span></label><div class="hash-row"><textarea id="sha-${escape(asset.id)}" class="hash" rows="2" readonly aria-label="${escape(asset.filename)} ${t.hashAria}" spellcheck="false">${escape(asset.sha256)}</textarea><button type="button" class="copy-button" data-copy="sha-${escape(asset.id)}" aria-label="${escape(title)}: ${t.copyAria}" hidden>${t.copy}</button></div>` : `<p class="hash-pending">${t.hashPending}</p>`}
    ${asset.ready ? `<a class="button ${asset.id === 'windows' ? 'button-primary' : 'button-file'}" href="${asset.id === 'checksums' ? `${base}SHA256SUMS` : escape(asset.url)}" target="_blank" rel="noopener noreferrer"${downloadAttributes(asset, release)}>${t.openFile} ${arrow}</a>` : `<span class="button button-disabled" aria-disabled="true">${t.unavailable} <span aria-hidden="true">—</span></span>`}
  </article>`;
}

export function renderRoot(release, options = {}) {
  return renderPage(release, 'en', { ...options, root: true });
}

export function renderPage(release, language = 'en', { root = false, analytics = null, privacy = false } = {}) {
  if (!Object.hasOwn(content, language)) throw new Error('Unsupported website language.');
  const t = content[language];
  const windows = release.assets.find(asset => asset.id === 'windows');
  const allReady = release.assets.every(asset => asset.ready);
  const base = root ? '' : '../';
  const tracking = analyticsMarkup(analytics, '/', language, base);
  const languageUrls = Object.fromEntries(['en', 'hu'].map(code =>
    [code, release.final ? `${languageDomains[code]}/` : `${base}${code}/`]));
  return `<!doctype html>
<html lang="${language}">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark">
  <meta name="description" content="${escape(t.metaDescription)}"><meta http-equiv="Content-Security-Policy" content="${pageCsp(Boolean(tracking.head))}"><meta name="referrer" content="strict-origin-when-cross-origin">
  <title>${escape(t.pageTitle)}</title>
  ${seo(language)}
  <link rel="icon" href="${base}assets/ogygia-mark.svg" type="image/svg+xml"><link rel="stylesheet" href="${base}styles.css"><script src="${base}site.js" defer></script>
  ${tracking.head}
</head>
<body>
  <a class="skip-link" href="#main">${t.skip}</a>
  ${release.final && allReady ? '' : `<div class="preview-banner"><strong>${t.previewTitle}</strong><span>${t.previewText}</span></div>`}
  <header class="site-header wrap">
    <a class="brand" href="#" aria-label="${t.home}"><img src="${base}assets/ogygia-lockup.svg" alt="Ogygia Mail Vault" width="225" height="64"></a>
    <nav aria-label="${t.navigation}"><a href="#how-it-works">${t.navHow}</a><a href="#getting-started">${t.navStart}</a><a class="nav-download" href="#downloads">${t.navDownloads} <span aria-hidden="true">↓</span></a></nav>
    <nav class="language-switch" aria-label="${t.languageNavigation}"><a href="${languageUrls.en}" lang="en" hreflang="en"${language === 'en' ? ' aria-current="page"' : ''} data-language="en">EN</a><span aria-hidden="true">/</span><a href="${languageUrls.hu}" lang="hu" hreflang="hu"${language === 'hu' ? ' aria-current="page"' : ''} data-language="hu">HU</a></nav>
  </header>
  <main id="main">
    <section class="hero wrap" aria-labelledby="hero-title"><div class="hero-copy">
      <div class="eyebrow"><span class="status-dot" aria-hidden="true"></span>${t.eyebrow}<span class="alpha-tag">ALPHA ${escape(release.version.split('.').at(-1))}</span></div>
      <h1 id="hero-title">${t.heroLine1}<br>${t.heroLine2}<span>${t.heroAccent}</span></h1>
      <p class="hero-lead">${t.heroLead}</p><p class="hero-description">${t.heroDescription}</p>
      <div class="hero-actions"><a class="button button-primary" href="${windows.ready ? escape(windows.url) : '#downloads'}"${windows.ready ? ` target="_blank" rel="noopener noreferrer"${downloadAttributes(windows, release)}` : ''}>${t[windows.ready ? 'primaryReady' : 'primaryPreview']} <span aria-hidden="true">${windows.ready ? '↗' : '↓'}</span></a><a class="text-link" href="#how-it-works">${t.explore} <span aria-hidden="true">→</span></a></div>
      <p class="hero-note"><span aria-hidden="true">◈</span>${escape(release.version)}<span class="dot-separator">·</span>${t.earlyRelease}</p>
    </div><div class="vault-visual" role="img" aria-label="${t.diagramAlt}"><div class="visual-grid" aria-hidden="true"></div><div class="visual-caption">${t.diagramTitle}</div>
      <div class="mail-sources"><span><i aria-hidden="true">✉</i>${t.mailboxPersonal}</span><span><i aria-hidden="true">✉</i>${t.mailboxWork}</span><span><i aria-hidden="true">⌘</i>${t.smtpTest}</span></div><div class="connector" aria-hidden="true"><span></span><span></span><span></span></div>
      <div class="vault-object"><div class="vault-object-top"><img src="${base}assets/ogygia-mark.svg" width="48" height="48" alt=""><span class="vault-badge">SQLCipher · AES-256</span></div><strong>${t.exampleVault}<span>.cbox</span></strong><div class="vault-divider"></div><div class="vault-object-bottom"><span class="lock" aria-hidden="true">▣</span><span>${t.encryptedAtRest}</span></div></div>
      <div class="vault-destination"><span class="status-dot" aria-hidden="true"></span>${t.ownComputer}<span>/</span>${t.ownServer}</div><span class="illustration-label">${t.illustration}</span>
    </div></section>
    <div class="principles wrap" aria-label="${t.featuresLabel}">${t.features.map((feature, index) => `<span><i aria-hidden="true">0${index + 1}</i>${feature}</span>`).join('')}</div>
    <section id="how-it-works" class="section wrap" aria-labelledby="operation-title"><div class="section-heading"><div><p class="eyebrow">${t.howEyebrow}</p><h2 id="operation-title">${t.howTitle}</h2></div><p>${t.howDescription}</p></div>
      <div class="mode-grid">${t.modes.map(mode => `<article class="mode-card"><span class="mode-number">${mode.label}</span><div class="mode-symbol" aria-hidden="true">${mode.symbol}</div><h3>${mode.title}</h3><p>${mode.description}</p><span class="mode-footer">${mode.footer}</span></article>`).join('')}</div>
      <div class="smtp-strip"><span class="small-icon" aria-hidden="true">&lt;/&gt;</span><div><h3>${t.smtpTitle}</h3><p>${t.smtpDescription}</p></div><span class="pill pill-muted">${t.smtpTest.toUpperCase()}</span></div><p class="section-footnote">${t.noCloud}</p>
    </section>
    <section id="downloads" class="download-section" aria-labelledby="downloads-title"><div class="wrap section"><div class="section-heading"><div><p class="eyebrow">${t.downloadsEyebrow}</p><h2 id="downloads-title">${t.downloadsTitle}</h2></div><p>${t.versionLabel}: <strong>${escape(release.version)}</strong><br>${t.downloadsDescription}</p></div>
      <aside class="alpha-warning"><span class="warning-icon" aria-hidden="true">!</span><div><h3>${t.warningTitle}</h3><p>${t.warningDescription}</p></div></aside>
      <div class="download-grid">${release.assets.map(asset => downloadCard(asset, release, language, t, base)).join('\n')}</div>
      <div class="source-support"><div><span class="pill pill-muted">${t.platformBadge}</span><h3>${t.platformSupportTitle}</h3></div><p>${t.platformSupportDescription}</p></div>
      <div class="release-trace"><span>${t.buildCommit}</span>${release.sourceCommit ? `<code>${escape(release.sourceCommit)}</code>` : `<span>${t.commitPending}</span>`}<a href="${base}release.json">${t.releaseData} ${arrow}</a></div>
    </div></section>
    <section id="getting-started" class="section wrap" aria-labelledby="start-title"><div class="section-heading"><div><p class="eyebrow">${t.startEyebrow}</p><h2 id="start-title">${t.startTitle}</h2></div><p>${t.startDescription}</p></div>
      <ol class="steps">${t.steps.map((step, index) => `<li><span class="step-number">${index + 1}</span><div><h3>${step.title}</h3><p>${step.description}</p>${index === 0 ? `<pre><code>Get-FileHash .\\Ogygia-${escape(release.version)}-windows-x64.zip -Algorithm SHA256</code></pre><p>${step.after}</p>` : ''}</div></li>`).join('')}</ol>
    </section>
    <section class="release-status wrap" aria-labelledby="status-title"><div><p class="eyebrow">${t.statusEyebrow}</p><h2 id="status-title">${t.statusTitle}</h2><p>${t.statusDescription}</p></div><ul>${t.pendingChecks.map(item => `<li><span aria-hidden="true">↳</span>${item}</li>`).join('')}</ul></section>
  </main>
  <footer class="site-footer wrap"><a class="brand footer-brand" href="#" aria-label="${t.backTop}"><img src="${base}assets/ogygia-lockup.svg" alt="Ogygia Mail Vault" width="180" height="51"></a><p>${t.footerTagline}</p>${privacy ? `<a href="${release.final ? '/privacy' : `${base}${language}/privacy.html`}">${language === 'hu' ? 'Adatkezelés' : 'Privacy'}</a>` : ''}${tracking.preferences}<a href="#downloads">${t.footerFiles} <span aria-hidden="true">↑</span></a></footer>
  <div class="wrap site-terms"><span>${t.termsLabel}</span><a href="${base}code.txt">${t.codeTerms}</a><a href="${base}artwork.txt">${t.artTerms}</a><a href="${base}outfit.txt">Outfit</a></div>
  <p id="copy-status" class="screen-reader-only" role="status" aria-live="polite"></p>
  ${tracking.banner}
</body></html>\n`;
}
