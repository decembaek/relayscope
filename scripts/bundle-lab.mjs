import { build } from 'esbuild';
import { readFile, writeFile, mkdir } from 'node:fs/promises';

const app = await build({
  entryPoints: ['ui/app.ts'],
  bundle: true,
  format: 'iife',
  target: 'es2022',
  platform: 'browser',
  define: { __STATIC_LAB__: 'true' },
  write: false,
  minify: true,
  legalComments: 'inline',
});
const script = app.outputFiles[0].text.replace(/<\/script/gi, '<\\/script');
const css = await readFile('ui/style.css', 'utf8');
const page = (await readFile('index.html', 'utf8'))
  .replace(
    /<link rel="stylesheet" href="\/ui\/style.css"\s*\/?>/,
    () => '<style>' + css + '</style>',
  )
  .replace(
    /<script type="module" src="\/ui\/app.ts"><\/script>/,
    () => '<script>' + script + '</script>',
  )
  .replace(
    '<head>',
    () => `<head>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'">`,
  );
if (
  page.includes('/ui/app.ts') ||
  page.includes('/ui/style.css') ||
  page.includes('api.cloudflare.com')
)
  throw Error('Invalid portable build');
await mkdir('docs', { recursive: true });
await writeFile('docs/index.html', page);
console.log('Built offline lab at docs/index.html');
