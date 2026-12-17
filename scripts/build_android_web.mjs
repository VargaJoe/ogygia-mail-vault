import { execFileSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const sourceRoot = resolve(root, 'ogygia', 'static');
const bridgePath = resolve(root, 'mobile', 'dist', 'ogygia-native.js');
const targetRoot = resolve(root, 'mobile', 'www');
const expectedTarget = resolve(root, 'mobile', 'www');

if (targetRoot !== expectedTarget || !targetRoot.startsWith(resolve(root, 'mobile'))) {
  throw new Error('Refusing to replace an unexpected Android web target.');
}
for (const required of [resolve(sourceRoot, 'index.html'), resolve(sourceRoot, 'app.css'), resolve(sourceRoot, 'brand/ogygia-mark.svg'), bridgePath]) {
  if (!existsSync(required)) throw new Error(`Missing Android web input: ${required}`);
}

rmSync(targetRoot, { recursive: true, force: true });
mkdirSync(targetRoot, { recursive: true });

let html = readFileSync(resolve(sourceRoot, 'index.html'), 'utf8');
html = html
  .replaceAll('href="/static/', 'href="./')
  .replaceAll('src="/static/', 'src="./')
  .replace('</head>', '    <script src="./ogygia-native.js"></script>\n</head>');
writeFileSync(resolve(targetRoot, 'index.html'), html, 'utf8');
cpSync(resolve(sourceRoot, 'app.css'), resolve(targetRoot, 'app.css'));
cpSync(resolve(sourceRoot, 'vendor'), resolve(targetRoot, 'vendor'), { recursive: true });
cpSync(resolve(sourceRoot, 'brand'), resolve(targetRoot, 'brand'), { recursive: true });
cpSync(bridgePath, resolve(targetRoot, 'ogygia-native.js'));
execFileSync('python', [resolve(root, 'scripts/android_notices.py'), '--copy'], { stdio: 'inherit' });

console.log(`Built Android web bundle at ${targetRoot}`);
