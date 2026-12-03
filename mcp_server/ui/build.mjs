import fs from 'node:fs';
import path from 'node:path';
import { build } from 'esbuild';

const root = import.meta.dirname;
const outDir = path.join(root, 'dist');
fs.mkdirSync(outDir, { recursive: true });

const jsRes = await build({
  entryPoints: [path.join(root, 'src', 'monitor.ts')],
  bundle: true,
  minify: true,
  format: 'esm',
  platform: 'browser',
  target: ['es2022'],
  write: false,
});

const cssText = fs.readFileSync(path.join(root, 'src', 'styles.css'), 'utf8');
const template = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const jsCode = jsRes.outputFiles[0].text;

const html = template
  .replace('<!-- INLINE_STYLE -->', () => `<style>\n${cssText}\n</style>`)
  .replace('<!-- INLINE_SCRIPT -->', () => `<script type="module">\n${jsCode}\n</script>`);

const outPath = path.join(outDir, 'monitor.html');
fs.writeFileSync(outPath, html, 'utf8');
console.log(`Built ${outPath} (${Buffer.byteLength(html, 'utf8')} bytes)`);
