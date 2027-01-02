"""maintenance on People › Timeline: a rebuilt timeline (a live pulse, Back, a restyle) joins the read of its window that is
on its way, or draws its answer, instead of queueing another behind it; only a change that can alter it, or a sign-out,
asks again (the real compiled person_timeline.ts and api.ts in Node, fetch stubbed). Each `peopleTimeline()` is one
rebuild; `worksIn` asks the line's window through the same read as a drawing."""
import json
import subprocess

from .test_client_autoschedule_live import CLICKS, FAKE_DOM, GLOBALS, node

LINE = {'people': [{'id': 'p1', 'areas': [{'label': 'FM'}]}], 'layers': [], 'timezone': 'UTC', 'offset': 0, 'has_more': False}


def test_rebuilt_timelines_share_one_request_per_window_until_a_change(client_modules):
    api, timeline = ((client_modules/name).as_uri() for name in ('api.js', 'person_timeline.js'))
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "const sent=[];let answer;let slow=new Promise(r=>{answer=r;});"
        f"globalThis.fetch=async p=>{{sent.push(p);await slow;return new Response(JSON.stringify({json.dumps(LINE)}),{{status:200}});}};"
        f"const api=await import({json.dumps(api)}),pt=await import({json.dumps(timeline)});"
        # One rebuild: a new timeline asks for p1's areas and says when they landed.
        "const rebuild=()=>new Promise(done=>{const tl=pt.peopleTimeline({areasChanged:()=>done(tl.worksIn('p1'))});tl.worksIn('p1');});"
        "const n=()=>sent.length;"
        # Three rebuilds while the first read is on its way: one request, none queued behind it.
        "const first=[rebuild(),rebuild(),rebuild()];answer();const areas=await Promise.all(first);const inFlight=n();"
        # Answered: a rebuild reads nothing.
        "await rebuild();const answered=n();"
        # A refresh whose changes cannot alter a timeline keeps the answer; any other (or an unnamed one) reads again.
        "api.forgetReads(new Set(['inbox','feedback']));await rebuild();const unrelated=n();"
        "api.forgetReads(new Set(['inbox','workspace']));await rebuild();await rebuild();const changed=n();"
        "api.forgetReads(null);await rebuild();const unnamed=n();"
        # A save (api.ts command's rota-saved) forgets them before its live change arrives.
        "dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'people.update'}}));await rebuild();const saved=n();"
        # Sign-out forgets them (api.ts onSessionReset).
        "api.clearSessionState();await rebuild();const signedOut=n();"
        "console.log(JSON.stringify({areas,inFlight,answered,unrelated,changed,unnamed,saved,signedOut}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {'areas': [['FM']] * 3, 'inFlight': 1, 'answered': 1, 'unrelated': 1, 'changed': 2, 'unnamed': 3,
                   'saved': 4, 'signedOut': 5}


def test_phone_agenda_only_builds_the_first_bar_per_section_until_the_full_timeline_opens(client_modules):
    from .client_clock import CLOCK
    from .test_client_toast_save import FAKE_DOM

    script = GLOBALS + FAKE_DOM + CLOCK + """
    globalThis.matchMedia=q=>({matches:q.includes('max-width'),addEventListener(){}});
    globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
    const Real=Date,now=Date.parse('2026-11-12T12:00:00Z');
    globalThis.Date=class extends Real{constructor(...a){super(...(a.length?a:[now]));}};
    const m=await import(""" + json.dumps((client_modules / 'person_timeline.js').as_uri()) + """);
    const api=await import(""" + json.dumps((client_modules / 'api.js').as_uri()) + """);
    const day=d=>'2026-11-'+String(d).padStart(2,'0');
    const item=(kind,label,a,b,details={})=>({id:label,kind,label,starts_on:day(a),ends_on:b?day(b):null,details,status:'active'});
    const layers=['leave','rotation','grant','eligibility'].map(kind=>({kind,label:kind,style_key:kind}));
    layers.push({kind:'protected_time',label:'Protected time',style_key:'protected'},
                {kind:'duty_density',label:'Published duties',style_key:'density'});
    const people=[
      {id:'a',display_name:'A',duty_density:[{day:day(11),count:2}],conflicts:[],items:[
        item('grant','Ongoing',1),item('leave','Ended',2,12),item('rotation','External',4,20,{department_available:false}),
        item('leave','First',12,13),item('leave','Second',12,14),item('eligibility','Hidden',13),
        item('protected_time','Day fourteen',26,27),item('rotation','Same day',26,28)]},
      {id:'b',display_name:'B',duty_density:[],conflicts:[],items:[item('protected_time','Today',12,13),item('leave','Day fifteen',27,28)]}];
    const wire=JSON.stringify({people,layers,timezone:'UTC',has_more:false}),reads=new Set();
    let path;globalThis.fetch=async p=>{path=p;return new Response(wire);};
    const rows=[{id:'b',display_name:'Beta'},{id:'missing'},{id:'a',display_name:'Alpha'}];
    const tl=m.peopleTimeline({}),draw=()=>tl.draw([{key:'',name:'',rows}],{start:day(1),end:'2027-11-01',zoom:'year',
      settings:{hidden:['eligibility'],one_line:false},collapsed:[],sub:()=>{reads.add('subtitle');return '';}});
    const first=draw();
    await until('phone agenda',()=>first.querySelector('.tl-agenda'));
    // Watch which fields a redraw reads from the cached response, independent of CPU speed.
    const cached=await api.keptReads(()=>api.get(path),()=>{});
    function watch(row,key,what){const value=row[key];Object.defineProperty(row,key,{get(){reads.add(what);return value;}});}
    for(const p of cached.people){
      watch(p,'duty_density','heat');watch(p,'conflicts','conflicts');
      for(const it of p.items)watch(it,'label',it.label);
    }
    reads.clear();
    const host=draw();await Promise.resolve();  // the legend paints in a microtask
    const cards=host.querySelectorAll('.tl-ag-item').map(n=>n.getAttribute('aria-label'));
    const key=host.querySelectorAll('.lg-words').map(n=>n.textContent);
    const before=[...reads].sort();
    host.querySelector('.tl-ag-note').querySelector('button').click();
    console.log(JSON.stringify({before,cards,key,full:!!host.querySelector('.tl'),after:[...reads].sort()}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['before'] == ['Day fourteen', 'External', 'First', 'Today'], got['before']
    assert got['key'] == ['Protected time', 'leave', 'rotation']
    assert got['full']
    assert got['after'] == ['Day fifteen', 'Day fourteen', 'Ended', 'External', 'First', 'Ongoing', 'Same day',
                            'Second', 'Today', 'conflicts', 'heat', 'subtitle']
    assert got['cards'] == [
        'Beta, Today · 12 Nov – 12 Nov 2026 · 1 day: Protected time: Today, 12 Nov – 12 Nov 2026',
        'Alpha, First · 12 Nov – 12 Nov 2026 · 1 day: leave: First, 12 Nov – 12 Nov 2026',
        'Alpha, External · 4 Nov – 19 Nov 2026 · 2 wk: rotation: External, 4 Nov – 19 Nov 2026',
        'Alpha, Day fourteen · 26 Nov – 26 Nov 2026 · 1 day: Protected time: Day fourteen, 26 Nov – 26 Nov 2026',
    ]


def test_works_in_redraws_only_when_its_answer_changes_what_the_list_says(client_modules):
    """Before its read Works in says nothing for anyone: an answer naming no areas changes no cell, so the list is not
    rebuilt under the reader (People, run 42863010208); an answer naming one does."""
    api, timeline = ((client_modules/name).as_uri() for name in ('api.js', 'person_timeline.js'))
    empty = {**LINE, 'people': [{'id': 'p1', 'areas': []}, {'id': 'p2'}]}
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let line;globalThis.fetch=async()=>new Response(JSON.stringify(line),{status:200});"
        f"const api=await import({json.dumps(api)}),pt=await import({json.dumps(timeline)});"
        "const heard=async answer=>{line=answer;api.forgetReads(null);let n=0;const tl=pt.peopleTimeline({areasChanged:()=>{n++;}});"
        "tl.worksIn('p1');for(let i=0;i<50;i++)await new Promise(r=>setTimeout(r,0));return [n,tl.worksIn('p1')];};"
        f"const none=await heard({json.dumps(empty)}),named=await heard({json.dumps(LINE)});"
        "console.log(JSON.stringify({none,named}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {'none': [0, []], 'named': [1, ['FM']]}


def test_one_line_prepares_bar_cards_only_for_expanded_memberships(client_modules):
    """Count clinic lists built for segment cards before layout, including a person in both ranks."""
    got = node(client_modules, 'person_timeline.js', FAKE_DOM + CLICKS + """
        globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};
        globalThis.requestAnimationFrame=()=>0;
        const today=Date.UTC(2026,10,12);
        globalThis.Date=class extends Date{constructor(...args){super(...(args.length?args:[today]));}static now(){return today;}};
        N.prototype.style={setProperty(){}};
        const made=[];
        document.createElement=tag=>{const n=new N(tag);made.push(n);return n;};
        document.createTextNode=text=>{const n=new N('#text');n.textContent=text;return n;};
        const a={id:'a',display_name:'Sample A'},b={id:'b',display_name:'Sample B'};
        const groups=[{key:'first',name:'First',rows:[a,b]},{key:'second',name:'Second',rows:[a]},
                      {key:'empty',name:'Empty',rows:[]}];
        let start,end,reads=0;
        globalThis.fetch=async path=>{
          const query=new URL(path,'https://example.test').searchParams;
          start=query.get('start');end=query.get('end');reads++;
          const people=[a,b].map(p=>({...p,areas:[{label:'North'}],segments:[{
            id:'work',kind:'work',source:'published',starts_on:start,ends_on:end,
            label:'North',short_label:'N',clinics:[{label:p.id,count:1}]}]}));
          return Response.json({people,layers:[],timezone:'UTC',has_more:false});
        };
        // Prime the same monthly window through Works in, as on a cached redraw.
        const loaded=Promise.withResolvers();
        const tl=m.peopleTimeline({areasChanged:loaded.resolve});
        tl.worksIn(a.id);
        await loaded.promise;
        const draw=collapsed=>{
          made.length=0;
          const host=tl.draw(groups,{start,end,zoom:'year',collapsed,sub:()=>'',toggle(){},
            settings:{one_line:true,hidden:['short'],bar_label:'short',density:'comfortable'}});
          return [host.querySelector('.tl-corner').textContent,
                  made.filter(n=>n.className==='tl-clinics').map(n=>n.textContent)];
        };
        const draws=[draw(['first','second','empty']),draw(['first']),draw([])];
        console.log(JSON.stringify({draws,reads,areas:tl.worksIn(b.id)}));
    """)
    assert got == {
        'draws': [['2 people', []], ['2 people', ['a · 1']], ['2 people', ['a · 1', 'b · 1', 'a · 1']]],
        'reads': 1, 'areas': ['North'],
    }
