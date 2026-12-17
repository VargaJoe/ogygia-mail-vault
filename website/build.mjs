import { lstat, mkdir, mkdtemp, readFile, readdir, rename, rm, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { renderPage, renderRoot } from './page.mjs';
import { languageRouteMap, searchFiles } from './routing.mjs';
import { analyticsConfig } from './analytics-config.mjs';
import { privacyComplete, renderPrivacy } from './privacy.mjs';

const directory = path.dirname(fileURLToPath(import.meta.url));
const repository = path.dirname(directory);
const marker = '.ogygia-release-site';
const markerContents = 'Ogygia generated release website v1\n';
const version = '0.2.0-alpha.4';
export const downloadEnvironment = Object.freeze({
  windows: 'OGYGIA_DOWNLOAD_WINDOWS_URL',
  deployment: 'OGYGIA_DOWNLOAD_DEPLOYMENT_URL',
  notices: 'OGYGIA_DOWNLOAD_NOTICES_URL',
  checksums: 'OGYGIA_DOWNLOAD_CHECKSUMS_URL',
});
const platformIds = ['windows', 'deployment', 'resources', 'linux', 'android'];
const zipAssetIds = ['windows', 'deployment', 'notices'];

export function publicChecksumContents(assets) {
  const zipAssets = zipAssetIds.map(id => assets.find(asset => asset.id === id));
  if (zipAssets.some(asset => !asset || asset.bytes === null || !asset.sha256)) return null;
  return zipAssets.sort((first, second) => first.filename < second.filename ? -1 : first.filename > second.filename ? 1 : 0)
    .map(asset => `${asset.sha256.toLowerCase()}  ${asset.filename}\n`).join('');
}

function check(condition, message) {
  if (!condition) throw new Error(message);
}

function textValue(value, field) {
  check(typeof value === 'string' && value.length > 0 && value.length <= 120 && !/\p{Cc}/u.test(value), `Invalid ${field}.`);
  return value;
}

export function safeDownloadUrl(value, field) {
  if (value === undefined || value === '') return null;
  check(typeof value === 'string' && value.length <= 4096 && !/[\s\\\p{Cc}]/u.test(value), `Unsafe download URL in ${field}.`);
  let decoded;
  try { decoded = decodeURIComponent(value); } catch { throw new Error(`Unsafe download URL in ${field}.`); }
  check(!/\p{Cc}/u.test(decoded), `Unsafe download URL in ${field}.`);
  let url;
  try { url = new URL(value); } catch { throw new Error(`Unsafe download URL in ${field}.`); }
  const host = url.hostname.toLowerCase();
  // File-page URLs can include a public fragment (for example, a decryption key).
  // Only public DNS hostnames are accepted; no local hosts or IP literals.
  check(url.protocol === 'https:' && !url.username && !url.password && (url.port === '' || url.port === '443')
    && host.length <= 253 && host.includes('.') && !/^[\d.]+$/.test(host) && !host.includes(':')
    && host.split('.').every(label => /^[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?$/.test(label))
    && !/(?:^|\.)(?:localhost|local|internal|lan|home|home\.arpa|test|invalid|example|onion)$/.test(host)
    && !/(?:^|\.)(?:example\.(?:com|org|net))$/.test(host), `Unsafe download URL in ${field}.`);
  return url.href;
}

export function validateManifest(input, environment = {}, requireDownloads = false) {
  check(input && typeof input === 'object' && !Array.isArray(input), 'Manifest must be a JSON object.');
  check(input.version === version, `Manifest version must be ${version}.`);
  const sourceCommit = input.sourceCommit ?? null;
  check(sourceCommit === null || (typeof sourceCommit === 'string' && /^[a-f\d]{40}$/i.test(sourceCommit)), 'Invalid sourceCommit: use the full 40-character Git commit.');
  check(Array.isArray(input.platforms) && input.platforms.length === platformIds.length, 'Manifest must describe all five platforms.');
  const seenPlatforms = new Set();
  const platforms = input.platforms.map(platform => {
    check(platform && platformIds.includes(platform.id) && !seenPlatforms.has(platform.id), 'Invalid or duplicate platform.');
    seenPlatforms.add(platform.id);
    const expectedStatus = ['linux', 'android'].includes(platform.id) ? 'deferred' : 'release';
    check(platform.status === expectedStatus, `Invalid status for platform ${platform.id}.`);
    return { id: platform.id, title: textValue(platform.title, 'platform title'), status: expectedStatus };
  });
  check(Array.isArray(input.assets) && input.assets.length === Object.keys(downloadEnvironment).length, 'Manifest must contain exactly four release assets.');
  const seenAssets = new Set();
  const seenFilenames = new Set();
  const assets = input.assets.map(asset => {
    check(asset && Object.hasOwn(downloadEnvironment, asset.id) && !seenAssets.has(asset.id), 'Unknown or duplicate release asset.');
    seenAssets.add(asset.id);
    check(typeof asset.filename === 'string' && /^[a-z\d][a-z\d._-]{0,179}$/i.test(asset.filename) && !asset.filename.includes('..')
      && !seenFilenames.has(asset.filename.toLowerCase()), `Invalid or duplicate filename for ${asset.id}.`);
    seenFilenames.add(asset.filename.toLowerCase());
    const expectedFilename = asset.id === 'checksums' ? 'SHA256SUMS' : `Ogygia-${version}-${{ windows: 'windows-x64', deployment: 'deployment', notices: 'notices' }[asset.id]}.zip`;
    check(asset.filename === expectedFilename, `Filename does not match version and asset ${asset.id}.`);
    const expectedPlatform = ['windows', 'deployment'].includes(asset.id) ? asset.id : 'resources';
    check(asset.platform === expectedPlatform, `Invalid platform for asset ${asset.id}.`);
    const bytes = asset.bytes ?? null;
    const sha256 = asset.sha256 ?? null;
    check(bytes === null || (Number.isSafeInteger(bytes) && bytes > 0), `Invalid byte count for ${asset.id}.`);
    check(sha256 === null || (typeof sha256 === 'string' && /^[a-f\d]{64}$/i.test(sha256)), `Invalid SHA256 for ${asset.id}.`);
    const suppliedUrl = environment[downloadEnvironment[asset.id]];
    const url = asset.id === 'checksums' && suppliedUrl === '/SHA256SUMS' ? suppliedUrl
      : safeDownloadUrl(suppliedUrl, downloadEnvironment[asset.id]);
    const ready = Boolean(sourceCommit && bytes !== null && sha256 && url);
    if (requireDownloads) check(ready, `Final build requires sourceCommit, bytes, SHA256 and ${downloadEnvironment[asset.id]} for ${asset.id}.`);
    // Whitelist the emitted fields. Unknown manifest fields and environment values
    // cannot become public output, even when supplied by the build environment.
    return { id: asset.id, title: textValue(asset.title, 'asset title'), platform: expectedPlatform,
      filename: asset.filename, bytes, sha256: sha256?.toLowerCase() ?? null, url: ready ? url : null, ready };
  });
  const checksumContents = publicChecksumContents(assets);
  const checksumAsset = assets.find(asset => asset.id === 'checksums');
  if (checksumContents !== null) {
    const generatedBytes = Buffer.byteLength(checksumContents, 'utf8');
    const generatedSha256 = createHash('sha256').update(checksumContents, 'utf8').digest('hex');
    check(checksumAsset.bytes === null || checksumAsset.bytes === generatedBytes, 'Checksum asset byte count does not match the generated public SHA256SUMS.');
    check(checksumAsset.sha256 === null || checksumAsset.sha256 === generatedSha256, 'Checksum asset SHA256 does not match the generated public SHA256SUMS.');
  } else {
    checksumAsset.ready = false;
    checksumAsset.url = null;
  }
  return { version, sourceCommit: sourceCommit?.toLowerCase() ?? null, platforms, assets, final: requireDownloads };
}

function descendant(candidate, ancestor) {
  const relative = path.relative(ancestor, candidate);
  return relative !== '' && !relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative);
}

async function checkOutput(output) {
  check(output !== path.parse(output).root && output !== repository && output !== directory && !descendant(repository, output), 'Output cannot replace the repository or a parent directory.');
  // Repository output must stay under a known ignored build directory. This
  // also prevents accidental replacement of source, private data or .git.
  if (descendant(output, repository)) {
    const relative = path.relative(repository, output).split(path.sep);
    check((['.build', 'artifacts', 'dist', 'test-results'].includes(relative[0]) && relative.length > 1)
      || (relative[0] === 'website' && relative[1] === 'dist'), 'Output inside the repository must use an ignored build directory.');
  }
  for (let current = output; current !== path.dirname(current); current = path.dirname(current)) {
    const state = await lstat(current).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
    check(!state?.isSymbolicLink(), 'Output path must not contain symbolic links.');
  }
  const state = await lstat(output).catch(error => { if (error.code === 'ENOENT') return null; throw error; });
  if (!state) return false;
  check(state.isDirectory(), 'Output must be a directory.');
  if ((await readdir(output)).length === 0) return true;
  const existingMarker = await readFile(path.join(output, marker), 'utf8').catch(() => null);
  check(existingMarker === markerContents, 'Refusing to replace a nonempty directory not created by this builder.');
  return true;
}

export async function buildWebsite({ manifestPath, outputPath, requireDownloads = false, previewPrivacy = false, environment = process.env }) {
  const input = JSON.parse(await readFile(path.resolve(manifestPath), 'utf8'));
  const release = validateManifest(input, environment, requireDownloads);
  check(!previewPrivacy || !requireDownloads, '--preview-privacy is only available for local preview builds.');
  check(!previewPrivacy || !['production','deploy-preview','branch-deploy'].includes(environment.CONTEXT),
    '--preview-privacy cannot publish drafts in a hosted build context.');
  const documents = Object.fromEntries(await Promise.all(['en','hu'].map(async language =>
    [language, await readFile(path.join(directory, `privacy.${language}.md`), 'utf8')])));
  const privacyApproved = environment.OGYGIA_PRIVACY_APPROVED === 'true';
  check(!privacyApproved || privacyComplete(documents), 'Privacy pages require HU/EN text.');
  const privacy = previewPrivacy || privacyApproved;
  const analytics = analyticsConfig(environment);
  check(!analytics || privacy, 'Analytics requires approved privacy pages, or --preview-privacy for local review.');
  const output = path.resolve(outputPath);
  // Complete validation and source reads before creating or replacing anything.
  const hadOutput = await checkOutput(output);
  const options = {analytics, privacy};
  const search = release.final && !['deploy-preview', 'branch-deploy'].includes(environment.CONTEXT);
  const routes = languageRouteMap({ privacy, search });
  const discovery = search ? Object.entries(routes.origins).flatMap(([language, origin]) =>
    Object.entries(searchFiles(origin)).map(([file, body]) => [`${language}/${file}`, body])) : [];
  const pages = [['index.html', renderRoot(release, options)], ['en/index.html', renderPage(release, 'en', options)], ['hu/index.html', renderPage(release, 'hu', options)]];
  if (privacy) {
    const privacyOptions = {final: release.final, analytics, draft: !privacyApproved};
    pages.push(['privacy.html', renderPrivacy(documents.en, 'en', {...privacyOptions, root:true})],
      ...['en','hu'].map(language => [`${language}/privacy.html`, renderPrivacy(documents[language], language, privacyOptions)]));
  }
  const checksumContents = publicChecksumContents(release.assets);
  const staticFiles = await Promise.all(['styles.css', 'site.js', ...(analytics ? ['consent.js','analytics.js','analytics.css'] : [])].map(async filename => [filename, await readFile(path.join(directory, filename))]));
  const brandFiles = ['ogygia-lockup.svg', 'ogygia-mark.svg'];
  const brand = await Promise.all(brandFiles.map(async filename => [filename, await readFile(path.join(repository, 'ogygia/static/brand', filename))]));
  for (const [filename, source] of [
    ['code.txt', 'LICENSE'], ['artwork.txt', 'licenses/Ogygia-artwork.txt'],
    ['outfit.txt', 'packaging/licenses/Outfit-OFL.txt'],
  ]) staticFiles.push([filename, await readFile(path.join(repository, source))]);
  const socialImage = await readFile(path.join(directory, 'assets/ogygia-social-preview.png'));
  await mkdir(path.dirname(output), { recursive: true });
  const staging = await mkdtemp(path.join(path.dirname(output), '.ogygia-site-stage-'));
  let backup;
  try {
    await Promise.all(['assets', 'en', 'hu'].map(name => mkdir(path.join(staging, name))));
    await Promise.all([
      ...[...pages, ...discovery].map(([filename, body]) => writeFile(path.join(staging, filename), body)),
      writeFile(path.join(staging, 'language-routes.json'), `${JSON.stringify(routes, null, 2)}\n`),
      writeFile(path.join(staging, 'release.json'), `${JSON.stringify(release, null, 2)}\n`),
      ...(checksumContents === null ? [] : [writeFile(path.join(staging, 'SHA256SUMS'), checksumContents, 'utf8')]),
      writeFile(path.join(staging, marker), markerContents),
      ...staticFiles.map(([filename, contents]) => writeFile(path.join(staging, filename), contents)),
      ...brand.map(([filename, contents]) => writeFile(path.join(staging, 'assets', filename), contents)),
      writeFile(path.join(staging, 'assets/ogygia-social-preview.png'), socialImage),
    ]);
    if (hadOutput) {
      backup = `${staging}-previous`;
      await rename(output, backup);
    }
    try { await rename(staging, output); }
    catch (error) { if (backup) await rename(backup, output); backup = undefined; throw error; }
    if (backup) await rm(backup, { recursive: true });
  } finally {
    await rm(staging, { recursive: true, force: true });
  }
  return { output, final: requireDownloads, downloads: release.assets.filter(asset => asset.ready).length };
}

function argumentsFrom(argv) {
  const options = {};
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === '--require-downloads') { check(!options.requireDownloads, 'Duplicate --require-downloads.'); options.requireDownloads = true; }
    else if (argument === '--preview-privacy') { check(!options.previewPrivacy, 'Duplicate --preview-privacy.'); options.previewPrivacy = true; }
    else if (['--manifest', '--output'].includes(argument)) {
      const key = argument === '--manifest' ? 'manifestPath' : 'outputPath';
      check(!options[key] && argv[index + 1] && !argv[index + 1].startsWith('--'), `Missing or duplicate ${argument}.`);
      options[key] = argv[++index];
    } else throw new Error(`Unknown build argument: ${argument}`);
  }
  check(options.manifestPath && options.outputPath, 'Usage: node website/build.mjs --manifest <json> --output <ignored-directory> [--require-downloads | --preview-privacy]');
  return options;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const result = await buildWebsite(argumentsFrom(process.argv.slice(2)));
    console.log(`Built ${result.final ? 'final' : 'preview'} release website (${result.downloads}/4 downloads) in ${result.output}`);
  } catch (error) {
    // Never print raw environment values, manifest contents or URL credentials.
    console.error(`Release website build failed: ${error instanceof SyntaxError ? 'Invalid manifest JSON.' : error.message}`);
    process.exitCode = 1;
  }
}
