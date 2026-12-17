/** Browser state under the neutral storage prefix, and, while a deployment's tabs move off the previous bundle, under
 *  that bundle's prefix too (issue 1269). The deployment names the previous prefix (ROTA_LEGACY_CLIENT_PREFIX, served
 *  in this meta tag); unset, the client keeps its state under the neutral name only. During the transition a value is
 *  kept under both names, so a tab on the previous bundle (a rollback, or a tab opened before the deploy) and a tab on
 *  this one share it.
 *
 *  The neutral copy records the previous-name value it was written beside. When the two no longer match, a tab on the
 *  previous bundle wrote or cleared the value since, and the previous name holds the current value: a stale neutral
 *  copy is never read. Written with no previous prefix, the copy records none. */
export const LEGACY_PREFIX:string|null=typeof document==='undefined'||typeof document.querySelector!=='function'?null:
  document.querySelector<HTMLMetaElement>('meta[name="rota-legacy-client-prefix"]')?.content||null;
/** When this device last signed out (localStorage), under every name in use: a tab restored from the page cache, on
 *  either bundle, can tell. It outlives the account's device memory (account_memory.ts), so those tabs can still read it. */
export const SIGNED_OUT_AT='rota.signed-out-at',LEGACY_SIGNED_OUT_AT=LEGACY_PREFIX&&`${LEGACY_PREFIX}.signed-out-at`;
export const SIGNED_OUT_KEYS=[SIGNED_OUT_AT,...LEGACY_SIGNED_OUT_AT?[LEGACY_SIGNED_OUT_AT]:[]];
/** The cross-tab sign-out channels, the neutral one first. */
export const SESSION_CHANNELS=['rota-session',...LEGACY_PREFIX?[`${LEGACY_PREFIX}-session`]:[]];

type NeutralCopy={value:string;legacy:string|null};
const legacyName=(name:string)=>LEGACY_PREFIX&&`${LEGACY_PREFIX}.${name}`;

/** The current value of `name` (null when there is none). Storage errors reach the caller, which keeps its own fallback. */
export function stored(storage:Storage,name:string):string|null{
  const previous=legacyName(name),legacy=previous?storage.getItem(previous):null;
  try{
    const copy=JSON.parse(storage.getItem(`rota.${name}`)??'null') as Partial<NeutralCopy>|null;
    if(copy&&typeof copy.value==='string'&&(!previous||copy.legacy===legacy))return copy.value;
  }catch{/* not a neutral copy: the previous name, if any, holds the value */}
  return legacy;
}

/** Writes `value` under each name in use, the previous name first, or clears them (null). A refused write throws:
 *  refused by the previous name, nothing changed; refused after it, the mismatch makes that new value the one read.
 *  Clearing tries each name even when the other refuses, then throws. A caller that must know what holds reads it back. */
export function store(storage:Storage,name:string,value:string|null){
  const previous=legacyName(name);
  if(value!==null){
    if(previous)storage.setItem(previous,value);
    storage.setItem(`rota.${name}`,JSON.stringify({value,legacy:previous?value:null} satisfies NeutralCopy));
    return;
  }
  let refused=false,error:unknown;
  for(const key of previous?[previous,`rota.${name}`]:[`rota.${name}`]){
    try{storage.removeItem(key);}catch(e){if(!refused){refused=true;error=e;}}
  }
  if(refused)throw error;
}
