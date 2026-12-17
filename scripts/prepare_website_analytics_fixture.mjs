// Disposable real-browser fixture. This never publishes or marks privacy approved.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import {mkdir, readFile, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {analyticsConfig} from '../website/analytics-config.mjs';
import {buildWebsite, downloadEnvironment, publicChecksumContents, validateManifest} from '../website/build.mjs';
import {renderPage, renderRoot} from '../website/page.mjs';
import {renderPrivacy} from '../website/privacy.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
assert.ok(args.length === 0 || (args.length === 2 && args[0] === '--measurement-id'),
  'Usage: node scripts/prepare_website_analytics_fixture.mjs [--measurement-id G-...]');
const measurementId = args[1] ?? process.env.GA4_MEASUREMENT_ID;
assert.match(measurementId ?? '', /^G-[A-Z0-9]{4,20}$/, 'Supply the authorized test measurement ID by CLI or environment.');
const output = path.join(root, '.build', 'website-analytics-browser');
await mkdir(path.dirname(output), {recursive:true});
const manifestPath = path.join(root, '.build', 'analytics-demo.json');
const manifest = JSON.parse(await readFile(path.join(root, 'website', 'release-manifest.json'), 'utf8'));
manifest.sourceCommit = 'a'.repeat(40);
for (const asset of manifest.assets) {
  const data = asset.id === 'checksums' ? publicChecksumContents(manifest.assets) : 'Demo ' + asset.id;
  asset.bytes = Buffer.byteLength(data);
  asset.sha256 = createHash('sha256').update(data).digest('hex');
}
await writeFile(manifestPath, JSON.stringify(manifest));
const environment = {
  GA4_STREAM_CONFIGURED:'true', GA4_MEASUREMENT_ID:measurementId, GA4_APP_NAME:'ogygia',
  GA4_LINKER_DOMAINS:'vargajoe.hu,vargajoe.eu',
  GA4_APP_HOSTS_JSON:JSON.stringify({'ogygia.vargajoe.eu':'ogygia','ogygia.vargajoe.hu':'ogygia'}),
  OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify(['/', '/privacy'].flatMap(path =>
    ['en','hu'].map(lang => ({path, lang, title:path === '/' ? 'Home' : 'Privacy'})))),
};
for (const [id, key] of Object.entries(downloadEnvironment)) {
  environment[key] = id === 'checksums' ? '/SHA256SUMS' :
    `https://mega.nz/file/SYNTHETIC-${id}#SYNTHETIC-public-key-${id}`;
}
const preview = await buildWebsite({manifestPath, outputPath:output, previewPrivacy:true, environment});
assert.equal(preview.final, false);
// Normal final builds keep their privacy approval gate. Only this disposable
// fixture calls the public render functions with a validated final release.
const release = validateManifest(manifest, environment, true);
const analytics = analyticsConfig(environment);
assert.ok(analytics);
const pages = [['index.html', renderRoot(release, {analytics, privacy:true})]];
for (const language of ['en','hu']) {
  pages.push([`${language}/index.html`, renderPage(release, language, {analytics, privacy:true})]);
  const source = await readFile(path.join(root, 'website', `privacy.${language}.md`), 'utf8');
  pages.push([`${language}/privacy.html`, renderPrivacy(source, language, {final:true, analytics, draft:true})]);
  if (language === 'en') pages.push(['privacy.html', renderPrivacy(source, language,
    {final:true, analytics, draft:true, root:true})]);
}
await Promise.all(pages.map(([filename, html]) => writeFile(path.join(output, filename), html)));
await writeFile(path.join(output, 'release.json'), JSON.stringify(release, null, 2) + '\n');
const receipt = {fixture:output, measurementId, syntheticDownloads:true,
  normalBuild:'preview-privacy', finalRendering:'explicit disposable renderer fixture',
  deployment:false, privacyApproval:false};
await writeFile(path.join(output, 'browser-fixture.json'), JSON.stringify(receipt, null, 2) + '\n');
console.log(JSON.stringify(receipt));
