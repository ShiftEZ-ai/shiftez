import type {FixListLean,FixListLeanPatch} from './generated.js';

/** The page's half of packages/domain/fix_list_delta.py (issue 4305): an edit's patch turns the lean rows of the Fix list
 *  held into those a reload returns. Digests of the list before and after prove both, so the caller shows the result or
 *  reads the list again; it never shows a list the server does not have. Rows are never changed in place. */
export type LeanRow=FixListLean['causes'][number];

/** SHA-256 in one go: crypto.subtle only answers later, and the page draws from the reply at once. */
const K=new Uint32Array(64),START=new Uint32Array(8);
{const root=(x:number,p:number)=>{const r=Math.pow(x,p);return (r-Math.floor(r))*0x100000000;};
  for(let n=2,found=0;found<64;n++){let prime=true;for(let d=2;d*d<=n;d++)if(n%d===0){prime=false;break;}
    if(prime){if(found<8)START[found]=root(n,1/2);K[found++]=root(n,1/3);}}}
function sha256(text:string):string{
  const body=new TextEncoder().encode(text),bytes=new Uint8Array(((body.length+72)>>6)<<6),view=new DataView(bytes.buffer),h=START.slice(),w=new Uint32Array(64);
  bytes.set(body);bytes[body.length]=0x80;
  view.setUint32(bytes.length-8,Math.floor(body.length/0x20000000));view.setUint32(bytes.length-4,body.length<<3);
  for(let at=0;at<bytes.length;at+=64){
    for(let i=0;i<16;i++)w[i]=view.getUint32(at+i*4);
    for(let i=16;i<64;i++){const a=w[i-15],b=w[i-2];
      w[i]=w[i-16]+((a>>>7|a<<25)^(a>>>18|a<<14)^a>>>3)+w[i-7]+((b>>>17|b<<15)^(b>>>19|b<<13)^b>>>10);}
    let [a,b,c,d,e,f,g,j]=h;
    for(let i=0;i<64;i++){
      const t=j+((e>>>6|e<<26)^(e>>>11|e<<21)^(e>>>25|e<<7))+(e&f^~e&g)+K[i]+w[i]|0,u=((a>>>2|a<<30)^(a>>>13|a<<19)^(a>>>22|a<<10))+(a&b^a&c^b&c)|0;
      j=g;g=f;f=e;e=d+t|0;d=c;c=b;b=a;a=t+u|0;}
    h[0]+=a;h[1]+=b;h[2]+=c;h[3]+=d;h[4]+=e;h[5]+=f;h[6]+=g;h[7]+=j;}
  return [...h].map(x=>x.toString(16).padStart(8,'0')).join('');
}
/** The server's text for the same value: keys sorted, no spaces. */
const canonical=(v:unknown):string=>Array.isArray(v)?`[${v.map(canonical).join(',')}]`
  :v&&typeof v==='object'?`{${Object.keys(v).filter(k=>(v as Record<string,unknown>)[k]!==undefined).sort().map(k=>JSON.stringify(k)+':'+canonical((v as Record<string,unknown>)[k])).join(',')}}`
  :JSON.stringify(v);
export const digest=(v:unknown)=>sha256(canonical(v));

/** A row's content without its New mark, which the list says beside it. A row is worked out once (rows never change). */
const rowDigests=new WeakMap<LeanRow,string>();
const rowDigest=(row:LeanRow)=>{let d=rowDigests.get(row);
  if(!d){const {new:_,...content}=row;d=digest(content);rowDigests.set(row,d);}return d;};
export const listDigest=(rows:LeanRow[])=>digest(rows.map(r=>[rowDigest(r),r.new]));

type Difference={set?:unknown;in?:Record<string,Difference>;del?:string[];at?:Record<string,Difference>;cut?:string[];put?:[number,string][]};
/** `value` after a difference (fix_list_delta.py `difference` says its forms). */
function changed(value:unknown,d:Difference):unknown{
  if('set' in d)return d.set;
  if(d.in){const out={...value as Record<string,unknown>};for(const k of d.del||[])delete out[k];
    for(const [k,part] of Object.entries(d.in))out[k]=changed(out[k],part);return out;}
  if(d.at)return (value as unknown[]).map((x,i)=>d.at![i]?changed(x,d.at![i]):x);
  const cut=new Set(d.cut),out=(value as string[]).filter(x=>!cut.has(x));
  for(const [i,x] of d.put||[])out.splice(i,0,x);
  return out;
}
/** The rows after an edit, or null: the patch was made for another list, or it does not give the list the server has. */
export function patchedRows(rows:LeanRow[],delta:{cleared:string[];new:string[];new_marks?:string[]},patch:FixListLeanPatch):LeanRow[]|null{
  if(!patch.base||listDigest(rows)!==patch.base)return null;
  if(patch.base===patch.result)return rows;
  try{
    const old=new Map(rows.map(r=>[r.id,r])),place=patch.place as [number,string][],away=new Set([...delta.cleared,...place.map(([,id])=>id)]),added=new Set(delta.new_marks??delta.new);
    const order=rows.map(r=>r.id).filter(id=>!away.has(id));
    for(const [i,id] of place)order.splice(i,0,id);
    const now=order.map(id=>{const was=old.get(id),part=patch.rows[id] as Difference|undefined,isNew=added.has(id);
      if(was&&!part&&was.new===isNew)return was;
      const row={...(part?changed(was,part):was) as LeanRow,new:isNew};
      if(was&&!part)rowDigests.set(row,rowDigest(was));
      return row;});
    return listDigest(now)===patch.result?now:null;
  }catch{return null;}  // a patch this page cannot read is not this list's
}
