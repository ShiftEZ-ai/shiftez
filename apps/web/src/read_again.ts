/* A page left on screen as possibly old, because its read got no answer, is read again by itself: with a pause that grows
 * while it keeps failing, so that many open tabs do not keep a server down that is only half working (#4473). One timer
 * for the page on screen, whichever page that is (app.ts). */

/** Seconds before each next try; the last one stays. A little chance in each, so that tabs that failed together do not
 *  ask together. */
export const AGAIN_PAUSES=[5,10,20,40,60] as const;
export const AGAIN_CHANCE=0.2;

/** Never sooner than this after the last try ended, whoever asks: a tab looked at again and again, a connection that
 *  comes and goes. Only the person's own Retry, or another page, does not wait. */
export const AGAIN_FLOOR=AGAIN_PAUSES[0]*1000;

export interface ReadAgain{
  /** The page's read got no answer: `run` follows after the pause. Whoever says so of the same try adds none. */
  failed():void;
  /** The page was read: no pause is left over. */
  read():void;
  /** A read that tries again, on its way: it may wait for a button held down before it asks. Nothing else reads the page
   *  meanwhile, and what follows is counted from its end. */
  during<T>(read:Promise<T>):Promise<T>;
  /** Such a read is on its way. */
  trying():boolean;
  /** The page's last read failed, or the connection has just come back: the next read is a try. Never on a healthy page. */
  failing():boolean;
  /** A pause is running, or a try is on its way: nothing else reads the page again meanwhile. */
  paused():boolean;
  /** From the first pause again: the person asked (Retry), or another page is on screen. */
  anew():void;
  /** The server or the connection is back. True: read now, by the caller. False: too soon, `run` follows; or a try is on
   *  its way, and its end says what follows. */
  back():boolean;
  /** `run` follows, as soon as the floor allows: something changed while the page was being read. */
  later():void;
  /** The tab is looked at: a try put off while it was hidden is made now, once. Else the pause goes on. */
  shown():void;
}
export function readAgainAfter(run:()=>void):ReadAgain{
  let tries=0,timer=0,due=0,waiting=false,putOff=false,going=0,visit=0,failing=false,last=-Infinity;
  const stop=()=>{window.clearTimeout(timer);timer=0;putOff=waiting=false;};
  const after=(pause:number)=>{stop();waiting=true;due=Date.now()+pause;
    timer=window.setTimeout(()=>{timer=0;if(document.hidden){putOff=true;return;}waiting=false;run();},pause);};
  const early=()=>Math.min(AGAIN_FLOOR,last+AGAIN_FLOOR-Date.now());  // never longer, also when the computer's clock was set back
  const later=()=>after(Math.max(0,early()));
  return {
    failed(){last=Date.now();failing=true;
      if(waiting){if(due<last+AGAIN_FLOOR)after(AGAIN_FLOOR);return;}  // planned while this try was still going
      after(Math.max(AGAIN_FLOOR,AGAIN_PAUSES[Math.min(tries++,AGAIN_PAUSES.length-1)]*1000*(1-AGAIN_CHANCE+2*AGAIN_CHANCE*Math.random())));},
    read(){if(failing)last=Date.now();stop();tries=0;failing=false;},
    during(read){const mine=visit;going++;const end=()=>{if(mine!==visit)return;going--;last=Date.now();};read.then(end,end);return read;},
    trying:()=>going>0,failing:()=>failing,paused:()=>waiting||going>0,later,
    anew(){stop();tries=going=0;visit++;failing=false;},
    back(){tries=0;failing=true;if(going)return false;stop();if(early()>0){later();return false;}last=Date.now();return true;},
    shown(){if(!putOff)return;tries=0;later();},
  };
}
