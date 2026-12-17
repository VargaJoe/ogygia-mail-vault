// Generate platform resources from the approved, editable SVG master.
// Requires optional Playwright tooling; generated assets are committed so
// ordinary frontend, Docker and native builds need no browser or renderer.
import { readFileSync, writeFileSync, mkdirSync, readdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const brand = resolve(root, 'ogygia/static/brand');
const res = resolve(root, 'android/app/src/main/res');
const args = process.argv.slice(2);
function option(name) { const i = args.indexOf(name); return i < 0 ? undefined : args[i + 1]; }
const modulePath = option('--playwright-module');
const { chromium } = await import(modulePath ? pathToFileURL(resolve(modulePath)).href : 'playwright');
const master = readFileSync(resolve(brand, 'ogygia-mark.svg'), 'utf8');
const inner = master.replace(/^[\s\S]*?<svg[^>]*>/, '').replace(/<\/svg>\s*$/, '');
const background = '#0B1020';
const parts = [...master.matchAll(/<path\s+([^>]+)\/>/g)].map(([, attrs]) => {
  const get = name => attrs.match(new RegExp(`(?:^|\\s)${name}="([^"]+)"`))?.[1];
  return { part: get('data-brand-part'), d: get('d'), fill: get('fill') };
}).filter(p => p.part);
const ring = parts.find(p => p.part === 'ring');
const flap = parts.find(p => p.part === 'flap');
if (!ring || !flap || parts.some(p => !p.d || !/^#[0-9A-F]{6}$/.test(p.fill))) {
  throw new Error('Unexpected branding master structure.');
}
function pathXml(p, color = p.fill) {
  return `    <path android:fillColor="${color}" android:fillType="evenOdd" android:pathData="${p.d}"/>`;
}
function vector(monochrome = false) {
  const body = monochrome ? [pathXml(ring, '#FFFFFF'), pathXml(flap, '#FFFFFF')].join('\n') :
    `${pathXml(ring)}\n    <group>\n      <clip-path android:fillType="evenOdd" android:pathData="${ring.d}"/>\n${parts.filter(p => p.part === 'fold').map(p => pathXml(p)).join('\n')}\n    </group>\n${pathXml(flap)}`;
  // 59.04dp artwork fits the 66dp safe circle, including diagonal extrema.
  return `<vector xmlns:android="http://schemas.android.com/apk/res/android" android:width="108dp" android:height="108dp" android:viewportWidth="108" android:viewportHeight="108">\n  <group android:scaleX="0.123" android:scaleY="0.123" android:translateX="22.512" android:translateY="22.512">\n${body}\n  </group>\n</vector>\n`;
}
function save(path, bytes) { mkdirSync(dirname(path), {recursive:true}); writeFileSync(path, bytes); }
save(resolve(res, 'drawable-v24/ic_launcher_foreground.xml'), vector());
save(resolve(res, 'drawable/ic_launcher_monochrome.xml'), vector(true));
save(resolve(res, 'values/ic_launcher_background.xml'), `<?xml version="1.0" encoding="utf-8"?>\n<resources><color name="ic_launcher_background">${background}</color></resources>\n`);
save(resolve(res, 'drawable/ic_launcher_background.xml'), `<shape xmlns:android="http://schemas.android.com/apk/res/android" android:shape="rectangle"><solid android:color="${background}"/></shape>\n`);
for (const version of [26,33]) for (const name of ['ic_launcher','ic_launcher_round']) {
  save(resolve(res, `mipmap-anydpi-v${version}/${name}.xml`), `<?xml version="1.0" encoding="utf-8"?>\n<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n  <background android:drawable="@color/ic_launcher_background"/>\n  <foreground android:drawable="@drawable/ic_launcher_foreground"/>\n${version >= 33 ? '  <monochrome android:drawable="@drawable/ic_launcher_monochrome"/>\n' : ''}</adaptive-icon>\n`);
}

const browser = await chromium.launch({headless:true, ...(option('--channel') ? {channel:option('--channel')} : {})});
try {
  const page = await browser.newPage({deviceScaleFactor:1});
  async function render(size, {tile=false, round=false, foreground=false, height=size, splash=false, splashSize=128} = {}) {
    await page.setViewportSize({width:size,height});
    const scale = foreground ? 0.123 : tile ? 0.75 : 1;
    const origin = foreground ? 22.512 : tile ? 64 : 0;
    const icon = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${foreground?108:512} ${foreground?108:512}"><g transform="translate(${origin} ${origin}) scale(${scale})">${inner}</g></svg>`;
    const html = `<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}body{display:flex;align-items:center;justify-content:center}svg{display:block;width:${splash?splashSize+'px':'100%'};height:${splash?splashSize+'px':'100%'}}.tile{background:${background};width:100%;height:100%;display:flex;align-items:center;justify-content:center;${round?'border-radius:50%;overflow:hidden':''}}</style>${tile||splash?'<div class="tile">':''}${icon}${tile||splash?'</div>':''}`;
    await page.setContent(html);
    return page.screenshot({omitBackground:true});
  }
  const icoFrames=[];
  for (const size of [16,24,32,48,64,128,256]) icoFrames.push({size,png:await render(size)});
  // PNG-compressed ICO frames are supported by modern browsers and Windows.
  const directory = Buffer.alloc(6 + 16 * icoFrames.length);
  directory.writeUInt16LE(1,2); directory.writeUInt16LE(icoFrames.length,4);
  let offset = directory.length;
  icoFrames.forEach(({size,png},i)=>{
    const at=6+16*i; directory[at]=size===256?0:size; directory[at+1]=directory[at];
    directory.writeUInt16LE(1,at+4); directory.writeUInt16LE(32,at+6);
    directory.writeUInt32LE(png.length,at+8); directory.writeUInt32LE(offset,at+12); offset+=png.length;
  });
  save(resolve(brand,'ogygia.ico'),Buffer.concat([directory,...icoFrames.map(f=>f.png)]));
  for (const size of [32,180,192,512]) save(resolve(brand,`icon-${size}.png`),await render(size,{tile:true}));
  for (const [density,size,fg] of [['mdpi',48,108],['hdpi',72,162],['xhdpi',96,216],['xxhdpi',144,324],['xxxhdpi',192,432]]) {
    save(resolve(res,`mipmap-${density}/ic_launcher.png`),await render(size,{tile:true}));
    save(resolve(res,`mipmap-${density}/ic_launcher_round.png`),await render(size,{tile:true,round:true}));
    save(resolve(res,`mipmap-${density}/ic_launcher_foreground.png`),await render(fg,{foreground:true}));
  }
  // Preserve existing splash qualifiers and dimensions; replace the template brand.
  for (const dir of readdirSync(res).filter(d=>d.startsWith('drawable'))) {
    if (!readdirSync(resolve(res,dir)).includes('splash.png')) continue;
    const path=resolve(res,dir,'splash.png'); const png=readFileSync(path);
    const density = {mdpi:1,hdpi:1.5,xhdpi:2,xxhdpi:3,xxxhdpi:4}[dir.split('-').at(-1)] || 1;
    const width=png.readUInt32BE(16), height=png.readUInt32BE(20);
    save(path,await render(width,{height,splash:true,splashSize:Math.min(128*density,width/2,height/2)}));
  }
  console.log('Generated web/Windows icons, Android adaptive/themed/legacy icons and splash resources.');
} finally { await browser.close(); }
