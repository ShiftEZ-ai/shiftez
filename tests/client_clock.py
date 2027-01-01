"""The virtual clock of client tests that run the compiled modules in Node: timers and Date.now, never real time.

While `virtualClock` is on, the earliest timer fires once nothing is being worked on (a digest, or an answer given through
`atWork` or `answerLate`) and the client has had 50 turns of the event loop to take it up. So an answer that does come beats
every timer, however busy the machine is. Turned on, it starts with the next timer set (`setTimeout(()=>{},0)` will do).
`until(what,f)` looks once a turn, so it sees each state between two timers; when nothing moves any more it gives up and
says what never came. CLOCK starts switched off; RUNNING_CLOCK is on from the start and has no intervals."""

CLOCK = r"""
const realSetTimeout=setTimeout;let clock=1e6,seq=0,pumping=false,virtualClock=false,working=0;const timers=new Map();Date.now=()=>clock;
const atWork=async p=>{working++;try{return await p;}finally{working--;}};
const answerLate=ms=>atWork(new Promise(r=>realSetTimeout(r,ms)));
const digest=crypto.subtle.digest.bind(crypto.subtle);crypto.subtle.digest=(...a)=>atWork(digest(...a));
const soon=(turns=50)=>{pumping=true;setImmediate(()=>working?soon():turns?soon(turns-1):pump());};
const pump=()=>{pumping=false;if(!virtualClock)return;let next=null;for(const [id,t] of timers)if(!next||t.at<next[1].at)next=[id,t];if(!next)return;
  timers.delete(next[0]);clock=Math.max(clock,next[1].at);next[1].run();if(timers.size&&!pumping)soon();};
globalThis.setTimeout=(fn,ms=0,...args)=>{const id=++seq;timers.set(id,{at:clock+ms,run:()=>fn(...args)});if(virtualClock&&!pumping)soon();return id;};
globalThis.clearTimeout=id=>{timers.delete(id);};
const until=async(what,f)=>{for(let still=0,at=clock;!f();still++){if(working||clock!==at){still=0;at=clock;}
  if(still>10000)throw new Error('never: '+what);await new Promise(r=>setImmediate(r));}};
"""
RUNNING_CLOCK = CLOCK + "virtualClock=true;globalThis.setInterval=()=>0;globalThis.clearInterval=()=>{};\n"
