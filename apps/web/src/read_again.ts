/* A page left on screen as possibly old, because its read got no answer, is read again by itself: with a pause that grows
 * while it keeps failing, so that many open tabs do not keep a server down that is only half working (#4473). One timer
 * for the page on screen, whichever page that is (app.ts). */

/** Seconds before each next try; the last one stays. A little chance in each, so that tabs that failed together do not
 *  ask together. */
export const AGAIN_PAUSES=[5,10,20,40,60] as const;
export const AGAIN_CHANCE=0.2;

export interface ReadAgain{
  /** The page's read got no answer: `run` follows after the pause. Heard once per try, whoever else says so. */
  failed():void;
  /** A pause is running: nothing else reads the page again meanwhile. */
  paused():boolean;
  /** From the first pause again: the page was read, the person asked (Retry), or another page is on screen. */
  anew():void;
  /** The tab is looked at again: a try that waited for it is made now. */
  shown():void;
}
export function readAgainAfter(run:()=>void):ReadAgain{
  let tries=0,timer=0,waiting=false;
  const anew=()=>{window.clearTimeout(timer);timer=0;tries=0;waiting=false;};
  return {
    failed(){if(waiting)return;waiting=true;
      const pause=AGAIN_PAUSES[Math.min(tries++,AGAIN_PAUSES.length-1)]*1000*(1-AGAIN_CHANCE+2*AGAIN_CHANCE*Math.random());
      timer=window.setTimeout(()=>{timer=0;if(document.hidden)return;waiting=false;run();},pause);},  // hidden: it waits for shown()
    paused:()=>waiting,anew,
    shown(){if(!waiting)return;anew();run();},
  };
}
