export const languageDomains = Object.freeze({
  en: 'https://ogygia.vargajoe.eu',
  hu: 'https://ogygia.vargajoe.hu',
});

// Only the public product homepage belongs in each language's sitemap.
export function searchFiles(origin) {
  return {
    'robots.txt': `User-agent: *\nAllow: /\nSitemap: ${origin}/sitemap.xml\n`,
    'sitemap.xml': `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>${origin}/</loc></url>
</urlset>
`,
  };
}

// Exact host rewrites keep public URLs independent of the output layout.
export function languageRouteMap({privacy = false, search = false} = {}) {
  return {
    schema_version: 1,
    default_language: 'en',
    origins: { ...languageDomains },
    routes: Object.entries(languageDomains).flatMap(([language, origin]) =>
      [
        ...['/', '/index.html'].map(path => ({ origin, path, target: `/${language}/`, kind: 'rewrite', status: 200 })),
        ...(privacy ? ['/privacy', '/privacy/', '/privacy.html'].map(path => ({origin, path, target:`/${language}/privacy.html`, kind:'rewrite', status:200})) : []),
        ...(search ? [origin, origin.replace('https:', 'http:')].flatMap(host =>
          Object.keys(searchFiles(origin)).map(file => ({
            origin: host, path: `/${file}`, target: `/${language}/${file}`, kind: 'rewrite', status: 200,
          }))) : []),
      ]),
    preserve_paths: ['/en', '/hu', '/en/', '/hu/', '/en/index.html', '/hu/index.html'],
  };
}
