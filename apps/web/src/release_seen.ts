/** Per-account tracking, parsing, ordering, and display formatting for SemVer and CalVer release versions. */
import {RELEASE_VERSION_PATTERN} from './generated.js';
import {store,stored} from './storage_names.js';

export type ParsedReleaseVersion=[0,number,number,number,0]|[1,number,number,number,number];

const RELEASE_RE=new RegExp(RELEASE_VERSION_PATTERN);
const MONTHS=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'] as const;

export function parseReleaseVersion(version:string|null|undefined):ParsedReleaseVersion|null{
  if(!version)return null;
  const clean=version.trim();
  if(!RELEASE_RE.test(clean))return null;
  const parts=clean.split('.').map(Number);
  if(parts.length===3)return [0,parts[0],parts[1],parts[2],0];
  if(parts.length===4){
    const [year,month,day,seq]=parts;
    const check=new Date(Date.UTC(year,month-1,day));
    if(check.getUTCFullYear()!==year||check.getUTCMonth()!==month-1||check.getUTCDate()!==day)return null;
    return [1,year,month,day,seq];
  }
  return null;
}

export function isCalVer(version:string|null|undefined):boolean{
  return parseReleaseVersion(version)?.[0]===1;
}

export function compareReleaseVersion(a:string,b:string):number{
  const pa=parseReleaseVersion(a),pb=parseReleaseVersion(b);
  if(!pa||!pb)return 0;
  for(let i=0;i<5;i++)if(pa[i]!==pb[i])return pa[i]<pb[i]?-1:1;
  return 0;
}

export function maxReleaseVersion(a:string|null|undefined,b:string|null|undefined):string|null{
  const pa=parseReleaseVersion(a),pb=parseReleaseVersion(b);
  if(pa&&pb)return compareReleaseVersion(a!,b!)>=0?a!.trim():b!.trim();
  return pa?a!.trim():pb?b!.trim():null;
}

/** Ultra-compact top-bar pill label: "Dec 30" for CalVer, "v0.1.9" for SemVer. */
export function formatCompactReleaseLabel(version:string|null|undefined,fallback=''):string{
  const parsed=parseReleaseVersion(version);
  if(!parsed)return fallback?`v${fallback}`:'';
  if(parsed[0]===1)return `${MONTHS[parsed[2]-1]} ${parsed[3]}`;
  return `v${version!.trim()}`;
}

/** Exact build identity for tooltips, About, and feedback payloads: "2026.12.30.1 · abc1234" or "v0.1.9 · abc1234". */
export function formatBuildIdentity(version:string|null|undefined,commit?:string|null):string{
  const clean=(version||'').trim();
  const parsed=parseReleaseVersion(clean);
  const head=parsed?(parsed[0]===1?clean:`v${clean}`):clean;
  const short=(commit||'').trim().slice(0,7);
  return [head,short].filter(Boolean).join(' · ');
}

/** True only when both the stamped web bundle commit and live server commit are known and differ. */
export function hasBuildCommitSkew(webCommit:string|null|undefined,deployedCommit:string|null|undefined):boolean{
  const own=(webCommit||'').trim().toLowerCase(),live=(deployedCommit||'').trim().toLowerCase();
  return Boolean(own&&live&&own!==live);
}

// Compatibility aliases for existing callers and tests.
export const parseSemver=parseReleaseVersion;
export const compareSemver=compareReleaseVersion;
export const maxSemver=maxReleaseVersion;

const keyFor=(identityId:string)=>`releases-seen.${identityId}`;

export function readSeenRelease(identityId:string,storage?:Storage):string|null{
  if(!identityId)return null;
  try{
    const target=storage??(typeof localStorage==='undefined'?null:localStorage);
    const value=target?stored(target,keyFor(identityId)):null;
    return parseReleaseVersion(value)?value!.trim():null;
  }catch{return null;}
}

export function hasUnreadRelease(identityId:string,latestVersion:string|null|undefined,storage?:Storage):boolean{
  if(!identityId||!parseReleaseVersion(latestVersion))return false;
  const seen=readSeenRelease(identityId,storage);
  return !seen||compareReleaseVersion(latestVersion!,seen)>0;
}

export function markReleaseSeen(identityId:string,version:string|null|undefined,storage?:Storage):boolean{
  if(!identityId||!parseReleaseVersion(version))return false;
  const clean=version!.trim(),seen=readSeenRelease(identityId,storage);
  if(seen&&compareReleaseVersion(clean,seen)<=0)return false;
  try{
    const target=storage??(typeof localStorage==='undefined'?null:localStorage);
    if(!target)return false;
    store(target,keyFor(identityId),clean);
    return true;
  }catch{return false;}
}
