"""The live preview's model stays at the state it installed (gaps, late snapshots, emptied
sessions); a viewer's Still choice is kept with their display preferences; a fill that cannot fly gives its flight slot back. Real compiled client
modules in Node, with the few browser globals the imports touch."""
import json
import subprocess


# Enough of a browser for the client modules to load (dom.js and feedback_context.js run code at import).
GLOBALS = ("const t=new EventTarget();let listeners=0;globalThis.window=globalThis;"
           "globalThis.addEventListener=(...a)=>{listeners++;t.addEventListener(...a);};"
           "globalThis.removeEventListener=t.removeEventListener.bind(t);globalThis.dispatchEvent=t.dispatchEvent.bind(t);"
           "globalThis.location={hash:''};globalThis.history={pushState(){},replaceState(){}};"
           "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
           "const store=new Map();globalThis.sessionStorage={getItem:k=>store.get(k)??null,setItem:(k,v)=>store.set(k,v)};"
           "const onPage=[];globalThis.document={cookie:'',addEventListener(){},querySelectorAll:s=>s==='[data-live-pause]'?onPage:[]};")


def node(client_modules, module, body):
    script = f"{GLOBALS}const m=await import({json.dumps((client_modules/module).as_uri())});{body}"
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


# A model on a draft where session s1 has a and s2 has b; `ev(seq, adds, removes)` is a detail-only live event.
MODEL = ("const ev=(seq,adds=[],removes=[],truncated=false)=>({seq,truncated,adds:adds.map(([shift,person])=>({shift,person})),"
         "removes:removes.map(([shift,person])=>({shift,person}))});"
         "const snap=(seq,pairs)=>({seq,pairs:pairs.map(([shift,person])=>({shift,person}))});"
         "const x=m.liveModel(['s1|a','s2|b'],s=>s!=='ctx');const state=()=>{x.take();return [...x.target].sort();};")


def test_a_snapshot_after_missed_events_empties_the_session_the_solver_emptied(client_modules):
    out = node(client_modules, 'autoschedule_motion.js', MODEL + (
        # Events 1-2 dropped from the buffer, 3 truncated: lost until a snapshot; it has nobody on s1 any more.
        "x.observe([ev(3,[],[],true)]);const lost=x.lost;"
        "x.install(snap(3,[['s2','b'],['s3','a'],['ctx','z']]));"
        "console.log(JSON.stringify({lost,after:x.lost,state:state()}));"))
    assert out == {'lost': True, 'after': False, 'state': ['s2|b', 's3|a']}  # s1|a gone; context pairs stay out


def test_a_late_snapshot_replays_the_events_seen_after_it(client_modules):
    out = node(client_modules, 'autoschedule_motion.js', MODEL + (
        # Event 1 missed; 2 and 4 seen (3 missed too); the snapshot read for the gap answers with seq 3, after 4 arrived.
        "x.observe([ev(2,[['s4','c']]),ev(4,[['s5','d']],[['s2','b']])]);const lost=x.lost;"
        "x.install(snap(3,[['s1','a'],['s2','b'],['s4','c']]));const replayed=state();"
        "x.observe([ev(4,[['s5','d']],[['s2','b']]),ev(5,[['s6','e']])]);"
        "console.log(JSON.stringify({lost,replayed,after:x.lost,final:state(),seen:x.seen}));"))
    assert out['lost'] is True
    assert out['replayed'] == ['s1|a', 's4|c', 's5|d']  # 4 replayed on the installed 3, not ignored
    assert out['after'] is False and out['final'] == ['s1|a', 's4|c', 's5|d', 's6|e'] and out['seen'] == 5


def test_a_snapshot_older_than_the_installed_state_changes_nothing_and_a_gap_waits_for_a_newer_one(client_modules):
    out = node(client_modules, 'autoschedule_motion.js', MODEL + (
        "x.observe([ev(1,[['s3','c']]),ev(2,[['s4','d']])]);x.install(snap(1,[['s1','a']]));const kept=state();"
        # 3 is missing and 4 is seen: a snapshot at 2 cannot install past the gap, so the model stays lost.
        "x.observe([ev(4,[['s5','e']])]);x.install(snap(2,[['s1','a'],['s3','c'],['s4','d']]));const waiting=x.lost;"
        "x.install(snap(4,[['s1','a'],['s5','e']]));"
        "console.log(JSON.stringify({kept,waiting,after:x.lost,final:state()}));"))
    assert out['kept'] == ['s1|a', 's2|b', 's3|c', 's4|d']
    assert out['waiting'] is True and out['after'] is False and out['final'] == ['s1|a', 's5|e']


def test_in_order_events_apply_without_a_snapshot(client_modules):
    out = node(client_modules, 'autoschedule_motion.js', MODEL + (
        "x.observe([ev(2,[['s3','c']]),ev(1,[['s1','c']],[['s1','a']])]);x.observe([ev(1,[['s9','z']])]);"
        "console.log(JSON.stringify({lost:x.lost,state:state()}));"))
    assert out == {'lost': False, 'state': ['s1|c', 's2|b', 's3|c']}  # a repeated event is not applied twice


def test_catch_up_preserves_cancelled_and_closed_duties_while_active_sessions_can_empty(client_modules):
    logic = json.dumps((client_modules/'planner_logic.js').as_uri())
    out = node(client_modules, 'autoschedule_motion.js', (
        f"const logic=await import({logic});"
        "const shifts=new Map([['cancelled',{cancelled:true}],['closed',{closed:true}],['active',{}]]);"
        "const x=m.liveModel(['cancelled|a','closed|b','active|c'],s=>shifts.has(s)&&!logic.isClosed(shifts.get(s)));"
        "x.observe([{seq:3,truncated:true,adds:[],removes:[]}]);x.install({seq:3,pairs:[]});x.take();"
        "const caught=[...x.target].sort();"
        "x.observe([{seq:4,truncated:false,adds:[{shift:'active',person:'d'},{shift:'closed',person:'z'}],"
        "removes:[{shift:'cancelled',person:'a'},{shift:'closed',person:'b'}]}]);x.take();"
        "console.log(JSON.stringify({caught,final:[...x.target].sort(),lost:x.lost}));"))
    assert out == {'caught': ['cancelled|a', 'closed|b'],
                   'final': ['active|d', 'cancelled|a', 'closed|b'], 'lost': False}


def test_configuration_preview_builds_rows_the_people_view_can_discover(client_modules):
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', (
        "const dataAttr=k=>'data-'+k.replace(/[A-Z]/g,c=>'-'+c.toLowerCase());"
        "const made=[];globalThis.Node=class {constructor(tag=''){this.tagName=tag.toUpperCase();this.className='';this.textContent='';"
        "this.children=[];this.attrs={};this.style={setProperty(){}};"
        "this.dataset=new Proxy(Object.create(null),{"
        "get:(_,k)=>this.attrs[dataAttr(k)],"
        "set:(_,k,v)=>{this.setAttribute(dataAttr(k),v);return true;},"
        "deleteProperty:(_,k)=>delete this.attrs[dataAttr(k)]});made.push(this);}"
        "setAttribute(k,v){this.attrs[k]=String(v);}getAttribute(k){return this.attrs[k]??null;}removeAttribute(k){delete this.attrs[k];}"
        "append(){}replaceChildren(){}querySelectorAll(){return [];}querySelector(){return null;}};"
        "document.createElement=tag=>new Node(tag);document.createTextNode=()=>new Node();"
        "globalThis.setTimeout=()=>0;globalThis.clearTimeout=()=>{};"
        "const host={replaceChildren(){}};"
        f"const settings=(await import({options})).animationSettings(undefined);m.preview(host,()=>settings);"
        "const rows=made.filter(n=>n.className==='pg-row person-group');"
        "console.log(JSON.stringify(rows.map(n=>({person:n.attrs['data-row-person'],legacy:'data-person' in n.attrs}))));"))
    assert out == [{'person': person, 'legacy': False} for person in 'abcde']


def test_still_motion_is_the_viewers_own_choice_and_sign_out_forgets_it(client_modules):
    """REQ-MOTION: no Pause buttons; a personal Still choice (account menu) kept with the viewer's display preferences."""
    out = node(client_modules, 'theme.js', (
        "globalThis.localStorage=globalThis.sessionStorage;globalThis.localStorage.removeItem=k=>store.delete(k);"
        "document.documentElement={removeAttribute(){},setAttribute(){}};globalThis.getComputedStyle=()=>({getPropertyValue:()=>''});"
        "const before=m.motionStill();m.setMotionStill(true);const kept=JSON.parse(store.get('rota.prefs')).still;"
        "m.setMotionStill(false);const off=JSON.parse(store.get('rota.prefs')).still??null;m.setMotionStill(true);m.clearPrefs();"
        "console.log(JSON.stringify({before,kept,off,cleared:m.motionStill()}));"))
    assert out == {'before': False, 'kept': True, 'off': None, 'cleared': False}


def test_fills_for_filtered_out_people_rows_give_their_flight_slots_back(client_modules):
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', (
        "const grid={querySelectorAll:()=>[],querySelector:()=>null};"  # People view with every row filtered out
        "const ctx={shift:()=>undefined,day:()=>'1',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        "const view=m.peopleView(grid,ctx),f={add(){}},settings=(await import(" + options + ")).animationSettings(undefined);"
        "m.play(view,Array.from({length:40},(_,i)=>({t:'fill',s:'s'+i,p:'p'+i})),settings,f);"
        "console.log(JSON.stringify({flying:m.inFlight(),cap:settings.max_concurrent_flights}));"))
    assert out == {'flying': 0, 'cap': 16}


def test_a_step_awaited_for_a_view_that_has_gone_never_resumes_it(client_modules):
    """Rota A's delayed job read or lazy module load resolves after B is shown; nothing
    after the await runs for A (no liveRun(A) disposing B's run, no finish card with A's Apply)."""
    out = node(client_modules, 'generation_options.js', (
        "let resolveA,resolveB,shown='A';const ran=[];"
        "const forA=m.whileFresh(()=>shown==='A'),forB=m.whileFresh(()=>shown==='B');"
        "let stale='';"
        "const staleStep=forA(new Promise(r=>{resolveA=r;})).catch(e=>{stale=e.name;});"
        "shown='B';forB(new Promise(r=>{resolveB=r;})).then(v=>ran.push('B:'+v));"
        "resolveA('job');resolveB('job');await staleStep;await new Promise(r=>setTimeout(r,10));"
        # A failed read still reaches its handler (the panel's own checks decide what to say).
        "let caught='';await forA(Promise.reject(new Error('down'))).catch(e=>{caught=e.message;});"
        "console.log(JSON.stringify({ran,caught,stale}));"))
    assert out == {'ran': ['B:job'], 'caught': 'down', 'stale': 'StaleViewError'}


def test_a_chip_the_preview_changes_is_a_copy_without_its_saved_actions(client_modules):
    """A relabelled or swapped saved chip is replaced by a copy with no listeners (click,
    menu, hover card, drag), aria-disabled and without its rule mark; a chip already copied is kept."""
    out = node(client_modules, 'autoschedule_live.js', (
        "const node=(attrs,listeners)=>{const n={attrs,listeners,dataset:{},classes:new Set(['pchip','draggable']),"
        "setAttribute(k,v){n.attrs[k]=v;},removeAttribute(k){delete n.attrs[k];},classList:{remove:c=>n.classes.delete(c)},"
        "cloneNode(){const y=node({...n.attrs},[]);Object.assign(y.dataset,n.dataset);return y;},replaceWith(y){n.replaced=y;}};return n;};"
        "const x=node({draggable:'true',title:'Drag'},['click','contextmenu','dragstart']);Object.assign(x.dataset,{rk:'{}',rkCard:'1'});"
        "const y=m.frozen(x);const again=m.frozen(y);"
        "console.log(JSON.stringify({replaced:x.replaced===y,listeners:y.listeners.length,disabled:y.attrs['aria-disabled'],"
        "draggable:'draggable' in y.attrs,title:'title' in y.attrs,rk:'rk' in y.dataset,card:'rkCard' in y.dataset,"
        "marked:'livePreview' in y.dataset,kept:again===y&&!y.replaced,none:m.frozen(null)}));"))
    assert out == {'replaced': True, 'listeners': 0, 'disabled': 'true', 'draggable': False, 'title': False,
                   'rk': False, 'card': False, 'marked': True, 'kept': True, 'none': None}


def test_idle_panel_redraws_leave_exactly_one_live_pulse_listener(client_modules):
    """Each redrawn scheduling panel replaces the previous panel's live-pulse listener."""
    out = node(client_modules, 'generation_options.js', (
        "const own=m.ownedListener('live-pulse');let woken=[];"
        "for(let i=0;i<20;i++)own(()=>woken.push(i));"  # 20 idle Week/People redraws, no pulse in between
        "dispatchEvent(new Event('live-pulse'));console.log(JSON.stringify(woken));"))
    assert out == [19]


def test_a_delayed_finish_survives_a_week_people_redraw(client_modules):
    """The finishing run's id stays until its finish lands, so the panel drawn while the
    first panel's read was pending (Week → People) finishes it; the first panel's continuation never resumes."""
    out = node(client_modules, 'generation_options.js', (
        "const state={live:'job1'};let view='week';const finished=[];let release;"
        "const panel=name=>{const ours=m.whileFresh(()=>view===name);"
        "return m.liveFinisher(state,id=>ours(new Promise(r=>{release=r;})).then(()=>finished.push(name+':'+id)));};"
        "const week=panel('week');week();week();"  # a second read while pending starts no second finish
        "const held=release;view='people';const people=panel('people');people();const during=state.live;"
        "held();release();await new Promise(r=>setTimeout(r,10));people();"
        "console.log(JSON.stringify({during,finished,live:state.live}));"))
    assert out == {'during': 'job1', 'finished': ['people:job1'], 'live': ''}


# A Week cell in a minimal DOM: enough of Element for weekView with instant changes (Resume reconciling).
FAKE_DOM = (
    r"class N{constructor(t){this.tag=t;this.kids=[];this.parentElement=null;this.attrs={};this.dataset={};this._t='';}"
    r"get className(){return this.attrs.class||'';}set className(v){this.attrs.class=v;}"
    r"get classList(){const s=()=>this.className.split(/\s+/).filter(Boolean);return{contains:c=>s().includes(c),"
    r"add:c=>{if(!s().includes(c))this.className=[...s(),c].join(' ');},remove:c=>{this.className=s().filter(x=>x!==c).join(' ');}};}"
    r"setAttribute(k,v){if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-(.)/g,(_,c)=>c.toUpperCase())]=v;else this.attrs[k]=v;}"
    r"getAttribute(k){return k.startsWith('data-')?this.dataset[k.slice(5)]??null:this.attrs[k]??null;}removeAttribute(k){delete this.attrs[k];}"
    r"get textContent(){return this._t+this.kids.map(k=>k.textContent).join('');}set textContent(v){this._t=String(v);this.kids=[];}"
    r"get firstElementChild(){return this.kids[0]||null;}get tagName(){return this.tag.toUpperCase();}"
    r"replaceChildren(...ns){this.textContent='';this.append(...ns);}"
    r"append(...ns){for(const n of ns){if(typeof n==='string'){this._t+=n;continue;}n.remove();n.parentElement=this;this.kids.push(n);}}"
    r"remove(){const p=this.parentElement;if(p){p.kids.splice(p.kids.indexOf(this),1);this.parentElement=null;}}"
    r"before(n){const p=this.parentElement;n.remove();n.parentElement=p;p.kids.splice(p.kids.indexOf(this),0,n);}"
    r"replaceWith(...ns){for(const n of ns)this.before(n);this.remove();}get children(){return[...this.kids];}getAnimations(){return[];}animate(){return{};}"
    r"closest(s){let n=this;while(n&&!n.matches(s))n=n.parentElement;return n;}"
    r"matches(s){const cls=[...s.replace(/:not\([^)]*\)|\[[^\]]*\]/g,'').matchAll(/\.([\w-]+)/g)].map(x=>x[1]);"
    r"const nots=[...s.matchAll(/:not\(\.([\w-]+)\)/g)].map(x=>x[1]),at=[...s.matchAll(/\[data-([\w-]+)=\x22([^\x22]*)\x22\]/g)];"
    r"return cls.every(c=>this.classList.contains(c))&&!nots.some(c=>this.classList.contains(c))&&at.every(([,k,v])=>this.dataset[k]===v);}"
    r"all(){return this.kids.flatMap(k=>[k,...k.all()]);}querySelector(s){return this.all().find(n=>n.matches(s))||null;}"
    r"querySelectorAll(s){return this.all().filter(n=>n.matches(s));}}"
    r"globalThis.Node=N;globalThis.CSS={escape:s=>s};document.createElement=t=>new N(t);document.createTextNode=t=>t;"
)

# The fake DOM plus clicks: listeners kept per node, click() runs them once each.
CLICKS = (r"N.prototype.addEventListener=function(k,f){(this.on??={})[k]=[...(this.on[k]||[]),f];};"
          r"N.prototype.click=function(){for(const f of this.on?.click||[])f({target:this,stopPropagation(){}});};")


def test_a_week_session_emptied_on_resume_keeps_its_cell_for_the_next_fill(client_modules):
    """With Open places hidden, an instant leave (or a shift away) removes a session's
    last chip; its cell is taken before it goes, so the gap and a later fill land there instead of being dropped."""
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + (
        "const ctx={shift:()=>undefined,day:()=>'1',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        "const settings=(await import(" + options + ")).animationSettings(undefined),f={add(o){o.first?.();o.write();o.last?.();o.play?.();}};"
        "const grid=document.createElement('div'),cells={};"
        "for(const s of ['s1','s2']){const cell=cells[s]=document.createElement('div');cell.className='wk-cell';grid.append(cell);"
        "const chip=document.createElement('span');chip.className='pchip duty-teal';chip.dataset.shift=s;chip.dataset.person=s==='s1'?'a':'c';chip.dataset.livePreview='';cell.append(chip);}"
        "const view=m.weekView(grid,ctx),seen=s=>cells[s].kids.map(k=>k.dataset.person||k.textContent);"
        "m.play(view,[{t:'leave',s:'s1',p:'a'}],settings,f,true);const emptied=seen('s1');"
        "m.play(view,[{t:'fill',s:'s1',p:'b'}],settings,f,true);const refilled=seen('s1');"
        "m.play(view,[{t:'shift',from:'s2',to:'s1',p:'c'},{t:'fill',s:'s2',p:'d'}],settings,f,true);"
        "console.log(JSON.stringify({emptied,refilled,s1:seen('s1'),s2:seen('s2')}));"))
    assert out == {'emptied': ['+ 1 open place'], 'refilled': ['b'], 's1': ['b', 'c'], 's2': ['d']}


def test_a_week_redraw_mid_run_fits_its_busy_cells_once_per_frame(client_modules):
    """Every change so far is replayed in one frame on a redrawn grid: the "+N more" cells are looked for once, not per change."""
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    motion = json.dumps((client_modules/'autoschedule_motion.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + (
        "const ctx={shift:()=>undefined,day:()=>'1',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        "const settings=(await import(" + options + ")).animationSettings(undefined),frames=[],f=(await import(" + motion + ")).frameBatcher(run=>frames.push(run));"
        "const grid=document.createElement('div'),ops=[];"
        "for(let i=0;i<50;i++){const cell=document.createElement('div'),chip=document.createElement('span');cell.className='wk-cell';grid.append(cell);cell.append(chip);"
        "chip.className='pchip duty-teal';Object.assign(chip.dataset,{shift:'s'+i,person:'a',livePreview:''});ops.push({t:'fill',s:'s'+i,p:'b'});}"
        "const real=grid.querySelectorAll.bind(grid);let fits=0;grid.querySelectorAll=s=>{if(s.includes('[data-limit]'))fits++;return s.includes(':has(')?[]:real(s);};"
        "const view=m.weekView(grid,ctx);m.play(view,ops,settings,f,true);frames.splice(0).forEach(run=>run());const first=fits;"
        "m.play(view,[{t:'leave',s:'s1',p:'b'}],settings,f,true);frames.splice(0).forEach(run=>run());"
        "console.log(JSON.stringify({first,next:fits,filled:grid.kids.filter(c=>c.kids.length===2).length}));"))
    assert out == {'first': 1, 'next': 2, 'filled': 50}


def test_a_page_nobody_sees_plays_nothing_and_then_shows_the_sum(client_modules):
    """Behind another tab the better schedules pile up unplayed; seen again, the grid goes straight to the latest one."""
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + (
        "const day=n=>'2026-10-04T'+n+':00:00Z',shift={id:'s1',start:day('08'),end:day('16'),participants:[{id:'x',person_id:'a'}]};"
        "const host=document.createElement('div'),grid=document.createElement('div'),cell=document.createElement('div'),chip=document.createElement('span');"
        "host.dataset.viewKey='w|week';host.append(grid);grid.className='wk-grid';grid.append(cell);cell.className='wk-cell';cell.append(chip);"
        "chip.className='pchip duty-teal';Object.assign(chip.dataset,{shift:'s1',person:'a',livePreview:''});"
        "const list=Object.getOwnPropertyDescriptor(N.prototype,'classList').get;Object.defineProperty(N.prototype,'classList',{get(){const c=list.call(this);return {...c,toggle:(k,on)=>on?c.add(k):c.remove(k)};}});"
        "N.prototype.style={setProperty(){}};N.prototype.contains=()=>false;Object.defineProperty(N.prototype,'isConnected',{get(){return true;}});N.prototype.getAnimations=()=>[];"
        "host.querySelector=s=>s.includes('.wk-grid')?grid:null;document.getElementById=id=>id==='schedule-view'?host:null;document.querySelector=()=>null;"
        "let frames=[];globalThis.requestAnimationFrame=f=>frames.push(f);globalThis.cancelAnimationFrame=()=>{};"
        "const run=m.liveRun('j',{data:{workspace:{id:'w'},shifts:[shift]},settings:()=>({mode:'fade',speed:1,max_updates_per_second:1000,step_change:'retype',max_concurrent_flights:1}),"
        "day:()=>'2026-10-04',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p,read:async()=>({}),redraw(){}},true);"
        "const pair=p=>({shift_id:'s1',person_id:p}),ev=(seq,adds,removes)=>({kind:'improvement',seq,adds:adds.map(pair),removes:removes.map(pair),truncated:false});"
        "const seen=()=>cell.kids.map(k=>k.dataset.person),drain=()=>{const f=frames;frames=[];f.forEach(run=>run());};"
        "run.tick();run.tick();drain();"
        "const events=[ev(1,['b'],['a']),ev(2,['c'],['b']),ev(3,['d'],['c'])];document.hidden=true;"
        "for(let n=1;n<=3;n++)run.update({id:'j',status:'running',progress:{stage:'searching',events:events.slice(0,n)}},null);"
        "const hidden={frames:frames.length,seen:seen()};document.hidden=false;run.tick();"
        "const shown=[];for(let n=0;n<40&&frames.length;n++){await new Promise(r=>setTimeout(r,5));drain();const now=seen().join();if(shown.at(-1)!==now)shown.push(now);}"
        "run.dispose();console.log(JSON.stringify({hidden,shown:shown.filter(x=>x!=='a')}));process.exit(0);"))
    assert out == {'hidden': {'frames': 0, 'seen': ['a']}, 'shown': ['d']}


def test_a_caret_goes_with_the_newest_change_and_nothing_moves_while_catching_up(client_modules):
    """Retype: two changes of one name in a row keep the caret until the second ends or is cancelled. Caught up at once,
    or with motion off, no animation starts, not even a count's nudge."""
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + (
        "const made=[];N.prototype.animate=function(frames,o){const a={caret:o.pseudoElement==='::after'};made.push(a);return a;};"
        "const ctx={shift:()=>undefined,day:()=>'1',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        "const set=(await import(" + options + ")).animationSettings,f={add(o){o.first?.();o.write();o.last?.();o.play?.();}};"
        "const grid=document.createElement('div'),cell=document.createElement('div');cell.className='wk-cell';grid.append(cell);"
        "const chip=document.createElement('span'),name=document.createElement('span');name.className='pchip-name';name.textContent='a';chip.className='pchip duty-teal';"
        "Object.assign(chip.dataset,{shift:'s1',person:'a',livePreview:''});chip.append(name);cell.append(chip);"
        "const view=m.weekView(grid,ctx),retype=set({autoschedule_animation:{mode:'retype'}}),there=()=>!!grid.querySelector('.asl-caret');"
        "m.play(view,[{t:'person',s:'s1',from:'a',to:'b'}],retype,f);m.play(view,[{t:'person',s:'s1',from:'b',to:'c'}],retype,f);"
        "const [one,two]=made.filter(a=>a.caret);one.onfinish();const first=there();two.oncancel();const second=there();"
        "made.length=0;m.play(view,[{t:'leave',s:'s1',p:'c'}],retype,f);const nudged=made.length;"
        "made.length=0;m.play(view,[{t:'fill',s:'s1',p:'d'},{t:'leave',s:'s1',p:'d'}],retype,f,true);const caughtUp=made.length;"
        "m.play(view,[{t:'fill',s:'s1',p:'d'},{t:'leave',s:'s1',p:'d'}],set({autoschedule_animation:{mode:'off'}}),f);"
        "console.log(JSON.stringify({first,second,nudged,caughtUp,off:made.length}));"))
    assert out == {'first': True, 'second': False, 'nudged': 1, 'caughtUp': 0, 'off': 0}


def test_a_live_change_never_puts_anyone_inside_or_leaves_them_in_a_supervision_team_box(client_modules):
    """A Week team box (team_view.ts, one row per member) holds a supervisor's and their trainees' own chips. A fill lands in the
    session's cell, not inside the team; a change to a member opens the team into plain chips (live events carry no
    supervision), and the redraw at Done groups again."""
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + (
        "const ctx={shift:()=>undefined,day:()=>'1',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        "const settings=(await import(" + options + ")).animationSettings(undefined),f={add(o){o.first?.();o.write();o.last?.();o.play?.();}};"
        "const mk=(cls,data={})=>{const n=document.createElement('span');n.className=cls;Object.assign(n.dataset,data);return n;};"
        "const grid=document.createElement('div'),cell=mk('wk-cell'),team=mk('team-box card');grid.append(cell);cell.append(team);"
        "for(const p of ['a','b']){const row=mk('tm-row');team.append(row);row.append(mk('pchip duty-teal',{shift:'s1',person:p,livePreview:''}));}"
        "const view=m.weekView(grid,ctx),seen=n=>n.kids.map(k=>k.classList.contains('team-box')?k.querySelectorAll('.pchip').map(x=>x.dataset.person):k.dataset.person||k.textContent);"
        "m.play(view,[{t:'fill',s:'s1',p:'c'}],settings,f,true);const filled=seen(cell);"
        "m.play(view,[{t:'person',s:'s1',from:'b',to:'d'}],settings,f,true);"
        "console.log(JSON.stringify({filled,changed:seen(cell)}));"))
    assert out == {'filled': [['a', 'b'], 'c'], 'changed': ['a', 'd', 'c']}


# A fake clock and document listeners for lingerDone (D-123): `later(ms)` runs the timers due by then.
CLOCK = ("let now=0,seq=0;const timers=new Map();globalThis.setTimeout=(f,ms)=>{timers.set(++seq,{f,at:now+ms});return seq;};"
         "globalThis.clearTimeout=id=>timers.delete(id);"
         "const later=ms=>{now+=ms;for(const [id,t] of [...timers])if(t.at<=now){timers.delete(id);t.f();}};"
         "const on={};document.addEventListener=(k,f)=>{(on[k]??=new Set()).add(f);};"
         "document.removeEventListener=(k,f)=>{on[k]?.delete(f);};"
         "const fire=(k,inPanel)=>{for(const f of [...(on[k]||[])])f({target:{closest:s=>inPanel&&s.includes('#auto-panel')?{}:null}});};"
         "const live=()=>timers.size+Object.values(on).reduce((n,s)=>n+s.size,0);")


def test_done_leaves_the_footer_after_its_moment_or_at_the_first_panel_interaction(client_modules):
    """D-123: "5/5 Done" is shown once, DONE_STRIP_MS or until the person works in the Auto-schedule panel, then the
    footer's own status returns; a run disposed meanwhile leaves no timer or listener behind."""
    out = node(client_modules, 'autoschedule_live.js', CLOCK + (
        "let gone=0;m.lingerDone(()=>gone++);"
        "later(m.DONE_STRIP_MS-1);const before=gone;fire('pointerdown',false);fire('focusin',false);const outside=gone;"
        "later(1);const timed=gone,afterTime=live();later(m.DONE_STRIP_MS);"
        "let pressed=0;m.lingerDone(()=>pressed++);fire('focusin',true);const atOnce=pressed,afterPress=live();"
        "fire('keydown',true);later(m.DONE_STRIP_MS);"
        "let disposed=0;const stop=m.lingerDone(()=>disposed++);stop();const afterStop=live();later(m.DONE_STRIP_MS);"
        "console.log(JSON.stringify({ms:m.DONE_STRIP_MS,before,outside,timed,afterTime,end:gone,atOnce,afterPress,"
        "pressed,disposed,afterStop}));"))
    assert out == {'ms': 3000, 'before': 0, 'outside': 0, 'timed': 1, 'afterTime': 0, 'end': 1, 'atOnce': 1,
                   'afterPress': 0, 'pressed': 1, 'disposed': 0, 'afterStop': 0}


def test_open_place_chip_has_adaptive_narrow_forms_and_updates_cleanly(client_modules):
    """Open-place chips render full text plus container-selected short ('+N open') and count ('+N') forms via
    data-label so narrow cells at 1440 with a side panel open never clip '+1 op…', while textContent stays the full
    label and count-only mode renders strictly '+N'."""
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    week = json.dumps((client_modules/'planner_week.js').as_uri())
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + (
        f"const pw=await import({week});"
        "const btn=document.createElement('button');btn.className='pchip gap';btn.dataset.open='fill';"
        "pw.paintOpenGap(btn,1,false);"
        "const fullSnap={text:btn.textContent,open:btn.dataset.open,count:btn.dataset.openCount,tip:btn.dataset.tip,"
        "short:btn.querySelector('.gap-short')?.dataset.label,compact:btn.querySelector('.gap-count')?.dataset.label,"
        "shortHidden:btn.querySelector('.gap-short')?.getAttribute('aria-hidden')};"
        "const countBtn=document.createElement('button');countBtn.className='pchip gap';"
        "pw.paintOpenGap(countBtn,1,true);"
        "const countSnap={text:countBtn.textContent,form:countBtn.dataset.openForm,alts:countBtn.querySelectorAll('.pchip-alt').length};"
        # Live weekView updates an existing adaptive open-place chip cleanly across leave/fill transitions.
        "const ctx={shift:()=>undefined,day:()=>'1',duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        f"const settings=(await import({options})).animationSettings(undefined),f={{add(o){{o.first?.();o.write();o.last?.();o.play?.();}}}};"
        "const grid=document.createElement('div'),cell=document.createElement('div');cell.className='wk-cell';grid.append(cell);"
        "const p1=document.createElement('span');p1.className='pchip duty-teal';p1.dataset.shift='s1';p1.dataset.person='a';p1.dataset.livePreview='';"
        "btn.dataset.shift='s1';cell.append(p1,btn);"
        "const view=m.weekView(grid,ctx);"
        "m.play(view,[{t:'leave',s:'s1',p:'a'}],settings,f,true);"
        "const afterLeave={text:btn.textContent,open:btn.dataset.open,count:btn.dataset.openCount,tip:btn.dataset.tip,"
        "short:btn.querySelector('.gap-short')?.dataset.label,compact:btn.querySelector('.gap-count')?.dataset.label};"
        "m.play(view,[{t:'fill',s:'s1',p:'b'}],settings,f,true);"
        "const afterFill={text:btn.textContent,open:btn.dataset.open,count:btn.dataset.openCount,tip:btn.dataset.tip,"
        "short:btn.querySelector('.gap-short')?.dataset.label,compact:btn.querySelector('.gap-count')?.dataset.label};"
        "console.log(JSON.stringify({fullSnap,countSnap,afterLeave,afterFill}));"))
    assert out == {
        'fullSnap': {'text': '+ 1 open place', 'open': 'fill', 'count': '1', 'tip': '+ 1 open place',
                     'short': '+1 open', 'compact': '+1', 'shortHidden': 'true'},
        'countSnap': {'text': '+1', 'form': 'count', 'alts': 0},
        'afterLeave': {'text': '+ 2 open places', 'open': 'fill', 'count': '2', 'tip': '+ 2 open places',
                       'short': '+2 open', 'compact': '+2'},
        'afterFill': {'text': '+ 1 open place', 'open': 'fill', 'count': '1', 'tip': '+ 1 open place',
                      'short': '+1 open', 'compact': '+1'},
    }
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    assert '.wk-cell .pchip.gap{container:gap/inline-size}' in css
    assert '.export-body .wk-cell .pchip.gap{container-type:normal}' in css
    assert '@container gap (width < 112px){.pchip.gap>.gap-full{display:none}.pchip.gap>.gap-short{display:block}}' in css
    assert '@container gap (width < 60px){.pchip.gap>.gap-full,.pchip.gap>.gap-short{display:none}.pchip.gap>.gap-count{display:block;text-align:center}}' in css
    schedule_css = (Path(__file__).resolve().parents[1] / 'apps/web/public/assets/wb_schedule.css').read_text(encoding='utf-8')
    assert '.wb-schedule .wk-cell .pchip.gap{container-type:normal}' in schedule_css
    assert '@container pill (width < 150px)' in schedule_css
    assert '.wb-schedule .wk-cell .pchip.gap>.gap-short{display:block}' in schedule_css
    assert '@container pill (width < 60px)' in schedule_css


# What peopleView's Hours cells need beyond FAKE_DOM: toggle, prepend, a bar's style, SVG icons, removing data-*
# attributes, and selectors that name a tag or an attribute's presence.
TOTALS_DOM = (
    r"const cl=Object.getOwnPropertyDescriptor(N.prototype,'classList').get;"
    r"Object.defineProperty(N.prototype,'classList',{get(){const o=cl.call(this);o.toggle=(c,on)=>on?o.add(c):o.remove(c);return o;}});"
    r"Object.defineProperty(N.prototype,'style',{get(){return this._style??={setProperty:(k,v)=>{this.fill=v;}};}});"
    r"N.prototype.prepend=function(n){if(this.kids.length)this.kids[0].before(n);else this.append(n);};"
    r"N.prototype.hasAttribute=function(k){return this.getAttribute(k)!==null;};"
    r"const rm=N.prototype.removeAttribute;N.prototype.removeAttribute=function(k){if(k.startsWith('data-'))delete this.dataset[k.slice(5)];else rm.call(this,k);};"
    r"const mt=N.prototype.matches;N.prototype.matches=function(s){"
    r"const tags=[...s.replace(/:not\([^)]*\)|\[[^\]]*\]|:scope/g,'').matchAll(/(?:^|[\s>])([a-z]+)/g)].map(x=>x[1]);"
    r"const has=[...s.matchAll(/\[data-([\w-]+)\]/g)].map(x=>x[1].replace(/-(.)/g,(_,c)=>c.toUpperCase()));"
    r"return mt.call(this,s)&&tags.every(t=>this.tag===t)&&has.every(k=>this.dataset[k]!==undefined);};"
    r"document.createElementNS=(ns,t)=>new N(t);"
)


def test_live_hours_move_the_over_target_mark_icon_and_name_with_the_number(client_modules):
    """Issue 2071: during a run the Hours number moved but its over-target mark, alert and accessible name waited for the
    redraw. Now each change judges the hours against the quota the cell was drawn with (planner_totals quotaOver):
    crossing a maximum up and down, a target down to equal, equal from below, and no target at all."""
    options = json.dumps((client_modules/'generation_options.js').as_uri())
    totals = json.dumps((client_modules/'planner_totals.js').as_uri())
    days = [f'2026-10-0{d}' for d in range(1, 8)]
    quota = {'metric': 'scheduled_hours', 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'}
    rows = [{**quota, 'person_id': 'a', 'comparison': 'maximum', 'amount': 40, 'actual': 38, 'status': 'met'},
            {**quota, 'person_id': 'b', 'comparison': 'target', 'amount': 10, 'actual': 12, 'status': 'above_target'}]
    out = node(client_modules, 'autoschedule_live.js', FAKE_DOM + TOTALS_DOM + (
        f"const days={json.dumps(days)},rows={json.dumps(rows)};"
        "const S={s4:{start:'2026-10-01T08:00:00Z',end:'2026-10-01T12:00:00Z'},s2:{start:'2026-10-01T13:00:00Z',end:'2026-10-01T15:00:00Z'}};"
        "const ctx={shift:s=>S[s],day:s=>S[s].start.slice(0,10),duty:()=>({code:'C',hue:'teal',name:'Clinic',time:''}),name:p=>p,label:p=>p};"
        f"const settings=(await import({options})).animationSettings(undefined),f={{add(o){{o.first?.();o.write();o.last?.();o.play?.();}}}};"
        "const mk=(tag,cls,data={})=>{const n=document.createElement(tag);n.className=cls;Object.assign(n.dataset,data);return n;};"
        "const grid=mk('div','people-grid'),hours={};"
        f"const {{indexQuotas}}=await import({totals});grid.quotaOf=indexQuotas(rows,days,rows[0]);"
        # As planner_people draws them: b over its target at draw (alert, warning bar, the key's Over target entry).
        "for(const [p,n,target,over] of [['a',38,40,false],['b',12,10,true],['c',0,'',false]]){"
        "const r=mk('div','pg-row person-group',{rowPerson:p});for(const d of days)r.append(mk('div','pg-cell',{day:d}));"
        "const h=hours[p]=mk('div','pg-hours'+(over?' over':''),{total:'hours',hours:String(n),of:String(target),target:String(target)});"
        "if(over){h.dataset.lg='k1:over';h.append(mk('svg','icon'));}"
        "const text=mk('span','');text.textContent=target?`${n} / ${target} h`:'—';h.append(text);if(target){const bar=mk('span','pg-bar'+(over?' over':''));bar.append(mk('span',''));h.append(bar);}"
        "r.append(h);grid.append(r);}"
        "const view=m.peopleView(grid,ctx),seen=p=>{const h=hours[p],bar=h.kids.find(k=>k.className.startsWith('pg-bar'));"
        "return {over:h.className.includes('over'),bar:bar?bar.className.includes('over'):null,alert:h.kids.filter(k=>k.tag==='svg').length,"
        "text:h.kids.find(k=>k.tag==='span'&&!k.className).textContent,label:h.getAttribute('aria-label'),key:h.dataset.lg??null};};"
        "const step=ops=>{m.play(view,ops,settings,f,true);return {a:seen('a'),b:seen('b'),c:seen('c')};};"
        "const steps=[step([{t:'fill',s:'s4',p:'a'}]),step([{t:'leave',s:'s4',p:'a'}]),"
        "step([{t:'leave',s:'s2',p:'b'}]),step([{t:'fill',s:'s4',p:'a'},{t:'fill',s:'s2',p:'c'}]),"
        "step([{t:'leave',s:'s4',p:'a'},{t:'fill',s:'s2',p:'a'}])];"
        # Only a has a rota-wide quota. A change on the last day affects it, but not b's exact week or c's plain hours.
        "const month={...rows[0],ends_on:'2026-11-01'};grid.quotaOf=indexQuotas([month,rows[1]],days,month);"
        "S.last={start:'2026-10-31T08:00:00Z',end:'2026-10-31T16:00:00Z',"
        "participants:[{person_id:'a',start:'2026-10-31T08:00:00Z',end:'2026-10-31T12:00:00Z'}]};"
        "S.after={start:'2026-11-01T08:00:00Z',end:'2026-11-01T12:00:00Z'};"
        "const over=step(['a','b','c'].map(p=>({t:'fill',s:'last',p}))),title=hours.a.getAttribute('title');"
        "const back=step([{t:'leave',s:'last',p:'a'},{t:'fill',s:'after',p:'a'}]);"
        "console.log(JSON.stringify({steps,over,title,back,backTitle:hours.a.getAttribute('title')}));"))
    a_over = {'over': True, 'bar': True, 'alert': 1, 'text': '42 / 40 h', 'label': 'Hours: 42 h of 40 · over target', 'key': 'k1:over'}
    a_under = {'over': False, 'bar': False, 'alert': 0, 'text': '38 / 40 h', 'label': 'Hours: 38 h of 40', 'key': None}
    b_over = {'over': True, 'bar': True, 'alert': 1, 'text': '12 / 10 h', 'label': None, 'key': 'k1:over'}  # untouched yet
    b_met = {'over': False, 'bar': False, 'alert': 0, 'text': '10 / 10 h', 'label': 'Hours: 10 h of 10', 'key': None}
    c_none = {'over': False, 'bar': None, 'alert': 0, 'text': '—', 'label': None, 'key': None}
    c_two = {'over': False, 'bar': None, 'alert': 0, 'text': '2 h', 'label': 'Hours: 2 h', 'key': None}
    assert out['steps'] == [
        {'a': a_over, 'b': b_over, 'c': c_none},  # a crosses its maximum: mark, alert, name and the key's entry
        {'a': a_under, 'b': b_over, 'c': c_none},  # and back under it: all cleared
        {'a': a_under, 'b': b_met, 'c': c_none},  # b falls to its target exactly: equal is not over
        {'a': a_over, 'b': b_met, 'c': c_two},  # a over again keeps the key's entry though no cell had it; c has no target
        {'a': {**a_under, 'text': '40 / 40 h', 'label': 'Hours: 40 h of 40'}, 'b': b_met, 'c': c_two},  # up to equal
    ]
    above = 'Hours: 44 h of 40 · rota quota (1–31 Oct 2026) · over target'
    equal = 'Hours: 40 h of 40 · rota quota (1–31 Oct 2026)'
    assert out['over'] == {'a': {**a_over, 'text': '44 / 40 h', 'label': above}, 'b': b_met, 'c': c_two}
    assert out['back'] == {'a': {**a_under, 'text': '40 / 40 h', 'label': equal}, 'b': b_met, 'c': c_two}
    assert (out['title'], out['backTitle']) == (above, equal)
