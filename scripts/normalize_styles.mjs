import { readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// Native CSS optimization differs slightly between Windows and Linux when
// converting translucent colors to OKLab. Five decimal places keep the color
// error below 0.000005 while making the committed stylesheet reproducible.
export function normalizeStyles(css) {
  return css.replace(/\boklab\(([^()]*)\)/g, (color, channels) => {
    if (!/^[\d.\s%/+-]+$/.test(channels)) return color;
    return `oklab(${channels.replace(/[-+]?\d*\.\d{6,}/g, value =>
      String(Number(Number(value).toFixed(5))).replace(/^(-?)0\./, '$1.'))})`;
  });
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const stylesheet = fileURLToPath(new URL('../ogygia/static/app.css', import.meta.url));
  const css = readFileSync(stylesheet, 'utf8');
  const normalized = normalizeStyles(css);
  if (normalized !== css) writeFileSync(stylesheet, normalized);
}
