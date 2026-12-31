/** Per-account tracking of the newest release notes version seen in this browser. */
import {store,stored} from './storage_names.js';

const SEMVER=/^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/;

export function parseSemver(version:string|null|undefined):[number,number,number]|null{
  if(!version)return null;
  const m=SEMVER.exec(version.trim());
  return m?[Number(m[1]),Number(m[2]),Number(m[3])]:null;
}

export function compareSemver(a:string,b:string):number{
  const pa=parseSemver(a),pb=parseSemver(b);
  if(!pa||!pb)return 0;
  for(let i=0;i<3;i++)if(pa[i]!==pb[i])return pa[i]<pb[i]?-1:1;
  return 0;
}

export function maxSemver(a:string|null|undefined,b:string|null|undefined):string|null{
  const pa=parseSemver(a),pb=parseSemver(b);
  if(pa&&pb)return compareSemver(a!,b!)>=0?a!.trim():b!.trim();
  return pa?a!.trim():pb?b!.trim():null;
}

const keyFor=(identityId:string)=>`releases-seen.${identityId}`;

export function readSeenRelease(identityId:string,storage?:Storage):string|null{
  if(!identityId)return null;
  try{
    const target=storage??(typeof localStorage==='undefined'?null:localStorage);
    const value=target?stored(target,keyFor(identityId)):null;
    return parseSemver(value)?value!.trim():null;
  }catch{return null;}
}

export function hasUnreadRelease(identityId:string,latestVersion:string|null|undefined,storage?:Storage):boolean{
  if(!identityId||!parseSemver(latestVersion))return false;
  const seen=readSeenRelease(identityId,storage);
  return !seen||compareSemver(latestVersion!,seen)>0;
}

export function markReleaseSeen(identityId:string,version:string|null|undefined,storage?:Storage):boolean{
  if(!identityId||!parseSemver(version))return false;
  const clean=version!.trim(),seen=readSeenRelease(identityId,storage);
  if(seen&&compareSemver(clean,seen)<=0)return false;
  try{
    const target=storage??(typeof localStorage==='undefined'?null:localStorage);
    if(!target)return false;
    store(target,keyFor(identityId),clean);
    return true;
  }catch{return false;}
}
