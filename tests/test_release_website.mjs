import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { lstat, mkdir, mkdtemp, readFile, readdir, rm, symlink, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { after, test } from 'node:test';
import { buildWebsite, downloadEnvironment, publicChecksumContents, safeDownloadUrl, validateManifest } from '../website/build.mjs';
import { privacyComplete, renderPrivacy } from '../website/privacy.mjs';
import { languageRouteMap } from '../website/routing.mjs';
import { netlifyRedirects, writeNetlifyRedirects } from '../website/netlify-routes.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const template = JSON.parse(await readFile(path.join(root, 'website/release-manifest.json'), 'utf8'));
await mkdir(path.join(root, '.build'), { recursive: true });
const temporary = await mkdtemp(path.join(root, '.build', 'release-website-test-'));
let sequence = 0;

after(async () => {
  assert.equal(path.dirname(temporary), path.join(root, '.build'));
  await rm(temporary, { recursive: true, force: true });
});

function fixture() {
  const manifest = structuredClone(template);
  manifest.sourceCommit = 'a'.repeat(40);
  const environment = {};
  for (const asset of manifest.assets) {
    if (asset.id !== 'checksums') {
      const content = `Generated test fixture: ${asset.id}`;
      asset.bytes = Buffer.byteLength(content);
      asset.sha256 = createHash('sha256').update(content).digest('hex');
    }
    environment[downloadEnvironment[asset.id]] = `https://downloads.ogygia.org/file/${asset.filename}#public-fragment`;
  }
  const checksumContents = ['deployment', 'notices', 'windows'].map(id => {
    const asset = manifest.assets.find(item => item.id === id);
    return `${asset.sha256}  ${asset.filename}\n`;
  }).join('');
  const checksums = manifest.assets.find(asset => asset.id === 'checksums');
  checksums.bytes = Buffer.byteLength(checksumContents);
  checksums.sha256 = createHash('sha256').update(checksumContents).digest('hex');
  return { manifest, environment };
}

async function build(manifest, environment = {}, options = {}) {
  const base = path.join(temporary, `case-${++sequence}`);
  await mkdir(base);
  const manifestPath = path.join(base, 'manifest.json');
  const outputPath = path.join(base, 'site');
  await writeFile(manifestPath, JSON.stringify(manifest));
  const result = await buildWebsite({ manifestPath, outputPath, environment, ...options });
  return { ...result, manifestPath, outputPath };
}

async function filesIn(directory, prefix = '') {
  const names = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const name = prefix + entry.name;
    if (entry.isDirectory()) names.push(...await filesIn(path.join(directory, entry.name), `${name}/`));
    else names.push(name);
  }
  return names.sort();
}

test('tracked preview builds without fabricated release metadata or active download links', async () => {
  const result = await build(template);
  assert.equal(result.downloads, 0);
  const html = await readFile(path.join(result.outputPath, 'en/index.html'), 'utf8');
  assert.equal((html.match(/aria-disabled="true"/g) || []).length, 4);
  assert.doesNotMatch(html, /target="_blank"/);
  assert.doesNotMatch(html, /[a-f0-9]{64}/);
  assert.equal(JSON.parse(await readFile(path.join(result.outputPath, 'release.json'), 'utf8')).sourceCommit, null);
  assert.deepEqual(await filesIn(result.outputPath), [
    '.ogygia-release-site', 'artwork.txt', 'assets/ogygia-lockup.svg', 'assets/ogygia-mark.svg', 'assets/ogygia-social-preview.png', 'code.txt', 'en/index.html', 'hu/index.html', 'index.html', 'language-routes.json', 'outfit.txt', 'release.json', 'site.js', 'styles.css',
  ]);
});

test('final build exposes exact metadata, public URL fragments, full copyable hashes and approved brand bytes', async () => {
  const { manifest, environment } = fixture();
  environment.OGYGIA_DOWNLOAD_WINDOWS_URL = 'https://mega.nz/file/AbCdEf#public_key-_123';
  const result = await build(manifest, environment, { requireDownloads: true });
  assert.equal(result.downloads, 4);
  const emitted = JSON.parse(await readFile(path.join(result.outputPath, 'release.json'), 'utf8'));
  const html = await readFile(path.join(result.outputPath, 'en/index.html'), 'utf8');
  assert.ok(html.includes('ALPHA 4'));
  assert.equal(emitted.final, true);
  for (const [file, original] of [['code.txt', 'LICENSE'], ['artwork.txt', 'licenses/Ogygia-artwork.txt'], ['outfit.txt', 'packaging/licenses/Outfit-OFL.txt']]) {
    assert.deepEqual(await readFile(path.join(result.outputPath, file)), await readFile(path.join(root, original)));
    for (const lang of ['en', 'hu']) {
      assert.ok((await readFile(path.join(result.outputPath, lang, 'index.html'), 'utf8')).includes(`href="../${file}"`));
    }
  }
  assert.equal(emitted.sourceCommit, manifest.sourceCommit);
  assert.equal((html.match(/target="_blank" rel="noopener noreferrer"/g) || []).length, 5);
  assert.equal((html.match(/<textarea /g) || []).length, 4);
  for (const asset of emitted.assets) {
    assert.equal(asset.bytes, manifest.assets.find(item => item.id === asset.id).bytes);
    assert.ok(html.includes(`>${asset.sha256}</textarea>`));
    assert.ok(html.includes(asset.filename));
    assert.equal(asset.url, environment[downloadEnvironment[asset.id]]);
  }
  for (const filename of ['ogygia-lockup.svg', 'ogygia-mark.svg']) {
    assert.deepEqual(await readFile(path.join(result.outputPath, 'assets', filename)), await readFile(path.join(root, 'ogygia/static/brand', filename)));
  }
  assert.match(html, /connect-src 'none'/);
  assert.match(html, /<html lang="en">/);
});

test('the public output contains only selected manifest fields and the four allowlisted environment values', async () => {
  const { manifest, environment } = fixture();
  const sentinel = 'PRIVATE_VALUE_MUST_NEVER_REACH_THE_SITE';
  manifest.privateDeployment = sentinel;
  manifest.platforms[0].internalHostname = sentinel;
  manifest.assets[0].managementToken = sentinel;
  environment.OGYGIA_ADMIN_TOKEN = sentinel;
  environment.OGYGIA_DOWNLOAD_EXTRA_URL = `https://downloads.ogygia.org/${sentinel}`;
  environment.UNRELATED_PRIVATE_VALUE = sentinel;
  const result = await build(manifest, environment, { requireDownloads: true });
  for (const filename of await filesIn(result.outputPath)) {
    assert.ok(!(await readFile(path.join(result.outputPath, filename), 'utf8')).includes(sentinel), filename);
  }
  const keys = Object.keys(JSON.parse(await readFile(path.join(result.outputPath, 'release.json'), 'utf8'))).sort();
  assert.deepEqual(keys, ['assets', 'final', 'platforms', 'sourceCommit', 'version']);
});

test('legacy source environment values are never read and source artifacts or platforms are rejected', async () => {
  const { manifest, environment } = fixture();
  const privateUrl = 'https://downloads.ogygia.org/PRIVATE_SOURCE_MUST_NOT_APPEAR/source.zip';
  let sourceReads = 0;
  Object.defineProperty(environment, 'OGYGIA_DOWNLOAD_SOURCE_URL', { enumerable: true, get() { sourceReads += 1; return privateUrl; } });
  assert.deepEqual(Object.keys(downloadEnvironment), ['windows', 'deployment', 'notices', 'checksums']);
  const result = await build(manifest, environment, { requireDownloads: true });
  assert.equal(sourceReads, 0);
  const legacyFilename = `Ogygia-${manifest.version}-source.zip`;
  for (const filename of await filesIn(result.outputPath)) {
    const contents = await readFile(path.join(result.outputPath, filename), 'utf8');
    assert.ok(!contents.includes(privateUrl), filename);
    assert.ok(!contents.includes(legacyFilename), filename);
  }
  const oldSource = { ...manifest.assets[2], id: 'source', platform: 'source', filename: legacyFilename };
  for (const inject of [
    input => { input.assets.push(oldSource); },
    input => { input.assets[2] = oldSource; },
    input => { input.platforms[2] = { id: 'source', title: 'Legacy private artifact', status: 'release' }; },
  ]) {
    const legacy = structuredClone(manifest);
    inject(legacy);
    assert.throws(() => validateManifest(legacy, environment, false));
    assert.throws(() => validateManifest(legacy, environment, true));
  }
  const emitted = JSON.parse(await readFile(path.join(result.outputPath, 'release.json'), 'utf8'));
  assert.deepEqual(emitted.assets.map(asset => asset.id), ['windows', 'deployment', 'notices', 'checksums']);
  assert.ok(emitted.platforms.every(platform => platform.id !== 'source'));
});

test('the generated checksum download contains exactly the three public ZIPs and matches its published metadata', async () => {
  const { manifest, environment } = fixture();
  environment.OGYGIA_DOWNLOAD_CHECKSUMS_URL = 'https://downloads.ogygia.org/SHA256SUMS';
  const result = await build(manifest, environment, { requireDownloads: true });
  const contents = await readFile(path.join(result.outputPath, 'SHA256SUMS'));
  assert.equal(contents.includes(13), false, 'The checksum file uses deterministic LF line endings.');
  const lines = contents.toString('utf8').trimEnd().split('\n');
  assert.equal(lines.length, 3);
  for (const [index, id] of ['deployment', 'notices', 'windows'].entries()) {
    const asset = manifest.assets.find(item => item.id === id);
    assert.equal(lines[index], `${asset.sha256}  ${asset.filename}`);
  }
  assert.equal(contents.at(-1), 10);
  assert.equal(publicChecksumContents([...manifest.assets].reverse()), contents.toString('utf8'));
  const checksums = manifest.assets.find(asset => asset.id === 'checksums');
  assert.equal(contents.byteLength, checksums.bytes);
  assert.equal(createHash('sha256').update(contents).digest('hex'), checksums.sha256);
  const outputFiles = await filesIn(result.outputPath);
  assert.deepEqual(outputFiles.filter(filename => !filename.includes('/')), ['.ogygia-release-site', 'SHA256SUMS', 'artwork.txt', 'code.txt', 'index.html', 'language-routes.json', 'outfit.txt', 'release.json', 'site.js', 'styles.css']);
});

test('checksum metadata mismatches fail before replacing a working output', async () => {
  const { manifest, environment } = fixture();
  const result = await build(manifest, environment, { requireDownloads: true });
  const before = await readFile(path.join(result.outputPath, 'SHA256SUMS'));
  const releaseBefore = await readFile(path.join(result.outputPath, 'release.json'));
  for (const field of ['bytes', 'sha256']) {
    const mismatch = structuredClone(manifest);
    const asset = mismatch.assets.find(item => item.id === 'checksums');
    asset[field] = field === 'bytes' ? asset.bytes + 1 : '0'.repeat(64);
    assert.throws(() => validateManifest(mismatch, environment, false), /does not match the generated public SHA256SUMS/);
    await writeFile(result.manifestPath, JSON.stringify(mismatch));
    await assert.rejects(buildWebsite({ manifestPath: result.manifestPath, outputPath: result.outputPath, environment, requireDownloads: true }), /does not match the generated public SHA256SUMS/);
    assert.deepEqual(await readFile(path.join(result.outputPath, 'SHA256SUMS')), before);
    assert.deepEqual(await readFile(path.join(result.outputPath, 'release.json')), releaseBefore);
  }
});

test('preview only emits checksum bytes when all three ZIP metadata records are complete', async () => {
  const { manifest, environment } = fixture();
  const incomplete = structuredClone(manifest);
  incomplete.assets.find(asset => asset.id === 'windows').sha256 = null;
  const partial = await build(incomplete, environment);
  assert.equal(partial.downloads, 2);
  await assert.rejects(lstat(path.join(partial.outputPath, 'SHA256SUMS')), { code: 'ENOENT' });
  const release = JSON.parse(await readFile(path.join(partial.outputPath, 'release.json'), 'utf8'));
  assert.equal(release.assets.find(asset => asset.id === 'checksums').ready, false);
  assert.equal(release.assets.find(asset => asset.id === 'checksums').url, null);
  const checksums = manifest.assets.find(asset => asset.id === 'checksums');
  checksums.bytes = null;
  checksums.sha256 = null;
  const completeZips = await build(manifest, environment);
  assert.equal(completeZips.downloads, 3);
  assert.equal(await readFile(path.join(completeZips.outputPath, 'SHA256SUMS'), 'utf8'), publicChecksumContents(manifest.assets));
});

test('manifest-controlled text and URL attributes cannot inject HTML', async () => {
  const { manifest, environment } = fixture();
  manifest.assets[0].title = '<script>window.owned=true</script>"&';
  manifest.platforms[0].title = '<img src=x onerror=alert(1)>';
  environment.OGYGIA_DOWNLOAD_WINDOWS_URL = 'https://downloads.ogygia.org/file?id=one&name=%22%3E%3Cscript%3E#key';
  const result = await build(manifest, environment, { requireDownloads: true });
  const html = await readFile(path.join(result.outputPath, 'hu/index.html'), 'utf8');
  assert.doesNotMatch(html, /<script>window|<img src=x/);
  assert.ok(html.includes('&lt;script&gt;'));
  assert.ok(html.includes('&amp;name='));
});

test('HTTPS file pages and fragments are accepted; unsafe and placeholder URLs fail without echoing values', () => {
  for (const value of ['https://mega.nz/file/public#public-key', 'https://downloads.ogygia.org/files/a.zip?download=1#checksum', 'https://files.public-assets.org:443/notices.zip']) {
    assert.ok(safeDownloadUrl(value, 'fixture').startsWith('https://'));
  }
  const unsafe = [
    'http://downloads.ogygia.org/file', 'javascript:alert(1)', 'data:text/plain,hello', '//downloads.ogygia.org/file',
    'https://user:PRIVATE_PASSWORD@downloads.ogygia.org/file', 'https://localhost/file', 'https://intranet/file',
    'https://127.0.0.1/file', 'https://2130706433/file', 'https://10.0.0.4/file', 'https://[::1]/file', 'https://[2001:db8::1]/file',
    'https://server.internal/file', 'https://host.local/file', 'https://host.home.arpa/file', 'https://host.test/file',
    'https://example.com/file', 'https://files.example.org/file', 'https://downloads.ogygia.org:8443/file',
    'https://downloads.ogygia.org/file\nAuthorization:PRIVATE_SECRET', 'https://downloads.ogygia.org/%0d%0aPRIVATE_SECRET',
    'https://downloads.ogygia.org/%c2%85PRIVATE_SECRET', 'https://downloads.ogygia.org/\u0085PRIVATE_SECRET', 'https://downloads.ogygia.org/%ZZ',
    'https:\\downloads.ogygia.org\file', ' https://downloads.ogygia.org/file', 'https://downloads.ogygia.org/file name',
  ];
  for (const value of unsafe) {
    assert.throws(() => safeDownloadUrl(value, 'fixture'), error => error.message === 'Unsafe download URL in fixture.', value);
  }
});

test('malformed metadata and platform/download drift fail in both preview and final mode', () => {
  const cases = [
    m => { m.version = '9.8.7-alpha.6'; },
    m => { m.sourceCommit = 'short-commit'; },
    m => { m.sourceCommit = 'g'.repeat(40); },
    m => { m.assets[0].filename = '../private.env'; },
    m => { m.assets[0].filename = 'Ogygia-9.8.7-alpha.6-windows-x64.zip'; },
    m => { m.assets[0].filename = 'Ogygia-0.2.0-alpha.4-windows-x64.zip\n'; },
    m => { m.assets[0].bytes = -1; },
    m => { m.assets[0].bytes = 1.5; },
    m => { m.assets[0].bytes = Number.MAX_SAFE_INTEGER + 1; },
    m => { m.assets[0].sha256 = '0'.repeat(63); },
    m => { m.assets[0].sha256 = 'x'.repeat(64); },
    m => { m.assets[0].platform = 'android'; },
    m => { m.assets[0].title = 'Control\u0000character'; },
    m => { m.assets[1].id = 'windows'; },
    m => { m.assets[0].id = 'android'; },
    m => { m.assets.pop(); },
    m => { m.platforms[0].id = 'unrecognized'; },
    m => { m.platforms[3].status = 'release'; },
    m => { m.platforms[1].id = m.platforms[0].id; },
  ];
  for (const mutate of cases) {
    const { manifest, environment } = fixture();
    mutate(manifest);
    assert.throws(() => validateManifest(manifest, environment, false));
    assert.throws(() => validateManifest(manifest, environment, true));
  }
});

test('every required URL and identity field is mandatory in final mode', () => {
  for (const field of ['sourceCommit', ...Object.values(downloadEnvironment)]) {
    const { manifest, environment } = fixture();
    if (field === 'sourceCommit') manifest.sourceCommit = null;
    else delete environment[field];
    assert.throws(() => validateManifest(manifest, environment, true), /Final build requires/);
    assert.ok(validateManifest(manifest, environment, false).assets.some(asset => !asset.ready));
  }
  for (const field of ['bytes', 'sha256']) {
    for (const assetId of Object.keys(downloadEnvironment)) {
      const { manifest, environment } = fixture();
      manifest.assets.find(asset => asset.id === assetId)[field] = null;
      assert.throws(() => validateManifest(manifest, environment, true), /Final build requires/);
    }
  }
});

test('failed final validation leaves previous output byte-for-byte intact and creates no staging output', async () => {
  const { manifest, environment } = fixture();
  const result = await build(manifest, environment, { requireDownloads: true });
  const filenames = await filesIn(result.outputPath);
  const before = await Promise.all(filenames.map(filename => readFile(path.join(result.outputPath, filename))));
  const siblings = await readdir(path.dirname(result.outputPath));
  for (const changes of [
    { environment: { ...environment, OGYGIA_DOWNLOAD_NOTICES_URL: undefined } },
    { environment: { ...environment, OGYGIA_DOWNLOAD_WINDOWS_URL: 'https://PRIVATE_TOKEN@localhost/file' } },
  ]) {
    await assert.rejects(buildWebsite({ manifestPath: result.manifestPath, outputPath: result.outputPath, requireDownloads: true, ...changes }));
    assert.deepEqual(await filesIn(result.outputPath), filenames);
    assert.deepEqual(await Promise.all(filenames.map(filename => readFile(path.join(result.outputPath, filename)))), before);
    assert.deepEqual(await readdir(path.dirname(result.outputPath)), siblings);
  }
  const missingOutput = path.join(temporary, 'must-not-be-created', 'site');
  await assert.rejects(buildWebsite({ manifestPath: result.manifestPath, outputPath: missingOutput, requireDownloads: true, environment: {} }));
  await assert.rejects(lstat(path.dirname(missingOutput)), { code: 'ENOENT' });
});

test('valid repeated builds deterministically replace only generated output', async () => {
  const { manifest, environment } = fixture();
  const result = await build(manifest, environment, { requireDownloads: true });
  const before = await readFile(path.join(result.outputPath, 'index.html'));
  await writeFile(path.join(result.outputPath, 'obsolete.txt'), 'must be removed');
  await buildWebsite({ manifestPath: result.manifestPath, outputPath: result.outputPath, requireDownloads: true, environment });
  assert.deepEqual(await readFile(path.join(result.outputPath, 'index.html')), before);
  await assert.rejects(lstat(path.join(result.outputPath, 'obsolete.txt')), { code: 'ENOENT' });
  assert.ok(!(await readdir(path.dirname(result.outputPath))).some(name => name.startsWith('.ogygia-site-stage-')));
});

test('output safety refuses foreign content, tracked source paths and directory links', async t => {
  const result = await build(template);
  const foreign = path.join(temporary, 'foreign');
  await mkdir(foreign);
  await writeFile(path.join(foreign, 'keep.txt'), 'keep');
  await assert.rejects(buildWebsite({ manifestPath: result.manifestPath, outputPath: foreign, environment: {} }), /Refusing to replace/);
  assert.equal(await readFile(path.join(foreign, 'keep.txt'), 'utf8'), 'keep');
  for (const outputPath of [root, path.dirname(root), path.join(root, 'website'), path.join(root, 'website/source-output'), path.join(root, '.git/site')]) {
    await assert.rejects(buildWebsite({ manifestPath: result.manifestPath, outputPath, environment: {} }), /Output/);
  }
  const link = path.join(temporary, 'linked');
  try { await symlink(foreign, link, process.platform === 'win32' ? 'junction' : 'dir'); }
  catch (error) { if (['EPERM', 'EACCES'].includes(error.code)) { t.diagnostic('Directory-link creation unavailable on this host.'); return; } throw error; }
  await assert.rejects(buildWebsite({ manifestPath: result.manifestPath, outputPath: path.join(link, 'nested'), environment: {} }), /symbolic links/);
});

test('CLI final guard and argument errors fail without publishing environment secrets', async () => {
  const result = await build(template);
  const environment = { ...process.env, OGYGIA_DOWNLOAD_WINDOWS_URL: 'https://PRIVATE_PASSWORD@localhost/private', UNRELATED_SECRET: 'PRIVATE_ENV_VALUE' };
  const processResult = spawnSync(process.execPath, ['website/build.mjs', '--manifest', result.manifestPath, '--output', path.join(temporary, 'cli-site'), '--require-downloads'], {
    cwd: root, env: environment, encoding: 'utf8', timeout: 10000,
  });
  assert.equal(processResult.status, 1);
  assert.doesNotMatch(processResult.stderr, /PRIVATE_PASSWORD|PRIVATE_ENV_VALUE|localhost/);
  await assert.rejects(lstat(path.join(temporary, 'cli-site')), { code: 'ENOENT' });
  for (const args of [[], ['--manifest'], ['--invalid'], ['--manifest', result.manifestPath, '--manifest', result.manifestPath]]) {
    const failed = spawnSync(process.execPath, ['website/build.mjs', ...args], { cwd: root, encoding: 'utf8', timeout: 10000 });
    assert.equal(failed.status, 1);
  }
});

test('domain root rewrites select complete static language pages without redirects or catch-all routes', async () => {
  const { manifest, environment } = fixture();
  const result = await build(manifest, environment, { requireDownloads: true });
  const routeMap = JSON.parse(await readFile(path.join(result.outputPath, 'language-routes.json'), 'utf8'));
  const outputFiles = await filesIn(result.outputPath);
  assert.equal(routeMap.schema_version, 1);
  assert.equal(routeMap.default_language, 'en');
  assert.equal(routeMap.routes.length, 12);
  for (const [language, origin] of [['en', 'https://ogygia.vargajoe.eu'], ['hu', 'https://ogygia.vargajoe.hu']]) {
    assert.equal(routeMap.origins[language], origin);
    for (const requestPath of ['/', '/index.html']) {
      const matches = routeMap.routes.filter(route => route.origin === origin && route.path === requestPath);
      assert.equal(matches.length, 1);
      const route = matches[0];
      assert.equal(route.kind, 'rewrite');
      assert.equal(route.status, 200);
      assert.equal(route.target, `/${language}/`);
      const html = await readFile(path.join(result.outputPath, route.target.slice(1), 'index.html'), 'utf8');
      assert.ok(html.includes(`<html lang="${language}">`));
      assert.ok(html.includes('id="hero-title"'));
      assert.ok(html.includes(`>${manifest.version}</span>`));
      assert.ok(html.includes(`rel="canonical" href="${origin}/"`));
      assert.ok(html.includes(`property="og:url" content="${origin}/"`));
      assert.doesNotMatch(html, /redirect\.js|location\.replace|http-equiv="refresh"/);
      for (const [, resource] of html.matchAll(/(?:href|src)="([^"]+)"/g)) {
        if (resource.startsWith('https://') || resource.startsWith('#')) continue;
        const url = new URL(resource, `${origin}${requestPath}`);
        assert.ok(outputFiles.includes(url.pathname.slice(1)), `${origin}${requestPath}: missing resource ${resource}`);
      }
    }
  }
  assert.deepEqual(routeMap.preserve_paths, ['/en', '/hu', '/en/', '/hu/', '/en/index.html', '/hu/index.html']);
  assert.ok(!routeMap.routes.some(route => route.path.includes('*')));
  assert.ok(!outputFiles.includes('redirect.js'));
});

test('both standalone languages share release identity, have stable local switches and complete static resource paths', async () => {
  const { manifest, environment } = fixture();
  const result = await build(manifest, environment, { requireDownloads: true });
  const files = await filesIn(result.outputPath);
  for (const language of ['en', 'hu']) {
    const origin = `https://ogygia.vargajoe.${language === 'hu' ? 'hu' : 'eu'}`;
    const html = await readFile(path.join(result.outputPath, language, 'index.html'), 'utf8');
    assert.ok(html.includes(`<html lang="${language}">`));
    assert.ok(html.includes(`rel="canonical" href="${origin}/"`));
    assert.ok(html.includes('hreflang="en" href="https://ogygia.vargajoe.eu/"'));
    assert.ok(html.includes('hreflang="hu" href="https://ogygia.vargajoe.hu/"'));
    assert.ok(html.includes(`href="${origin}/" lang="${language}" hreflang="${language}" aria-current="page"`));
    assert.equal((html.match(/class="copy-button"/g) || []).length, 4);
    for (const asset of manifest.assets) assert.ok(html.includes(`>${asset.sha256}</textarea>`));
    for (const match of html.matchAll(/(?:href|src)="([^"]+)"/g)) {
      const value = match[1].replaceAll('&amp;', '&');
      if (value.startsWith('https://') || value === '#') continue;
      if (value.startsWith('#')) { assert.ok(html.includes(`id="${value.slice(1)}"`), value); continue; }
      const resolved = new URL(value, `https://local.invalid/${language}/`);
      const name = resolved.pathname.slice(1) + (resolved.pathname.endsWith('/') ? 'index.html' : '');
      assert.ok(files.includes(name), `${language}: missing static resource ${name}`);
    }
  }
  const rootHtml = await readFile(path.join(result.outputPath, 'index.html'), 'utf8');
  assert.ok(rootHtml.includes('id="hero-title"'));
  assert.ok(rootHtml.includes('href="https://ogygia.vargajoe.eu/"'));
  assert.ok(rootHtml.includes('href="https://ogygia.vargajoe.hu/"'));
  assert.ok(rootHtml.includes('src="site.js"'));
  assert.doesNotMatch(rootHtml, /redirect\.js|Choose your language|language-landing/);
});

test('preview language switches and resources stay inside a local subdirectory', async () => {
  const result = await build(template);
  const files = await filesIn(result.outputPath);
  for (const filename of ['index.html', 'en/index.html', 'hu/index.html']) {
    const html = await readFile(path.join(result.outputPath, filename), 'utf8');
    const switchMarkup = html.match(/<nav class="language-switch"[^>]*>(.*?)<\/nav>/s)[1];
    for (const [, href, language] of switchMarkup.matchAll(/href="([^"]+)" lang="([^"]+)"/g)) {
      const url = new URL(href, `http://localhost:8765/preview/${filename}`);
      assert.equal(url.href, `http://localhost:8765/preview/${language}/`);
    }
    for (const [, value] of html.matchAll(/(?:href|src)="([^"]+)"/g)) {
      if (value.startsWith('https://') || value.startsWith('#')) continue;
      const url = new URL(value, `http://localhost:8765/preview/${filename}`);
      assert.ok(url.pathname.startsWith('/preview/'), `${filename}: resource escapes preview: ${value}`);
      const resource = url.pathname.slice('/preview/'.length) + (url.pathname.endsWith('/') ? 'index.html' : '');
      assert.ok(files.includes(resource), `missing preview resource: ${resource}`);
    }
  }
});

test('shared root and localized URLs expose product previews and a deployable PNG without running JavaScript', async () => {
  const { manifest, environment } = fixture();
  const result = await build(manifest, environment, { requireDownloads: true });
  const images = new Set();
  for (const [filename, language] of [['index.html', 'en'], ['en/index.html', 'en'], ['hu/index.html', 'hu']]) {
    const origin = `https://ogygia.vargajoe.${language === 'hu' ? 'hu' : 'eu'}`;
    const html = await readFile(path.join(result.outputPath, filename), 'utf8');
    const head = html.split('</head>')[0];
    const metadata = new Map([...head.matchAll(/<meta (?:property|name)="([^"]+)" content="([^"]*)">/g)].map(([, name, value]) => [name, value]));
    const title = head.match(/<title>([^<]+)<\/title>/)[1];
    assert.equal(metadata.get('og:title'), title);
    assert.equal(metadata.get('og:description'), metadata.get('description'));
    assert.ok(metadata.get('og:description').includes('.cbox'));
    assert.doesNotMatch(title, /English \/ Magyar/);
    assert.doesNotMatch(metadata.get('og:description'), /Choose English or Hungarian/);
    assert.equal(metadata.get('og:type'), 'website');
    assert.equal(metadata.get('og:url'), `${origin}/`);
    assert.equal(metadata.get('og:locale'), language === 'hu' ? 'hu_HU' : 'en_GB');
    assert.equal(metadata.get('twitter:card'), 'summary_large_image');
    assert.equal(metadata.get('twitter:title'), title);
    assert.equal(metadata.get('twitter:description'), metadata.get('description'));
    const imageUrl = new URL(metadata.get('og:image'));
    assert.equal(imageUrl.origin, origin);
    assert.equal(metadata.get('twitter:image'), imageUrl.href);
    assert.equal(metadata.get('og:image:type'), 'image/png');
    assert.ok(metadata.get('og:image:alt'));
    const image = await readFile(path.join(result.outputPath, imageUrl.pathname.slice(1)));
    assert.equal(image.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
    assert.equal(image.readUInt32BE(16), Number(metadata.get('og:image:width')));
    assert.equal(image.readUInt32BE(20), Number(metadata.get('og:image:height')));
    assert.equal(image.readUInt32BE(16), 1200);
    assert.equal(image.readUInt32BE(20), 630);
    assert.deepEqual(image, await readFile(path.join(root, 'website/assets/ogygia-social-preview.png')));
    images.add(imageUrl.href);
  }
  assert.equal(images.size, 2);
});

function analyticsEnvironment() {
  return {
    GA4_STREAM_CONFIGURED:'true', GA4_MEASUREMENT_ID:'G-SYNTHETIC01', GA4_APP_NAME:'ogygia',
    GA4_LINKER_DOMAINS:'vargajoe.hu,vargajoe.eu',
    GA4_APP_HOSTS_JSON:JSON.stringify({'ogygia.vargajoe.eu':'ogygia','ogygia.vargajoe.hu':'ogygia'}),
    OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON:JSON.stringify(['/', '/privacy'].flatMap(path =>
      ['en','hu'].map(lang => ({path,lang,title:path === '/' ? 'Home' : 'Privacy'})))),
  };
}

test('privacy drafts and analytics stay out of ordinary release output', async () => {
  const {manifest, environment} = fixture();
  const result = await build(manifest, environment, {requireDownloads:true});
  const html = await readFile(path.join(result.outputPath, 'index.html'), 'utf8');
  assert.doesNotMatch(html, /consent\.js|analytics\.js|analytics-consent|analytics-preferences|href="\/privacy"|googletagmanager/);
  assert.match(html, /connect-src 'none'/);
  assert.ok(!(await filesIn(result.outputPath)).some(name => /privacy|analytics/.test(name)));
});

test('explicit local review builds complete localized privacy pages and route metadata without publishing them', async () => {
  const {manifest, environment} = fixture();
  Object.assign(environment, analyticsEnvironment());
  const result = await build(manifest, environment, {previewPrivacy:true});
  assert.deepEqual(await readFile(path.join(result.outputPath, 'consent.js')),
    await readFile(path.join(root, 'website', 'consent.js')));
  const routes = JSON.parse(await readFile(path.join(result.outputPath, 'language-routes.json'), 'utf8'));
  for (const language of ['en','hu']) {
    const home = await readFile(path.join(result.outputPath, language, 'index.html'), 'utf8');
    const privacy = await readFile(path.join(result.outputPath, language, 'privacy.html'), 'utf8');
    for (const html of [home,privacy]) {
      assert.match(html, new RegExp(`<html lang="${language}">`));
      assert.match(html, /src="\.\.\/analytics\.js"/);
      assert.ok(html.indexOf('src="../consent.js"') < html.indexOf('src="../analytics.js"'));
      assert.match(html, /id="analytics-consent"/);
      const preferencesLabel = language === 'hu' ? 'Sütibeállítások' : 'Cookie preferences';
      assert.match(html, new RegExp(`<footer[^>]*>[^\n]*href="#analytics-consent"[^>]* hidden>${preferencesLabel}</a>`));
      assert.match(html, /https:\/\/www\.googletagmanager\.com\/gtag\/js/);
      assert.match(html, /connect-src https:\/\/www\.google-analytics\.com/);
      assert.match(html, /name="referrer" content="strict-origin-when-cross-origin"/);
      assert.doesNotMatch(html, /unsafe-inline|unsafe-eval|doubleclick|googlesyndication/);
    }
    assert.match(home, /data-language="en"/);
    assert.match(home, /data-language="hu"/);
    assert.match(privacy, /noindex, nofollow/);
    assert.doesNotMatch(privacy, /\[[A-Z]+:|Controller and contact|Adatkezelő és kapcsolat/);
    assert.match(privacy, /policies\.google\.com\/privacy/);
    assert.doesNotMatch(privacy, /ogygia\.netlify\.app/);
    for (const routePath of ['/privacy', '/privacy/', '/privacy.html']) {
      const route = routes.routes.find(item => item.origin === `https://ogygia.vargajoe.${language === 'hu' ? 'hu' : 'eu'}` && item.path === routePath);
      assert.equal(route.target, `/${language}/privacy.html`);
      assert.equal(route.status, 200);
    }
    const config = JSON.parse(home.match(/data-config="([^"]+)"/)[1].replaceAll('&quot;', '"'));
    assert.deepEqual(config.page, {path:'/',lang:language,title:'Home'});
    const privacyConfig = JSON.parse(privacy.match(/data-config="([^"]+)"/)[1].replaceAll('&quot;', '"'));
    assert.deepEqual(privacyConfig.page, {path:'/privacy',lang:language,title:'Privacy'});
  }
  const releaseData = await readFile(path.join(result.outputPath, 'release.json'), 'utf8');
  assert.doesNotMatch(releaseData, /measurementId|GA4|analytics|privacy/);
});

test('privacy publication flag accepts the short notice and final builds reject local preview mode', async () => {
  const {manifest, environment} = fixture();
  const result = await build(manifest, environment, {requireDownloads:true});
  const before = await readFile(path.join(result.outputPath, 'index.html'));
  const cases = [
    {environment:{...environment,...analyticsEnvironment()}, requireDownloads:true},
    {environment, requireDownloads:true, previewPrivacy:true},
    ...['production','deploy-preview','branch-deploy'].map(CONTEXT =>
      ({environment:{...environment,CONTEXT}, previewPrivacy:true})),
  ];
  for (const options of cases) {
    await assert.rejects(buildWebsite({manifestPath:result.manifestPath, outputPath:result.outputPath,...options}), /privacy|Privacy/);
    assert.deepEqual(await readFile(path.join(result.outputPath, 'index.html')), before);
  }
  await buildWebsite({manifestPath:result.manifestPath, outputPath:result.outputPath, requireDownloads:true,
    environment:{...environment,...analyticsEnvironment(),OGYGIA_PRIVACY_APPROVED:'true'}});
  for (const language of ['en','hu']) {
    const privacy=await readFile(path.join(result.outputPath,language,'privacy.html'),'utf8');
    assert.match(privacy,/id="analytics-consent"/);
    assert.doesNotMatch(privacy,/\[[A-Z]+:|preview-banner/);
  }
});

test('privacy readiness only requires both texts and renderer escapes raw HTML', () => {
  const completed = '# Privacy\n\nOptional analytics.';
  assert.ok(privacyComplete({en:completed,hu:completed}));
  for (const documents of [{}, {en:completed}, {en:completed,hu:''}, {en:completed,hu:'  '}]) {
    assert.equal(privacyComplete(documents), false);
  }
  const html = renderPrivacy('# Privacy\n\n<script>alert(1)</script>\n\n[unsafe](javascript:alert(1))', 'en');
  assert.doesNotMatch(html, /<script>alert|href="javascript:/);
  assert.match(html, /&lt;script&gt;/);
});

test('all ready CTA downloads have public metadata while checksum navigation stays same-origin', async () => {
  const {manifest,environment} = fixture();
  environment.OGYGIA_DOWNLOAD_CHECKSUMS_URL = '/SHA256SUMS';
  const result = await build(manifest, environment, {requireDownloads:true});
  for (const filename of ['index.html','en/index.html','hu/index.html']) {
    const html = await readFile(path.join(result.outputPath,filename),'utf8');
    const downloads = [...html.matchAll(/<a\b[^>]*\bdata-download(?:\s|>)[^>]*>/g)].map(match => match[0]);
    assert.equal(downloads.length, 5);
    assert.equal(downloads.filter(link => link.includes('data-platform="windows-x64"')).length, 2);
    assert.equal(downloads.filter(link => link.includes('data-platform="deployment"')).length, 1);
    for (const link of downloads) {
      if (link.includes('data-platform')) assert.match(link, /data-version="0\.2\.0-alpha\.4"/);
      else assert.doesNotMatch(link, /data-version/);
    }
    const checksum = downloads.find(link => link.includes('SHA256SUMS'));
    assert.equal(new URL(checksum.match(/href="([^"]+)"/)[1], `https://ogygia.vargajoe.eu/${filename}`).href,
      'https://ogygia.vargajoe.eu/SHA256SUMS');
    const releaseLink = html.match(/<a[^>]*href="[^"]*release\.json"[^>]*>/)[0];
    assert.doesNotMatch(releaseLink, /data-download/);
  }
});

test('final search files follow the canonical roots with or without approved privacy pages', async () => {
  for (const privacy of [false, true]) {
    const {manifest, environment} = fixture();
    environment.OGYGIA_PRIVACY_APPROVED = String(privacy);
    const {outputPath} = await build(manifest, environment, {requireDownloads: true});
    await writeNetlifyRedirects(outputPath);
    const rules = (await readFile(path.join(outputPath, '_redirects'), 'utf8')).trim().split('\n');
    assert.equal(rules.length, privacy ? 18 : 12);
    for (const [language, host] of [['en', 'ogygia.vargajoe.eu'], ['hu', 'ogygia.vargajoe.hu']]) {
      for (const scheme of ['http', 'https']) {
        for (const name of ['robots.txt', 'sitemap.xml']) {
          assert.ok(rules.includes(`${scheme}://${host}/${name} /${language}/${name} 200!`));
        }
      }
      const read = name => readFile(path.join(outputPath, language, name), 'utf8');
      assert.equal(await read('robots.txt'), `User-agent: *\nAllow: /\nSitemap: https://${host}/sitemap.xml\n`);
      const xml = await read('sitemap.xml');
      assert.ok(xml.includes('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'));
      assert.deepEqual([...xml.matchAll(/<loc>(.*?)<\/loc>/g)].map(match => match[1]), [`https://${host}/`]);
    }
    const map = JSON.parse(await readFile(path.join(outputPath, 'language-routes.json'), 'utf8'));
    map.routes.find(route => route.path === '/sitemap.xml').target = '/private/';
    assert.throws(() => netlifyRedirects(map), /Invalid/);
    map.routes.pop();
    assert.throws(() => netlifyRedirects(map), /Incomplete/);
  }
});

test('hosted previews omit search files even with complete downloads', async () => {
  const {manifest, environment} = fixture();
  const {outputPath} = await build(manifest, {...environment, CONTEXT:'deploy-preview'}, {requireDownloads:true});
  await writeNetlifyRedirects(outputPath);
  assert.doesNotMatch((await filesIn(outputPath)).join('\n'), /robots\.txt|sitemap\.xml/);
  assert.doesNotMatch(await readFile(path.join(outputPath, '_redirects'), 'utf8'), /robots\.txt|sitemap\.xml/);
});

test('Netlify adapter accepts complete exact home/privacy maps and rejects routing drift', () => {
  for (const privacy of [false,true]) {
    const map = languageRouteMap({privacy});
    const text = netlifyRedirects(map);
    assert.equal(text.trim().split('\n').length, privacy ? 10 : 4);
    assert.ok(text.trim().split('\n').every(line => line.endsWith(' 200!')));
    assert.doesNotMatch(text, /\*/);
  }
  for (const mutate of [
    map => {map.schema_version=2;},
    map => {map.routes[0].origin='https://ogygia.netlify.app';},
    map => {map.routes[0].path='/*';},
    map => {map.routes[0].target='/private/';},
    map => {map.routes[0].status=301;},
    map => {map.routes[1]=map.routes[0];},
    map => {map.routes.pop();},
  ]) {
    const map=languageRouteMap({privacy:true});mutate(map);
    assert.throws(()=>netlifyRedirects(map),/Invalid|Incomplete/);
  }
  assert.throws(()=>netlifyRedirects(null),/Invalid/);
});

test('Netlify adapter writes only validated generated output and preserves prior redirects on invalid maps', async () => {
  const result = await build(template, {}, {previewPrivacy:true});
  await writeNetlifyRedirects(result.outputPath);
  const before=await readFile(path.join(result.outputPath,'_redirects'),'utf8');
  assert.match(before,/https:\/\/ogygia\.vargajoe\.hu\/privacy \/hu\/privacy\.html 200!/);
  await writeFile(path.join(result.outputPath,'language-routes.json'),'{}');
  await assert.rejects(writeNetlifyRedirects(result.outputPath),/Invalid/);
  assert.equal(await readFile(path.join(result.outputPath,'_redirects'),'utf8'),before);
  await assert.rejects(writeNetlifyRedirects(path.join(root,'website')));
});
