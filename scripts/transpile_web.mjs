/** Parallel, incremental TypeScript-to-JS transpiler using the pinned `typescript` package.
 *
 *    node scripts/transpile_web.mjs <tsconfig.json> <cache-dir> [--ts-version <pinned>]
 *
 *  Emits byte-for-byte identical JavaScript to `tsc` (using `ts.transpileModule` with the exact options from
 *  `<tsconfig.json>`) without re-running full type checking (`npm run typecheck` and CI `Static checks` enforce
 *  strict type checking + `isolatedModules: true`). Writes `<cache-dir>/modules/*.js`, `<cache-dir>/manifest.json`,
 *  and `<cache-dir>/complete.sha256`. Fails closed on syntax errors, compiler version mismatch, or cache corruption. */
import crypto from 'node:crypto';
import {promises as fs} from 'node:fs';
import {createRequire} from 'node:module';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {Worker, isMainThread, parentPort, workerData} from 'node:worker_threads';

const require = createRequire(import.meta.url);

function formatDiagnostic(ts, diag) {
  const msg = ts.flattenDiagnosticMessageText(diag.messageText, '\n');
  if (!diag.file || diag.start === undefined) return `error TS${diag.code}: ${msg}`;
  const {line, character} = diag.file.getLineAndCharacterOfPosition(diag.start);
  return `${diag.file.fileName}(${line + 1},${character + 1}): error TS${diag.code}: ${msg}`;
}

function transpileBatch(ts, files, compilerOptions) {
  const outputs = [];
  const errors = [];
  for (const {file, rel, outRel, src} of files) {
    const res = ts.transpileModule(src, {compilerOptions, fileName: file, reportDiagnostics: true});
    if (res.diagnostics?.length) {
      for (const diag of res.diagnostics) errors.push(formatDiagnostic(ts, diag));
      continue;
    }
    outputs.push({rel, outRel, code: res.outputText});
  }
  return {outputs, errors};
}

if (!isMainThread) {
  const ts = require(workerData.tsPath);
  const {outputs, errors} = transpileBatch(ts, workerData.files, workerData.compilerOptions);
  parentPort.postMessage({outputs, errors});
}

const sha256 = data => crypto.createHash('sha256').update(data).digest('hex');

async function walkFiles(dir, base = dir) {
  const out = [];
  let entries;
  try {
    entries = await fs.readdir(dir, {withFileTypes: true});
  } catch (err) {
    if (err?.code === 'ENOENT') return out;
    throw err;
  }
  for (const ent of entries) {
    const full = path.join(dir, ent.name);
    if (ent.isDirectory()) out.push(...await walkFiles(full, base));
    else if (ent.isFile()) out.push(path.relative(base, full).split(path.sep).join('/'));
  }
  return out;
}

async function pruneEmptyDirs(dir, stopAt) {
  let entries;
  try {
    entries = await fs.readdir(dir, {withFileTypes: true});
  } catch {
    return;
  }
  for (const ent of entries) {
    if (ent.isDirectory()) await pruneEmptyDirs(path.join(dir, ent.name), stopAt);
  }
  if (dir !== stopAt) {
    const remaining = await fs.readdir(dir).catch(() => ['keep']);
    if (!remaining.length) await fs.rmdir(dir).catch(() => {});
  }
}

function packLpt(items, nWorkers) {
  const buckets = Array.from({length: nWorkers}, () => ({bytes: 0, items: []}));
  for (const item of [...items].sort((a, b) => b.src.length - a.src.length)) {
    buckets.sort((a, b) => a.bytes - b.bytes);
    buckets[0].items.push(item);
    buckets[0].bytes += item.src.length;
  }
  return buckets.filter(b => b.items.length).map(b => b.items);
}

function runWorker(tsPath, compilerOptions, files) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const w = new Worker(new URL(import.meta.url), {workerData: {tsPath, compilerOptions, files}});
    w.on('message', msg => {
      settled = true;
      resolve(msg);
    });
    w.on('error', err => {
      if (!settled) {
        settled = true;
        reject(err);
      }
    });
    w.on('exit', code => {
      if (!settled) {
        settled = true;
        reject(new Error(`transpile worker exited with code ${code} without sending a result`));
      }
    });
  });
}

async function main() {
  const rawArgs = process.argv.slice(2);
  let pinnedVersion = null;
  const positional = [];
  for (let i = 0; i < rawArgs.length; i++) {
    if (rawArgs[i] === '--ts-version') {
      pinnedVersion = rawArgs[++i] ?? '';
    } else {
      positional.push(rawArgs[i]);
    }
  }
  if (positional.length !== 2) {
    console.error('usage: transpile_web.mjs <tsconfig.json> <cache-dir> [--ts-version <pinned>]');
    process.exit(2);
  }

  const tsconfigPath = path.resolve(positional[0]);
  const cacheDir = path.resolve(positional[1]);
  const modulesDir = path.join(cacheDir, 'modules');
  const manifestPath = path.join(cacheDir, 'manifest.json');
  const completePath = path.join(cacheDir, 'complete.sha256');

  const tsPath = require.resolve('typescript', {paths: [path.dirname(tsconfigPath), process.cwd()]});
  const ts = require(tsPath);
  if (pinnedVersion !== null && ts.version !== pinnedVersion) {
    console.error(`Pinned TypeScript ${pinnedVersion} is required, found: ${ts.version}`);
    process.exit(1);
  }

  const scriptSha = sha256(await fs.readFile(fileURLToPath(import.meta.url)));
  const tsconfigBytes = await fs.readFile(tsconfigPath);
  const tsconfigSha = sha256(tsconfigBytes);
  const configRead = ts.readConfigFile(tsconfigPath, ts.sys.readFile);
  if (configRead.error) {
    console.error(formatDiagnostic(ts, configRead.error));
    process.exit(1);
  }
  const parsedConfig = ts.parseJsonConfigFileContent(
    configRead.config,
    ts.sys,
    path.dirname(tsconfigPath),
  );
  if (parsedConfig.errors?.length) {
    for (const diag of parsedConfig.errors) console.error(formatDiagnostic(ts, diag));
    process.exit(1);
  }

  const rootDir = path.resolve(parsedConfig.options.rootDir || path.join(path.dirname(tsconfigPath), 'src'));
  const compilerOptions = {...parsedConfig.options, sourceMap: false, declaration: false};

  const tsFiles = parsedConfig.fileNames
    .filter(f => f.endsWith('.ts') && !f.endsWith('.d.ts'))
    .map(f => path.resolve(f))
    .sort();

  const sourceRecords = await Promise.all(tsFiles.map(async file => {
    const buf = await fs.readFile(file);
    const rel = path.relative(rootDir, file).split(path.sep).join('/');
    const outRel = rel.replace(/\.ts$/, '.js');
    return {file, rel, outRel, src: buf.toString('utf8'), srcSha: sha256(buf)};
  }));

  // Load and validate existing cache; fail closed on any corruption or toolchain/config change.
  let manifest = null;
  let cacheValid = false;
  try {
    const [mRaw, cRaw] = await Promise.all([fs.readFile(manifestPath, 'utf8'), fs.readFile(completePath, 'utf8')]);
    const parsed = JSON.parse(mRaw);
    if (
      parsed &&
      parsed.version === ts.version &&
      parsed.scriptSha === scriptSha &&
      parsed.tsconfigSha === tsconfigSha &&
      parsed.files &&
      typeof parsed.files === 'object' &&
      cRaw.trim() === sha256(mRaw)
    ) {
      manifest = parsed;
      cacheValid = true;
    }
  } catch {
    cacheValid = false;
  }

  if (!cacheValid) {
    await fs.rm(cacheDir, {recursive: true, force: true});
    await fs.mkdir(modulesDir, {recursive: true});
  } else {
    await fs.mkdir(modulesDir, {recursive: true});
  }

  const prevFiles = cacheValid ? manifest.files : {};
  const expectedOutputs = new Set(sourceRecords.map(r => r.outRel));

  // Verify existing outputs in parallel and find files that need transpiling.
  const dirty = [];
  const nextFiles = {};
  await Promise.all(sourceRecords.map(async rec => {
    const prev = prevFiles[rec.rel];
    if (prev && prev.srcSha === rec.srcSha && prev.outRel === rec.outRel && prev.outSha) {
      try {
        const outBuf = await fs.readFile(path.join(modulesDir, rec.outRel));
        if (sha256(outBuf) === prev.outSha) {
          nextFiles[rec.rel] = prev;
          return;
        }
      } catch {
        // Missing or unreadable output: recompile.
      }
    }
    dirty.push(rec);
  }));

  // Transpile dirty files in memory before touching disk so a failed build publishes nothing.
  if (dirty.length) {
    const totalBytes = dirty.reduce((s, r) => s + r.src.length, 0);
    const maxWorkers = Math.min(dirty.length, Math.max(1, Math.min(os.availableParallelism(), 4)));
    let results;
    if (maxWorkers <= 1 || dirty.length <= 2 || totalBytes < 64 * 1024) {
      results = [transpileBatch(ts, dirty, compilerOptions)];
    } else {
      const buckets = packLpt(dirty, maxWorkers);
      results = await Promise.all(buckets.map(bucket => runWorker(tsPath, compilerOptions, bucket)));
    }

    const errors = results.flatMap(r => r.errors);
    if (errors.length) {
      for (const err of errors) console.error(err);
      process.exit(1);
    }

    const srcByRel = new Map(dirty.map(r => [r.rel, r]));
    const outputs = results.flatMap(r => r.outputs);
    await Promise.all(outputs.map(async ({rel, outRel, code}) => {
      const target = path.join(modulesDir, outRel);
      await fs.mkdir(path.dirname(target), {recursive: true});
      const buf = Buffer.from(code, 'utf8');
      await fs.writeFile(target, buf);
      nextFiles[rel] = {srcSha: srcByRel.get(rel).srcSha, outRel, outSha: sha256(buf)};
    }));
  }

  // Remove any stale modules from deleted sources.
  const existingOutputs = await walkFiles(modulesDir);
  const stale = existingOutputs.filter(rel => !expectedOutputs.has(rel));
  if (stale.length) {
    await Promise.all(stale.map(rel => fs.unlink(path.join(modulesDir, rel)).catch(() => {})));
    await pruneEmptyDirs(modulesDir, modulesDir);
  }

  // Write deterministic manifest + complete marker.
  const orderedFiles = {};
  for (const key of Object.keys(nextFiles).sort()) orderedFiles[key] = nextFiles[key];
  const manifestText = JSON.stringify({version: ts.version, scriptSha, tsconfigSha, files: orderedFiles});
  await fs.writeFile(manifestPath, manifestText, 'utf8');
  await fs.writeFile(completePath, sha256(manifestText), 'utf8');
}

if (isMainThread) await main();
