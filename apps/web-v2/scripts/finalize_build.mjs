import { createHash } from 'node:crypto'
import { promises as fs } from 'node:fs'
import { basename, join, relative } from 'node:path'
import { brotliCompressSync, constants, gzipSync } from 'node:zlib'

const root = new URL('../dist/', import.meta.url).pathname
async function files(directory) {
  const output = []
  for (const entry of await fs.readdir(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name)
    if (entry.isDirectory()) output.push(...await files(path))
    else output.push(path)
  }
  return output
}

const assets = (await files(root)).filter(path => /\.(js|css|woff2?|ttf|otf)$/.test(path))
const records = await Promise.all(assets.map(async path => {
  const data = await fs.readFile(path)
  const digest = createHash('sha256').update(data).digest('hex').slice(0, 16)
  const name = basename(path)
  return { path, data, digest, name, target: join(root, 'assets-v2', digest, name) }
}))
const urls = new Map(records.map(record => [record.name, `/assets-v2/${record.digest}/${record.name}`]))
const entries = {}
let digestInput = ''
for (const record of records) {
  let data = record.data
  if (record.name.endsWith('.js')) {
    let text = data.toString('utf8')
    for (const [name, url] of urls) text = text.replaceAll(`./${name}`, url)
    data = Buffer.from(text)
  }
  await fs.mkdir(join(root, 'assets-v2', record.digest), { recursive: true })
  await fs.writeFile(record.target, data)
  await fs.writeFile(`${record.target}.br`, brotliCompressSync(data, { params: { [constants.BROTLI_PARAM_QUALITY]: 11 } }))
  await fs.writeFile(`${record.target}.gz`, gzipSync(data, { level: 9 }))
  const url = `/${relative(root, record.target)}`
  entries[url] = { digest: record.digest, bytes: data.byteLength }
  digestInput += record.digest
  if (record.path !== record.target) await fs.rm(record.path, { force: true })
}
const digest = createHash('sha256').update(digestInput).digest('hex').slice(0, 16)
const css = Object.keys(entries).filter(key => key.endsWith('.css'))
const swShellFiles = Object.keys(entries).flatMap(key => [key, `${key}.br`, `${key}.gz`])
await fs.writeFile(join(root, 'asset-manifest.json'), JSON.stringify({ digest, entries, css, swShellFiles }, null, 2) + '\n')
const indexPath = join(root, 'index.html')
try {
  let html = await fs.readFile(indexPath, 'utf8')
  for (const [name, url] of urls) html = html.replaceAll(`/assets-v2/${name}`, url)
  await fs.writeFile(indexPath, html)
} catch {}
