import {createHash} from 'node:crypto'; import {promises as fs} from 'node:fs'; import {join,relative,basename} from 'node:path'; import {gzipSync,brotliCompressSync,constants} from 'node:zlib'
const root=new URL('../dist/',import.meta.url).pathname
async function files(dir){const out=[]; for(const e of await fs.readdir(dir,{withFileTypes:true})){const p=join(dir,e.name); if(e.isDirectory())out.push(...await files(p)); else out.push(p)} return out}
const all=await files(root); const assets=all.filter(p=>/\.(js|css|woff2?|ttf|otf)$/.test(p)); const entries={}; let digestInput=''
for(const p of assets){const data=await fs.readFile(p); const digest=createHash('sha256').update(data).digest('hex').slice(0,16); const name=basename(p); const target=join(root,'assets-v2',digest,name); await fs.mkdir(join(root,'assets-v2',digest),{recursive:true}); if(p!==target){await fs.copyFile(p,target); await fs.unlink(p)} await fs.writeFile(`${target}.br`,brotliCompressSync(data,{params:{[constants.BROTLI_PARAM_QUALITY]:11}})); await fs.writeFile(`${target}.gz`,gzipSync(data,{level:9})); entries[`/${relative(root,target)}`]={digest,bytes:data.byteLength}; digestInput+=digest
}
const digest=createHash('sha256').update(digestInput).digest('hex').slice(0,16); const css=Object.keys(entries).filter(k=>k.endsWith('.css')); const swShellFiles=Object.keys(entries).flatMap(k=>[k,`${k}.br`,`${k}.gz`]); await fs.writeFile(join(root,'asset-manifest.json'),JSON.stringify({digest,entries,css,swShellFiles},null,2)+'\n')
const indexPath=join(root,'index.html');
try {
  let html=await fs.readFile(indexPath,'utf8');
  for (const [url, meta] of Object.entries(entries)) { const oldUrl = `/assets-v2/${basename(url)}`; html = html.replaceAll(oldUrl, url); }
  await fs.writeFile(indexPath, html);
} catch {}
