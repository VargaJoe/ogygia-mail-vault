import { lstat, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { languageRouteMap } from './routing.mjs';

// Publish only exact generated routes; no owner account/settings belong here.
export function netlifyRedirects(map) {
  const identity = route => JSON.stringify([route.origin, route.path, route.target, route.kind, route.status]);
  if (map?.schema_version !== 1 || !Array.isArray(map.routes) ||
      map.routes.some(route => !route || typeof route !== 'object')) {
    throw new Error('Invalid language route map.');
  }
  const allowed = languageRouteMap({
    privacy: map.routes.some(route => route.path === '/privacy'),
    search: map.routes.some(route => route.path === '/sitemap.xml'),
  });
  if (map.routes.length !== allowed.routes.length) throw new Error('Incomplete language route map.');
  const expected = new Set(allowed.routes.map(identity));
  for (const route of map.routes) {
    if (!expected.delete(identity(route))) throw new Error('Invalid or duplicate language rewrite.');
  }
  if (expected.size) throw new Error('Incomplete language route map.');
  return map.routes.map(route => `${route.origin}${route.path} ${route.target} 200!`).join('\n') + '\n';
}

export async function writeNetlifyRedirects(outputPath) {
  const output = path.resolve(outputPath);
  const state = await lstat(output);
  if (!state.isDirectory() || state.isSymbolicLink() ||
      await readFile(path.join(output,'.ogygia-release-site'),'utf8') !== 'Ogygia generated release website v1\n') {
    throw new Error('Netlify routes require an existing generated website directory.');
  }
  const redirects = netlifyRedirects(JSON.parse(await readFile(path.join(output,'language-routes.json'),'utf8')));
  await writeFile(path.join(output,'_redirects'),redirects);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    if (process.argv.length !== 3) throw new Error('Usage: node netlify-routes.mjs <generated-output>');
    await writeNetlifyRedirects(process.argv[2]);
  } catch (error) {
    console.error(`Website routing failed: ${error instanceof SyntaxError ? 'Invalid route JSON.' : error.message}`);
    process.exitCode = 1;
  }
}
