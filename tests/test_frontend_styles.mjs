import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { after, before, test } from 'node:test';
import { normalizeStyles } from '../scripts/normalize_styles.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
let outputDirectory;
let css;

before(() => {
  mkdirSync(path.join(root, '.build'), { recursive: true });
  outputDirectory = mkdtempSync(path.join(root, '.build', 'frontend-styles-'));
  const packageDirectory = path.join(root, 'node_modules', '@tailwindcss', 'cli');
  const cliPackage = JSON.parse(readFileSync(path.join(packageDirectory, 'package.json'), 'utf8'));
  const output = path.join(outputDirectory, 'app.css');
  const build = spawnSync(process.execPath, [
    path.join(packageDirectory, cliPackage.bin.tailwindcss),
    '-i', 'ogygia/static/src/input.css', '-o', output, '--minify',
  ], { cwd: root, encoding: 'utf8', timeout: 30000 });
  assert.equal(build.status, 0, build.error?.message || build.stderr || build.stdout);
  css = normalizeStyles(readFileSync(output, 'utf8'));
});

after(() => {
  if (outputDirectory) {
    assert.ok(outputDirectory.startsWith(path.join(root, '.build') + path.sep));
    rmSync(outputDirectory, { recursive: true, force: true });
  }
});

test('real CLI emits template, JavaScript and branded utilities', () => {
  assert.ok(css.includes('.hidden{display:none}'), 'missing visibility utility');
  assert.ok(css.includes('.bg-vault-700{'), 'template colors were not scanned');
  assert.ok(css.includes('.text-blue-300{'), 'JavaScript colors were not scanned');
  assert.ok(/\.bg-vault-700\{background-color:#(?:0033cc|03c)\}/.test(css), 'vault blue changed');
  assert.ok(css.includes('.bg-gray-950{background-color:#030712}'), 'dark background changed');
  assert.ok(css.includes('.text-red-400{color:#f87171}'), 'error color changed');
  assert.ok(!css.includes('@tailwind '), 'uncompiled legacy directives');
});

test('real CLI preserves responsive widths and the focus outline', () => {
  assert.ok(/@media\s*\(min-width:40rem\)/.test(css), 'missing small breakpoint');
  assert.ok(/@media\s*\(min-width:48rem\)/.test(css), 'missing medium breakpoint');
  assert.ok(/@media\s*\(min-width:64rem\)/.test(css), 'missing large breakpoint');
  assert.ok(css.includes('.md\\:w-96{'), 'missing medium sidebar width');
  assert.ok(css.includes('.lg\\:block{'), 'missing desktop visibility');
  const outlineRules = [...css.matchAll(/\.focus\\:outline-none:focus\{([^}]+)\}/g)];
  const outline = outlineRules.at(-1)?.[1];
  assert.ok(outline, 'missing keyboard focus utility');
  assert.ok(/outline:2px solid (?:transparent|#0000)/.test(outline), 'transparent outline changed');
  assert.ok(outline.includes('outline-offset:2px'), 'outline spacing changed');
});

test('unrelated test files do not become application styles', () => {
  // A global automatic scan would pick up this complete utility: bg-[#123abc].
  assert.ok(!css.includes('.bg-\\[\\#123abc\\]'), 'source scope includes test files');
});

test('Windows and Linux color conversions produce the same committed stylesheet', () => {
  const windows = 'a{color:oklab(27.8078% -.00673415 -.0393193/.5);background:oklab(47.6186% .0486756 .0988318/.4)}';
  const linux = 'a{color:oklab(27.8078% -.00673403 -.0393193/.5);background:oklab(47.6186% .0486754 .0988318/.4)}';
  assert.equal(normalizeStyles(windows), normalizeStyles(linux));
  assert.equal(normalizeStyles(css), css, 'normalization must be idempotent');
  assert.equal(css, readFileSync(path.join(root, 'ogygia/static/app.css'), 'utf8'),
    'rebuild and commit the stylesheet when its sources change');
});

test('color normalization preserves layout values and dynamic color expressions', () => {
  const input = 'a{width:1.23456789px;color:oklab(var(--lightness) .12345678 -.01234567);opacity:.12345678}';
  assert.equal(normalizeStyles(input), input);
  assert.equal(normalizeStyles('a{color:oklab(50% .12345678 -.01234567/.12345678)}'),
    'a{color:oklab(50% .12346 -.01235/.12346)}');
});
