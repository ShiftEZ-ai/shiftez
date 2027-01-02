/** Bundle the modules tsc compiled into the few minified files the browser loads, and compress them with Brotli.
 *
 *    node scripts/bundle_web.mjs [--module-files] <compiled modules> <dist>
 *
 *  <dist> already holds a copy of apps/web/public. start.js is the page's script and app.js what it opens; code
 *  behind an import() goes into its own file.
 *  --module-files (scripts/build_web.py, not the image) adds one small file per source module, such as dom.js, that
 *  re-exports it from the bundle: a browser test imports the running app's own module by its name. The app never asks
 *  for these files. The bundle must then export every name, which costs about 2%, so the image is built without them. */
import crypto from 'node:crypto';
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
// Keep the Lucide notice inline in the saved page and through both passes of app chunk bundling.
const bundleOptions = {bundle: true, minify: true, legalComments: 'inline', logLevel: 'warning'};
const common = {...bundleOptions, absWorkingDir: compiled, outdir: assets};
const SHARED_CHUNK = /^chunk-[0-9A-Z]{8}\.js$/;
const MAX_REST_CHUNKS_PER_ENTRY = 2;
const MAX_TINY_COALESCE_WASTE = 16 * 1024;
const HASH_ALPHABET = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';

/** Deterministic 8-character [0-9A-Z] content hash matching esbuild's chunk hash format. */
function shortHash(buf) {
  const digest = crypto.createHash('sha256').update(buf).digest();
  let out = '';
  for (let i = 0; i < 8; i++) out += HASH_ALPHABET[digest[i] % HASH_ALPHABET.length];
  return out;
}

/** Every module's exports: [["dom", ["el", …]], …]. A name two modules share is told apart by its module. */
async function exportsByModule() {
  const names = (await fs.readdir(compiled)).filter(n => n.endsWith('.js') && !['app.js', 'start.js', 'startup.js'].includes(n));
  const {metafile} = await build({...common, bundle: false, minify: false, write: false, metafile: true, format: 'esm', entryPoints: names});
  return Object.values(metafile.outputs).filter(o => o.exports.length).map(o => [path.basename(o.entryPoint, '.js'), o.exports]);
}
/** "a as b, c" as pairs of the name inside and the name outside. */
const pairs = list => list.split(',').filter(Boolean).map(item => item.trim().split(/\s+as\s+/)).map(([a, b]) => [a, b ?? a]);

/** Topological order (dependencies before dependents) over a subset of files, deterministic on ties. */
function topoSort(names, depsOf, orderHint = new Map()) {
  const set = new Set(names), indeg = new Map(), rev = new Map();
  for (const n of set) { indeg.set(n, 0); rev.set(n, []); }
  for (const n of set) {
    for (const d of depsOf(n)) {
      if (!set.has(d) || d === n) continue;
      indeg.set(n, indeg.get(n) + 1);
      rev.get(d).push(n);
    }
  }
  const rank = n => orderHint.get(n) ?? Number.MAX_SAFE_INTEGER;
  const cmp = (a, b) => rank(a) - rank(b) || (a < b ? -1 : a > b ? 1 : 0);
  const ready = [...set].filter(n => indeg.get(n) === 0).sort(cmp);
  const out = [];
  while (ready.length) {
    const n = ready.shift();
    out.push(n);
    for (const next of rev.get(n)) {
      const d = indeg.get(next) - 1;
      indeg.set(next, d);
      if (d === 0) { ready.push(next); ready.sort(cmp); }
    }
  }
  for (const n of [...set].sort(cmp)) if (!out.includes(n)) out.push(n);
  return out;
}

/** Rewrite static ESM imports/re-exports of coalesced chunks in `code` using `rewrites` (oldFile -> {to, prefix}). */
function rewriteChunkImports(code, rewrites) {
  if (!rewrites.size) return code;
  const mapList = (list, prefix) => pairs(list).map(([orig, local]) => `${prefix}${orig} as ${local}`).join(',');
  let out = code.replace(/\b(import|export)\{([^}]*)\}from"\.\/([^"]+)"/g, (whole, kw, names, target) => {
    const rw = rewrites.get(target);
    return rw ? `${kw}{${mapList(names, rw.prefix)}}from"./${rw.to}"` : whole;
  });
  out = out.replace(/\bimport"\.\/([^"]+)"/g, (whole, target) => {
    const rw = rewrites.get(target);
    return rw ? `import"./${rw.to}"` : whole;
  });
  for (const oldName of rewrites.keys()) {
    if (out.includes(`"./${oldName}"`)) {
      throw new Error(`bundle_web: unrewritten reference to coalesced chunk ${oldName}`);
    }
  }
  return out;
}

/** Plan DAG-preserving coalescing of Pass-1 shared `chunk-*.js` files into tiered bundles:
 *  - Tier 0: shared chunks statically reached from `start.js` (0 extra bytes for signed-out boot).
 *  - Tier 1: shared chunks statically reached from `app.js` outside Tier 0 (0 extra bytes for signed-in boot).
 *  - Tier 2+: remaining dynamic-only shared chunks greedily coalesced without creating cycles until every dynamic
 *    entrypoint reaches <= MAX_REST_CHUNKS_PER_ENTRY shared chunks (with minimum cross-entry byte overhead). */
function planCoalescing(metafile, ignoreEntries) {
  const byName = new Map();
  const dynamicallyImported = new Set();
  for (const [outPath, meta] of Object.entries(metafile.outputs)) {
    if (!outPath.endsWith('.js')) continue;
    const name = path.basename(outPath);
    const stat = [...new Set(meta.imports.filter(i => i.kind === 'import-statement').map(i => path.basename(i.path)))];
    for (const i of meta.imports) if (i.kind === 'dynamic-import') dynamicallyImported.add(path.basename(i.path));
    byName.set(name, {bytes: meta.bytes, stat, exports: meta.exports || []});
  }
  const reach = root => {
    const seen = new Set(), stack = [root];
    while (stack.length) {
      const n = stack.pop();
      if (seen.has(n) || !byName.has(n)) continue;
      seen.add(n);
      for (const d of byName.get(n).stat) stack.push(d);
    }
    return seen;
  };
  const isCoalesceable = n => SHARED_CHUNK.test(n) && !dynamicallyImported.has(n);
  const startOrder = new Map();
  {
    let idx = 0;
    const visit = n => {
      if (startOrder.has(n) || !byName.has(n)) return;
      startOrder.set(n, idx++);
      for (const d of byName.get(n).stat) visit(d);
    };
    visit('start.js');
    visit('app.js');
  }
  const tier0 = [...reach('start.js')].filter(isCoalesceable);
  const tier0Set = new Set(tier0);
  const tier1 = [...reach('app.js')].filter(n => isCoalesceable(n) && !tier0Set.has(n));
  const tier1Set = new Set(tier1);
  const dyns = [...byName.keys()].filter(n => !SHARED_CHUNK.test(n) && !entries.includes(n) && !ignoreEntries.has(n)).sort();
  const dynReach = new Map(dyns.map(d => [d, reach(d)]));
  const rest = [...byName.keys()].filter(n => isCoalesceable(n) && !tier0Set.has(n) && !tier1Set.has(n)).sort();

  const restGroups = rest.map((c, i) => ({
    id: i,
    members: [c],
    bytes: byName.get(c).bytes,
    owners: new Set(dyns.filter(d => dynReach.get(d).has(c))),
  }));
  const groupOf = new Map(rest.map((c, i) => [c, i]));

  const buildsCycle = (idA, idB) => {
    const adj = new Map();
    for (const g of restGroups) if (g) adj.set(g.id, new Set());
    for (const g of restGroups) {
      if (!g) continue;
      for (const m of g.members) {
        for (const dep of byName.get(m).stat) {
          const dg = groupOf.get(dep);
          if (dg !== undefined && dg !== g.id) adj.get(g.id).add(dg);
        }
      }
    }
    const reachesIndirect = (src, dst) => {
      const seen = new Set(), stack = [...(adj.get(src) || [])].filter(n => n !== dst);
      while (stack.length) {
        const cur = stack.pop();
        if (cur === dst) return true;
        if (seen.has(cur)) continue;
        seen.add(cur);
        for (const nxt of adj.get(cur) || []) stack.push(nxt);
      }
      return false;
    };
    return reachesIndirect(idA, idB) || reachesIndirect(idB, idA);
  };

  while (restGroups.length > 1) {
    const live = restGroups.filter(Boolean);
    const overPairs = new Map();
    for (const d of dyns) {
      const gs = new Set();
      for (const c of dynReach.get(d)) { const g = groupOf.get(c); if (g !== undefined) gs.add(g); }
      if (gs.size > MAX_REST_CHUNKS_PER_ENTRY) {
        const sorted = [...gs].sort((a, b) => a - b);
        for (let i = 0; i < sorted.length; i++)
          for (let j = i + 1; j < sorted.length; j++) {
            const k = `${sorted[i]},${sorted[j]}`;
            overPairs.set(k, (overPairs.get(k) || 0) + 1);
          }
      }
    }
    let best = null;
    for (let i = 0; i < live.length; i++) {
      for (let j = i + 1; j < live.length; j++) {
        const ga = live[i], gb = live[j];
        let shared = 0;
        for (const o of ga.owners) if (gb.owners.has(o)) shared++;
        if (shared === 0) continue;
        const k = ga.id < gb.id ? `${ga.id},${gb.id}` : `${gb.id},${ga.id}`;
        const helpsOver = overPairs.get(k) || 0;
        const sameOwners = shared === ga.owners.size && shared === gb.owners.size;
        const waste = (ga.owners.size - shared) * gb.bytes + (gb.owners.size - shared) * ga.bytes;
        if (!sameOwners && !helpsOver && waste > MAX_TINY_COALESCE_WASTE) continue;
        if (buildsCycle(ga.id, gb.id)) continue;
        const combined = ga.bytes + gb.bytes;
        if (!best || waste < best.waste || (waste === best.waste && (helpsOver > best.helpsOver || (helpsOver === best.helpsOver && combined < best.combined)))) {
          best = {a: ga.id, b: gb.id, waste, helpsOver, combined};
        }
      }
    }
    if (!best) break;
    const ga = restGroups[best.a], gb = restGroups[best.b];
    ga.members.push(...gb.members);
    ga.members.sort();
    ga.bytes += gb.bytes;
    for (const o of gb.owners) ga.owners.add(o);
    for (const m of gb.members) groupOf.set(m, best.a);
    restGroups[best.b] = null;
  }

  const rawGroups = [];
  if (tier0.length > 1) rawGroups.push(tier0);
  if (tier1.length > 1) rawGroups.push(tier1);
  for (const g of restGroups) if (g && g.members.length > 1) rawGroups.push(g.members);
  // Group into topological DAG waves so independent coalesce bundles run in parallel while preserving exact output.
  const memberToGroup = new Map();
  rawGroups.forEach((members, idx) => members.forEach(m => memberToGroup.set(m, idx)));
  const groupKeys = rawGroups.map((_, i) => String(i));
  const revMap = new Map(groupKeys.map(k => [k, []]));
  const indeg = new Map();
  for (const k of groupKeys) {
    const out = new Set();
    for (const m of rawGroups[Number(k)]) {
      for (const d of byName.get(m).stat) {
        const dg = memberToGroup.get(d);
        if (dg !== undefined && String(dg) !== k) out.add(String(dg));
      }
    }
    indeg.set(k, out.size);
    for (const dep of out) revMap.get(dep).push(k);
  }
  const orderedWaves = [];
  let wave = groupKeys.filter(k => indeg.get(k) === 0).sort();
  while (wave.length) {
    orderedWaves.push(wave.map(k => topoSort(rawGroups[Number(k)], n => byName.get(n).stat, startOrder)));
    const next = [];
    for (const k of wave) {
      for (const dependent of revMap.get(k)) {
        const d = indeg.get(dependent) - 1;
        indeg.set(dependent, d);
        if (d === 0) next.push(dependent);
      }
    }
    wave = next.sort();
  }
  if (orderedWaves.reduce((n, w) => n + w.length, 0) !== groupKeys.length) {
    throw new Error('bundle_web: cycle detected in coalesce group graph');
  }
  return {byName, orderedWaves};
}

/** Coalesce Pass-1 shared chunks into tiered bundles in memory, returning final {jsFiles, mapFiles}. */
async function coalesceBundle(outputFiles, metafile, ignoreEntries, withMaps) {
  const jsFiles = new Map(), mapFiles = new Map();
  for (const file of outputFiles) {
    const name = path.basename(file.path);
    if (name.endsWith('.map')) mapFiles.set(name, file.contents);
    else jsFiles.set(name, file.contents);
  }
  const {byName, orderedWaves} = planCoalescing(metafile, ignoreEntries);
  if (!orderedWaves.length) return {jsFiles, mapFiles};

  const rewrites = new Map(); // oldName -> {to, prefix}
  for (const wave of orderedWaves) {
    const builtWave = await Promise.all(wave.map(async members => {
      const memberSet = new Set(members);
      const localContents = new Map();
      for (const m of members) {
        let text = Buffer.from(jsFiles.get(m)).toString('utf8');
        text = rewriteChunkImports(text, rewrites);
        if (withMaps && mapFiles.has(m + '.map')) {
          const b64 = Buffer.from(mapFiles.get(m + '.map')).toString('base64');
          text += `\n//# sourceMappingURL=data:application/json;base64,${b64}`;
        }
        localContents.set(m, text);
      }
      const entryLines = members.map((m, idx) => {
        const exps = byName.get(m).exports;
        if (!exps.length) return `import "./${m}";`;
        return `export {${exps.map(e => `${e} as _${idx}_${e}`).join(',')}} from "./${m}";`;
      }).join('\n');
      const virtualEntry = '__coalesce_entry__.js';
      const res = await build({
        ...bundleOptions,
        format: 'esm',
        write: false,
        sourcemap: withMaps ? 'external' : false,
        sourcesContent: false,
        entryPoints: [virtualEntry],
        outfile: 'merged.js',
        plugins: [{
          name: 'coalesce-group',
          setup(b) {
            b.onResolve({filter: /.*/}, args => {
              if (args.path === virtualEntry) return {path: virtualEntry, namespace: 'coalesce'};
              const base = path.basename(args.path);
              if (args.path.startsWith('./') && memberSet.has(base)) return {path: base, namespace: 'coalesce'};
              return {path: args.path, external: true};
            });
            b.onLoad({filter: /.*/, namespace: 'coalesce'}, args => ({
              contents: args.path === virtualEntry ? entryLines : localContents.get(args.path),
              loader: 'js',
            }));
          },
        }],
      });
      const jsOut = res.outputFiles.find(f => f.path.endsWith('.js'));
      const mapOut = res.outputFiles.find(f => f.path.endsWith('.js.map'));
      return {members, jsOut, mapOut, newName: `chunk-${shortHash(jsOut.contents)}.js`};
    }));
    for (const {members, jsOut, mapOut, newName} of builtWave) {
      for (const m of members) {
        jsFiles.delete(m);
        mapFiles.delete(m + '.map');
      }
      jsFiles.set(newName, jsOut.contents);
      if (withMaps && mapOut) mapFiles.set(newName + '.map', mapOut.contents);
      members.forEach((m, idx) => rewrites.set(m, {to: newName, prefix: `_${idx}_`}));
    }
  }
  // Rewrite imports in all remaining non-merged files (entries, dynamic chunks, all-modules.js).
  const mergedNames = new Set([...rewrites.values()].map(r => r.to));
  for (const [name, contents] of jsFiles.entries()) {
    if (mergedNames.has(name)) continue;
    const text = Buffer.from(contents).toString('utf8');
    const updated = rewriteChunkImports(text, rewrites);
    if (updated !== text) jsFiles.set(name, Buffer.from(updated, 'utf8'));
  }
  return {jsFiles, mapFiles};
}

// Overlap independent assets (startup.js and CSS minification) with the main module graph bundle.
const startupTask = fs.stat(path.join(compiled, 'startup.js')).then(
  () => build({...common, format: 'iife', entryPoints: ['startup.js']}),
  () => null,
);
const cssTask = (async () => {
  const styles = (await fs.readdir(assets)).filter(n => n.endsWith('.css')).map(n => path.join(assets, n));
  if (!styles.length) return;
  await Promise.all(styles.map(async file => fs.writeFile(file, rewrite(await fs.readFile(file, 'utf8')))));
  await build({...common, bundle: false, allowOverwrite: true, entryPoints: styles});
})();

const bundle = {...common, format: 'esm', splitting: true, chunkNames: '[name]-[hash]'};
if (moduleFiles) {
  // One more entry that exports everything: esbuild then keeps every name exported from the shared files.
  const all = 'all-modules', modules = await exportsByModule();
  const everything = modules.map(([m, names]) => `export {${names.map(n => `${n} as ${m}$${n}`)}} from './${m}.js';`).join('\n');
  const {outputFiles, metafile} = await build({...bundle, write: false, metafile: true, sourcemap: 'external', sourcesContent: false, entryPoints: [...entries, all], plugins: [{name: all, setup(b) {
    b.onResolve({filter: /^all-modules$/}, () => ({path: all, namespace: all}));
    b.onLoad({filter: /.*/, namespace: all}, () => ({contents: everything, resolveDir: compiled}));
  }}]});
  const {jsFiles, mapFiles} = await coalesceBundle(outputFiles, metafile, new Set([all + '.js']), true);
  // The source maps stay out of the bundle: a CPU budget test reads which module a function came from.
  const maps = path.join(dist, 'maps');
  await fs.mkdir(maps);
  // Each module's file imports only the bundle files its own names live in. The entry above says which: it imports each
  // name from its file. A module the app never loads is in the entry itself.
  const exporter = Buffer.from(jsFiles.get(all + '.js')).toString('utf8'), home = new Map(), inside = new Map();
  for (const [, names, file] of exporter.matchAll(/\bimport\{([^}]*)\}from"([^"]+)"/g))
    for (const [a, b] of pairs(names)) home.set(b, [file, a]);
  for (const [a, b] of pairs(exporter.slice(exporter.lastIndexOf('export{') + 7, exporter.lastIndexOf('}')))) inside.set(b, a);
  await Promise.all([
    ...[...jsFiles].map(([name, contents]) => fs.writeFile(path.join(assets, name), contents)),
    ...[...mapFiles].map(([name, contents]) => fs.writeFile(path.join(maps, name), contents)),
    ...modules.filter(([m]) => m !== 'schedule_page').map(([m, names]) => fs.writeFile(path.join(assets, m + '.js'), names.map(name => {
      const [file, there] = home.get(inside.get(`${m}$${name}`)) ?? [`./${all}.js`, `${m}$${name}`];
      return `export{${there} as ${name}}from"${file}";\n`;
    }).join(''))),
  ]);
} else {
  const {outputFiles, metafile} = await build({...bundle, write: false, metafile: true, entryPoints: entries});
  const {jsFiles} = await coalesceBundle(outputFiles, metafile, new Set(), false);
  await Promise.all([...jsFiles].map(([name, contents]) => fs.writeFile(path.join(assets, name), contents)));
}

// Whole in one file apart from the app's: the program a saved schedule page carries (page_file.ts).
const schedulePageTask = fs.stat(path.join(compiled, 'schedule_page.js')).then(
  () => build({...common, format: 'esm', entryPoints: ['schedule_page.js']}),
  () => null,
);
await Promise.all([startupTask, cssTask, schedulePageTask]);

// Production builds (no --module-files) compress at max Brotli quality (11); local/CI test builds use quality 8
// (~10x faster while staying strictly smaller than gzip across all assets). Schedule largest files first (LPT).
const brotli = promisify(zlib.brotliCompress), {constants: z} = zlib;
const brotliQuality = moduleFiles ? 8 : z.BROTLI_MAX_QUALITY;
const compressible = (await fs.readdir(assets, {recursive: true})).filter(n => /\.(js|css)$/.test(n) && n !== 'sw.js');
const buffers = await Promise.all(compressible.map(async n => {
  const file = path.join(assets, n);
  return {file, data: await fs.readFile(file)};
}));
buffers.sort((a, b) => b.data.length - a.data.length);
await Promise.all(buffers.map(async ({file, data}) => {
  const packed = await brotli(data, {params: {[z.BROTLI_PARAM_QUALITY]: brotliQuality,
    [z.BROTLI_PARAM_LGWIN]: z.BROTLI_MAX_WINDOW_BITS, [z.BROTLI_PARAM_SIZE_HINT]: data.length}});
  if (packed.length < data.length) await fs.writeFile(file + '.br', packed);
}));
