/** The installed app's icon number (D30): the unread inbox count, the bell's number. */
export function setBadge(unread:number){
  const n=navigator as Navigator&{setAppBadge?:(n:number)=>Promise<void>;clearAppBadge?:()=>Promise<void>};
  (unread>0?n.setAppBadge?.(unread):n.clearAppBadge?.())?.catch(()=>{});
}
