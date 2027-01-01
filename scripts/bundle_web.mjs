/** Bundle the modules tsc compiled into the few minified files the browser loads, and compress them with Brotli.
 *
 *    node scripts/bundle_web.mjs [--module-files] <compiled modules> <dist>
 *
 *  <dist> already holds a copy of apps/web/public. start.js is the page's script and app.js what it opens; code
 *  behind an import() goes into its own file.
 *  --module-files (scripts/build_web.py, not the image) adds one small file per source module, such as dom.js, that
 *  re-exports it from the bundle: a browser test imports the running app's own module by its name. The app never asks
 *  for these files. The bundle must then export every name, which costs about 2%, so the image is built without them. */
import {promises as fs} from 'node:fs';
import path from 'node:path';
import {promisify} from 'node:util';
import zlib from 'node:zlib';
import {build} from 'esbuild';
import {rewrite} from './css_lookup.mjs';

const [compiled, dist] = process.argv.slice(2).filter(a => !a.startsWith('--')).map(p => path.resolve(p));
const moduleFiles = process.argv.includes('--module-files');
const assets = path.join(dist, 'assets');
// The page's script, and the app it opens.
const entries = ['start.js', 'app.js'];
// Keep the Lucide notice beside the icon paths in both the app and the saved page, without a separate comment line.
const common = {bundle: true, minify: true, legalComments: 'inline', logLevel: 'warning', absWorkingDir: compiled, outdir: assets};

/** Every module's exports: [["dom", ["el", …]], …]. A name two modules share is told apart by its module. */
async function exportsByModule() {
  const names = (await fs.readdir(compiled)).filter(n => n.endsWith('.js') && !['app.js', 'start.js', 'startup.js'].includes(n));
  const {metafile} = await build({...common, bundle: false, write: false, metafile: true, format: 'esm', entryPoints: names});
  return Object.values(metafile.outputs).filter(o => o.exports.length).map(o => [path.basename(o.entryPoint, '.js'), o.exports]);
}
/** "a as b, c" as pairs of the name inside and the name outside. */
const pairs = list => list.split(',').filter(Boolean).map(item => item.trim().split(/\s+as\s+/)).map(([a, b]) => [a, b ?? a]);

const bundle = {...common, format: 'esm', splitting: true, chunkNames: '[name]-[hash]'};
if (moduleFiles) {
  // One more entry that exports everything: esbuild then keeps every name exported from the shared files.
  const all = 'all-modules', modules = await exportsByModule();
  const everything = modules.map(([m, names]) => `export {${names.map(n => `${n} as ${m}$${n}`)}} from './${m}.js';`).join('\n');
  const {outputFiles} = await build({...bundle, write: false, sourcemap: 'external', sourcesContent: false, entryPoints: [...entries, all], plugins: [{name: all, setup(b) {
    b.onResolve({filter: /^all-modules$/}, () => ({path: all, namespace: all}));
    b.onLoad({filter: /.*/, namespace: all}, () => ({contents: everything, resolveDir: compiled}));
  }}]});
  // The source maps stay out of the bundle: a CPU budget test reads which module a function came from.
  const maps = path.join(dist, 'maps');
  await fs.mkdir(maps);
  for (const file of outputFiles) await fs.writeFile(file.path.endsWith('.map') ? path.join(maps, path.basename(file.path)) : file.path, file.contents);
  // Each module's file imports only the bundle files its own names live in. The entry above says which: it imports each
  // name from its file. A module the app never loads is in the entry itself.
  const exporter = outputFiles.find(file => file.path === path.join(assets, all + '.js')).text, home = new Map(), inside = new Map();
  for (const [, names, file] of exporter.matchAll(/\bimport\{([^}]*)\}from"([^"]+)"/g))
    for (const [a, b] of pairs(names)) home.set(b, [file, a]);
  for (const [a, b] of pairs(exporter.slice(exporter.lastIndexOf('export{') + 7, exporter.lastIndexOf('}')))) inside.set(b, a);
  await Promise.all(modules.map(([m, names]) => fs.writeFile(path.join(assets, m + '.js'), names.map(name => {
    const [file, there] = home.get(inside.get(`${m}$${name}`)) ?? [`./${all}.js`, `${m}$${name}`];
    return `export{${there} as ${name}}from"${file}";\n`;
  }).join(''))));
} else await build({...bundle, entryPoints: entries});

// Whole in one file each, apart from the app's: the classic script before the module graph (issue 3273), and the program
// a saved schedule page carries (page_file.ts).
for (const [name, format] of [['startup.js', 'iife'], ['schedule_page.js', 'esm']])
  if (await fs.stat(path.join(compiled, name)).catch(() => null)) await build({...common, format, entryPoints: [name]});
const styles = (await fs.readdir(assets)).filter(n => n.endsWith('.css')).map(n => path.join(assets, n));
await Promise.all(styles.map(async file => fs.writeFile(file, rewrite(await fs.readFile(file, 'utf8')))));
await build({...common, bundle: false, allowOverwrite: true, entryPoints: styles});

const brotli = promisify(zlib.brotliCompress), {constants: z} = zlib;
await Promise.all((await fs.readdir(assets, {recursive: true})).filter(n => /\.(js|css)$/.test(n) && n !== 'sw.js').map(async n => {
  const file = path.join(assets, n), data = await fs.readFile(file);
  const packed = await brotli(data, {params: {[z.BROTLI_PARAM_QUALITY]: z.BROTLI_MAX_QUALITY,
    [z.BROTLI_PARAM_LGWIN]: z.BROTLI_MAX_WINDOW_BITS, [z.BROTLI_PARAM_SIZE_HINT]: data.length}});
  if (packed.length < data.length) await fs.writeFile(file + '.br', packed);
}));
