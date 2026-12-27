import {departmentToday} from './dom.js';

type Mounted={check:()=>void;clear:()=>void};
const mounted=new Set<Mounted>(),TOGETHER=300;
let due=0,clock=0,day='';
const checkSoon=()=>{if(!due&&mounted.size)due=window.setTimeout(()=>{due=0;for(const m of [...mounted])m.check();
  if(!mounted.size){window.clearInterval(clock);clock=0;}},TOGETHER);};
if(typeof window!=='undefined')for(const change of ['reads-forgotten','rota-saved'])window.addEventListener(change,checkSoon);
if(typeof window!=='undefined')window.addEventListener('rota-session-changed',()=>{for(const m of mounted)m.clear();checkSoon();});
/** Register an open person view for the shared live-update pulse. Returns its unmount function. */
export function followPersonLive(m:Mounted){
  mounted.add(m);day||=departmentToday();
  clock||=window.setInterval(()=>{const now=departmentToday();if(now!==day){day=now;checkSoon();}},15_000);
  return ()=>{mounted.delete(m);};
}
