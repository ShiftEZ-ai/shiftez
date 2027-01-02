"""Kept leave reads (the real compiled bundle in Node, fetch stubbed) are kept per department leave display setting: the
planner leave read (schedule.ts scheduleLeave), People › Timeline and a rota's Who's available. A session whose account
now carries a changed setting reads leave again, so a newly permitted type shows and a newly restricted type is never
served from a reply read under the wider setting, even before (or without) the live change that forgets kept replies."""
import json
import subprocess

import pytest

from .test_client_autoschedule_live import CLICKS, FAKE_DOM, GLOBALS, TOTALS_DOM


def test_month_and_its_incremental_edits_read_only_visible_away_counts(client_modules):
    """Exercise both reads in schedulePage with cold leave data and the same toggles on each role."""
    from .test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    permits = cut(source, r'\n(const permits = [^\n]+)')
    start = r'(const seesAway = [^\n]+\s*let awayFailed = null;\s*'
    patch = cut(source, start + r'const \[layouts\] = .*?)(?=\s*if \(!awayFailed\))')
    full = cut(source, start + r'const leaveRead = .*?)(?=\s*const \[layouts,)')
    full += cut(source, r'\n\s*const weekDays = schedView [^\n]+(\s+.*?)(?=\s*const awayDays = )')
    result = node(GLOBALS + f"""
const load=name=>import({json.dumps(client_modules.as_uri())}+'/'+name+'.js');
const wb=await load('wb_schedule'),layouts=await load('schedule_layouts'),{{scheduleLeave}}=await load('schedule_data'),
      {{CAPABILITY,hasAccess}}=await load('dom'),{{addDays}}=await load('planner_logic'),{{sessionChanged}}=await load('api');
const layoutsCode={{load:()=>layouts}},loadStyle=()=>null,mySerial=1,renderSerial=1;
const me={{identity_id:'i',department:{{id:'d'}},organisation:{{timezone:'UTC',input_revision:1,availability_revision:1}}}};
{permits}
const period={{days:['2026-10-01','2026-10-31']}},schedView='month',newLayout='month',yearDays=null;
const view={{head:{{}},layers:{{}}}},board={{view}},pBoard=board;
const visibleData={{current_input_revision:1,current_availability_revision:1}},pVisibleData=visibleData;
let sent=0;
globalThis.fetch=async()=>{{sent++;return Response.json({{availability:[],availability_partial:false}});}};
const out=[];
for(const draw of [async()=>{{{full}return !!leave;}},async()=>{{{patch}return !!leave;}}]){{
  for(const role of ['coordinator','approver','staff']){{
    me.roles=[role];
    const reads=[];
    for(const [leave,away] of [[false,true],[true,false],[false,false],[true,true]]){{
      view.layers.leave=leave;view.head.away=away;
      visibleData.current_availability_revision++;
      const before=sent;
      reads.push([await draw(),sent-before]);
    }}
    out.push(reads);
  }}
}}
console.log(JSON.stringify(out));""")
    hidden = [False, 0]
    planner = [hidden, hidden, hidden, [True, 1]]
    assert result == [planner, planner, [hidden] * 4] * 2


def test_a_changed_leave_display_setting_reads_leave_again(client_modules):
    schedule = (client_modules/'schedule.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        # The server discloses the type as the department's current setting allows (leave_disclosure.py).
        "let mode='type';const sent=[];globalThis.fetch=async p=>{sent.push(p);const shown=mode!=='none';"
        "return new Response(JSON.stringify({availability:[{id:'a1',person_id:'p2',leave_type_id:shown?'t1':null,"
        "leave_type_name:shown?'Synthetic leave':''}],availability_partial:false}),{status:200});};"
        f"const s=await import({json.dumps(schedule)});"
        "const me=display=>({identity_id:'i1',person_id:'p1',roles:['coordinator'],department:{id:'d1',leave_reason_display:display},"
        "organisation:{timezone:'UTC',input_revision:4,availability_revision:7}});"
        "const source={current_input_revision:4,current_availability_revision:7};"
        "const read=async display=>(await s.scheduleLeave(me(display),'2026-12-07','2026-12-14',source).p).availability[0].leave_type_name;"
        "const out={};out.shown=await read('type');out.sameSetting=(await read('type'),sent.length);"
        # Narrowed: the account says 'none' (its /api/me read) before any live change forgets the kept reply, which
        # was read under the wider setting and is never served.
        "mode='none';out.restricted=await read('none');"
        # Widened again: the newly permitted type shows.
        "mode='type';out.broadened=await read('type');out.sent=sent.length;"
        "console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {'shown': 'Synthetic leave', 'sameSetting': 1, 'restricted': '', 'broadened': 'Synthetic leave',
                   'sent': 3}


def test_an_edit_of_a_draft_keeps_the_leave_read_and_every_other_save_drops_it(client_modules):
    """Leave is no part of a draft: after an edit of one, its Undo or Redo, the same week is not read again. A leave
    entry, a publication, a decision on a request, a bulk change, an import and a kind not known here drop it, and so
    do newer inputs named by the draft's own reply and a live change of leave. Going back a week finds it too."""
    schedule, api = ((client_modules/name).as_uri() for name in ('schedule.js', 'api.js'))
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let sent=0;globalThis.fetch=async()=>{sent++;return new Response(JSON.stringify({availability:[],availability_partial:false}),{status:200});};"
        f"const s=await import({json.dumps(schedule)}),api=await import({json.dumps(api)});"
        "const me={identity_id:'i1',person_id:'p1',roles:['coordinator'],department:{id:'d1',leave_reason_display:'type'},"
        "organisation:{timezone:'UTC',input_revision:4,availability_revision:7}};"
        "const read=async(availability=7,day='07')=>{const n=sent;await s.scheduleLeave(me,`2026-12-${day}`,'2026-12-21',"
        "{current_input_revision:4,current_availability_revision:availability}).p;return sent-n;};"
        "const after=async kind=>{dispatchEvent(new CustomEvent('rota-saved',{detail:{kind,payload:{}}}));return read();};"
        "const out={first:await read(),kept:{},dropped:{}};"
        "for(const k of ['shift.update','shift.action','shift.create','draft.move','draft.swap','workspace.undo','workspace.redo'])out.kept[k]=await after(k);"
        "for(const k of ['availability.record','workspace.publish','request.decide','bulk.apply','import.apply','some.new_kind'])out.dropped[k]=await after(k);"
        # The Schedule draws itself again after a save: it forgets what the saves since its last drawing can alter.
        "const redrawn=async kinds=>{api.forgetReads(null,[],false,'',kinds);return read();};"
        "out.redrawn=[await redrawn(['shift.update','workspace.validate','job.create']),await redrawn(['shift.update','availability.record']),await redrawn([])];"
        "out.newer=await read(8);api.forgetReads(new Set(['workspace']));out.otherChange=await read(8);"
        "api.forgetReads(new Set(['availability']));out.leaveChange=await read(8);"
        "out.nextWeek=await read(8,'14');out.back=await read(8);console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got.pop('kept') == dict.fromkeys(('shift.update', 'shift.action', 'shift.create', 'draft.move', 'draft.swap',
                                             'workspace.undo', 'workspace.redo'), 0)
    assert got.pop('dropped') == dict.fromkeys(('availability.record', 'workspace.publish', 'request.decide', 'bulk.apply',
                                                'import.apply', 'some.new_kind'), 1)
    assert got == {'first': 1, 'redrawn': [0, 1, 1], 'newer': 1, 'otherChange': 0, 'leaveChange': 1, 'nextWeek': 1, 'back': 0}


def test_the_people_timeline_reads_again_when_the_leave_display_setting_changes(client_modules):
    """People › Timeline keeps its window reads (person_timeline.ts) per leave display setting too: an account whose
    setting changed (app.ts setLeaveDisplay from /api/me) asks again; an unchanged one shares the kept answer, and a
    setting narrowed again is served only the answer read under that setting, never the wider one's."""
    findings, timeline = ((client_modules/name).as_uri() for name in ('findings.js', 'person_timeline.js'))
    line = {'people': [{'id': 'p1', 'areas': [{'label': 'FM'}]}], 'layers': [], 'timezone': 'UTC', 'offset': 0,
            'has_more': False}
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        f"const sent=[],line={json.dumps(line)};globalThis.fetch=async p=>{{sent.push(p);"
        # Each answer names the setting it was read under (its area label), so the test sees which one is served.
        "const a={...line,people:[{id:'p1',areas:[{label:f.leaveShown()}]}]};return new Response(JSON.stringify(a),{status:200});};"
        f"const f=await import({json.dumps(findings)}),pt=await import({json.dumps(timeline)});"
        "const rebuild=()=>new Promise(done=>{const tl=pt.peopleTimeline({areasChanged:()=>done(tl.worksIn('p1')[0])});tl.worksIn('p1');});"
        "const out={};f.setLeaveDisplay('none','p1');await rebuild();out.same=[await rebuild(),sent.length];"
        "f.setLeaveDisplay('type','p1');out.broadened=[await rebuild(),sent.length];"
        "f.setLeaveDisplay('none','p1');out.restricted=[await rebuild(),sent.length];"
        "console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {'same': ['none', 1], 'broadened': ['type', 2],
                                                                 'restricted': ['none', 2]}


def _available(client_modules, body):
    findings, api, panel = ((client_modules/name).as_uri() for name in ('findings.js', 'api.js', 'rota_availability.js'))
    script = (
        GLOBALS + FAKE_DOM + CLICKS + TOTALS_DOM
        + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};N.prototype.placeholder='';"
        f"const f=await import({json.dumps(findings)}),api=await import({json.dumps(api)}),ra=await import({json.dumps(panel)});"
        + """
        const {default:assert}=await import('node:assert/strict');
        const flush=()=>new Promise(resolve=>setImmediate(resolve));
        const workspace={id:'w1',starts_on:'2027-02-01',ends_on:'2027-02-07',revision:1,content_revision:1};
        const data={workspace,current_input_revision:4,current_availability_revision:7};
        const show=(id='w1')=>ra.availabilityPanel({...data,workspace:{...workspace,id}});
        const names=root=>root.querySelectorAll('.ra-name').map(n=>n.textContent);
        const sent=[];
        globalThis.fetch=async(path,{signal})=>{
            const q=new URL(path,'https://example.test').searchParams;
            const offset=Number(q.get('offset')),id=q.get('eligible_workspace_id');
            sent.push([id,offset,f.leaveShown()]);
            return answer(offset,signal);
        };
        const page=(people,offset=0,has_more=false,sessions=1)=>new Response(JSON.stringify({
            people,offset,has_more,rota_eligibility:{sessions}
        }));
        const person=(name,eligible=true)=>({id:name,display_name:name,rota_eligible:eligible,items:[],segments:[]});
        const away=type=>({...person('P2'),segments:[{kind:'leave',starts_on:workspace.starts_on,
            ends_on:workspace.ends_on,label:'On leave',leave_type:type}]});
        const leaveLabel=root=>root.querySelectorAll('.ra-strip:not(.ra-ticks)')
            .map(n=>n.getAttribute('aria-label')).find(label=>label.startsWith('P2:'));
        """ + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr


def test_whos_available_reads_again_when_the_leave_display_setting_changes(client_modules):
    """The same dates and revisions can carry different disclosures. A session reset forgets them all."""
    _available(client_modules, """
        const answer=()=>page([person(f.leaveShown())]);
        for(const display of ['type','none','details','details','none','details']){
            f.setLeaveDisplay(display,'p1');
            const root=show();await flush();assert.deepEqual(names(root),[display]);
        }
        assert.deepEqual(sent.map(x=>x[2]),['type','none','details']);
        api.clearSessionState();const root=show();await flush();
        assert.deepEqual(names(root),['details']);assert.deepEqual(sent.map(x=>x[2]),['type','none','details','details']);
    """)


def test_availability_does_not_finish_an_old_read_under_a_new_leave_setting(client_modules):
    _available(client_modules, """
        const delayed=Promise.withResolvers();
        const answer=()=>sent.length===1?delayed.promise:page([away(null)]);
        f.setLeaveDisplay('details','p1');const wide=show();
        f.setLeaveDisplay('none','p1');const narrow=show();await flush();
        delayed.resolve(page([away('Synthetic type')],0,true));await flush();
        assert.match(leaveLabel(narrow),/On leave/);assert.doesNotMatch(leaveLabel(narrow),/Synthetic type/);
        assert.deepEqual(names(narrow),['P2']);assert.deepEqual(names(wide),[]);
        assert.deepEqual(sent.map(x=>x[2]),['details','none']);
    """)


@pytest.mark.parametrize('scenario', ['pagination', 'replacement', 'without_panel'])
def test_availability_does_not_cache_a_wider_reply_for_a_restricted_rota(client_modules, scenario):
    _available(client_modules, f"const scenario={json.dumps(scenario)};" + """
        const delayed=Promise.withResolvers();
        const answer=offset=>sent.length===1?delayed.promise:
            page([away(f.leaveShown()==='none'?null:'Synthetic type')],offset);
        f.setLeaveDisplay('none','p1');const old=show();
        if(scenario!=='pagination')api.forgetReads(new Set(['settings']));
        f.setLeaveDisplay('details','p1');
        if(scenario!=='without_panel'){
            const wide=show('w2');await flush();assert.match(leaveLabel(wide),/Synthetic type/);
        }
        delayed.resolve(scenario==='pagination'
            ?page(Array.from({length:200},(_,i)=>person('A'+i)),0,true):page([away(null)]));
        await flush();f.setLeaveDisplay('none','p1');
        const back=show();await flush();
        assert.equal(leaveLabel(back),'P2: On leave 1 Feb 2027 – 6 Feb 2027',JSON.stringify(sent));
        assert.deepEqual(names(old),[]);
        const restricted=['w1',0,'none'];
        assert.deepEqual(sent,scenario==='without_panel'?[restricted,restricted]:[restricted,['w2',0,'details'],restricted]);
    """)


def test_availability_restarts_if_the_display_changes_back_before_the_reply(client_modules):
    _available(client_modules, """
        const delayed=Promise.withResolvers();
        const answer=()=>sent.length===1?delayed.promise:page([away(null)]);
        f.setLeaveDisplay('none','p1');const old=show();
        f.setLeaveDisplay('details','p1');f.setLeaveDisplay('none','p1');
        const back=show();await flush();
        delayed.resolve(page([away('Synthetic type')]));await flush();
        assert.equal(leaveLabel(back),'P2: On leave 1 Feb 2027 – 6 Feb 2027');
        assert.deepEqual(names(old),[]);assert.deepEqual(sent,[['w1',0,'none'],['w1',0,'none']]);
    """)


def test_availability_replaces_an_invalidated_read_for_an_unchanged_display(client_modules):
    _available(client_modules, """
        const delayed=Promise.withResolvers();
        const answer=()=>sent.length===1?delayed.promise:page([away(null)]);
        f.setLeaveDisplay('none','p1');const a=show();
        f.setLeaveDisplay('none','p1');const b=show();
        api.forgetReads(new Set(['settings']));
        const other=show('w2');await flush();
        delayed.resolve(page([person('old')]));await flush();
        const back=show();await flush();
        for(const root of [a,b,other,back])assert.match(leaveLabel(root),/On leave/);
        assert.deepEqual(sent,[['w1',0,'none'],['w2',0,'none'],['w1',0,'none']]);
    """)


def test_availability_retires_old_answers_and_tracks_qualification_inputs(client_modules):
    """Qualification changes and a cancelled last session matter even when leave and dates stay put."""
    _available(client_modules, """
        let sessions=1,eligible='A';
        const answer=()=>page(['A','B'].map(n=>person(n,sessions?n===eligible:null)),0,false,sessions);
        const check=async(expected,count)=>{const root=show();await flush();
            assert.deepEqual(names(root),expected);assert.equal(sent.length,count);};
        await check(['A'],1);
        workspace.revision++;await check(['A'],1);
        data.current_input_revision++;eligible='B';await check(['B'],2);
        workspace.content_revision++;sessions=0;await check(['A','B'],3);
        data.current_availability_revision++;await check(['A','B'],4);
        data.current_availability_revision--;await check(['A','B'],5);
    """)


def test_availability_keeps_other_rotas_across_draft_changes_with_a_bound_for_back(client_modules):
    _available(client_modules, """
        const answer=()=>page([person(sent.at(-1)[0])]);
        const visit=async id=>{const root=show(id);await flush();assert.deepEqual(names(root),[id]);};
        await visit('w1');await visit('w2');
        dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'shift.update',payload:{}}}));
        api.forgetReads(new Set(['workspace']),[{scope:'workspace',id:'w1'}]);
        await visit('w2');await visit('w1');
        assert.deepEqual(sent.map(x=>x[0]),['w1','w2','w1']);
        for(const id of ['w3','w4','w5','w1','w2'])await visit(id);
        assert.deepEqual(sent.slice(3).map(x=>x[0]),['w3','w4','w5','w2']);
    """)


def test_replacing_a_paged_availability_read_stops_old_pages_and_shares_the_new_read(client_modules):
    _available(client_modules, """
        const delayed=Promise.withResolvers();
        let old=true,second;
        const answer=(offset,signal)=>{
            if(old&&offset===200){second=signal;return delayed.promise;}
            return page(Array.from({length:Math.min(200,401-offset)},(_,i)=>person('P'+(offset+i))),offset,offset<400);
        };
        const before=show();await flush();assert.equal(sent.length,2);
        old=false;data.current_availability_revision++;api.forgetReads(new Set(['availability']));
        const a=show(),b=show();await flush();
        delayed.resolve(page([person('old')],200,true));await flush();
        assert.equal(second.aborted,true);assert.deepEqual(names(before),[]);
        const expected=Array.from({length:401},(_,i)=>'P'+i);
        assert.deepEqual(names(a),expected);assert.deepEqual(names(b),expected);
        assert.deepEqual(sent.map(x=>x[1]),[0,200,0,200,400]);
    """)


def test_availability_failures_are_visible_and_never_drop_a_new_sessions_read(client_modules):
    _available(client_modules, """
        const delayed=Promise.withResolvers();
        let mode='old';
        const answer=offset=>{
            if(!offset)return page([person('first')],0,true);
            if(mode==='old')return delayed.promise;
            if(mode==='lost')throw Error('offline');
            if(mode==='denied')return new Response('{}',{status:403});
            return page([person('last')],offset);
        };
        const prior=show();await flush();api.clearSessionState();
        mode='ok';const current=show();await flush();
        delayed.reject(Error('lost old page'));await flush();
        const again=show();await flush();
        assert.deepEqual(names(prior),[]);assert.deepEqual(names(current),['first','last']);
        assert.deepEqual(names(again),['first','last']);assert.equal(sent.length,4);
        api.forgetReads(new Set(['access']));
        mode='denied';const refused=show();await flush();
        assert.match(refused.textContent,/role can’t see/);assert.deepEqual(names(refused),[]);
        mode='lost';const lost=show();await flush();
        assert.match(lost.textContent,/Connection lost/);assert.deepEqual(names(lost),[]);
        mode='ok';const recovered=show();await flush();
        assert.deepEqual(names(recovered),['first','last']);assert.equal(sent.length,10);
    """)
