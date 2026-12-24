/* A page left on screen as possibly old, because its read got no answer, is read again by itself: with a pause that grows
 * while it keeps failing, so that many open tabs do not keep a server down that is only half working (#4473). One timer
 * for the page on screen, whichever page that is (app.ts). */

/** Seconds before each next try; the last one stays. A little chance in each, so that tabs that failed together do not
 *  ask together. */
export const AGAIN_PAUSES=[5,10,20,40,60] as const;
export const AGAIN_CHANCE=0.2;

/** Never sooner than this after the last try, whoever asks: a tab looked at again and again, a connection
 *  that comes and goes. Only the person's own Retry, or another page, does not wait. */
export const AGAIN_FLOOR=AGAIN_PAUSES[0]*1000;

export interface ReadAgain{
  /** The page's read got no answer: `run` follows after the pause. Heard once per try, whoever else says so. */
  failed():void;
  /** A pause is running: nothing else reads the page again meanwhile. */
  paused():boolean;
  /** From the first pause again: the page was read, the person asked (Retry), or another page is on screen. */
  anew():void;
  /** The server or the connection is back. True: read now, by the caller. False: too soon, `run` follows. */
  back():boolean;
  /** The tab is looked at: a try put off while it was hidden is made now, once. Else the pause goes on. */
  shown():void;
}
export function readAgainAfter(run:()=>void):ReadAgain{
  let tries=0,timer=0,waiting=false,putOff=false,last=-Infinity;
  const stop=()=>{window.clearTimeout(timer);timer=0;putOff=false;};
  const after=(pause:number)=>{stop();waiting=true;
    timer=window.setTimeout(()=>{timer=0;if(document.hidden){putOff=true;return;}waiting=false;last=Date.now();run();},pause);};
  const early=()=>Math.min(AGAIN_FLOOR,last+AGAIN_FLOOR-Date.now());  // never longer, also when the computer's clock was set back
  return {
    failed(){if(waiting)return;last=Date.now();
      after(Math.max(AGAIN_FLOOR,AGAIN_PAUSES[Math.min(tries++,AGAIN_PAUSES.length-1)]*1000*(1-AGAIN_CHANCE+2*AGAIN_CHANCE*Math.random())));},
    paused:()=>waiting,
    anew(){stop();tries=0;waiting=false;},
    back(){stop();tries=0;waiting=false;const wait=early();if(wait>0){after(wait);return false;}last=Date.now();return true;},
    shown(){if(!putOff)return;tries=0;after(Math.max(0,early()));},
  };
}
