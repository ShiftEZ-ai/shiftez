"""Kept leave reads (the real compiled bundle in Node, fetch stubbed) are kept per department leave display setting: the
planner leave read (schedule.ts scheduleLeave), People › Timeline and a rota's Who's available. A session whose account
now carries a changed setting reads leave again, so a newly permitted type shows and a newly restricted type is never
served from a reply read under the wider setting, even before (or without) the live change that forgets kept replies."""
import json
import subprocess

from .test_client_autoschedule_live import FAKE_DOM, GLOBALS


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



def test_whos_available_reads_again_when_the_leave_display_setting_changes(client_modules):
    """A rota's Who's available (rota_availability.ts) keeps one read per rota, revision and leave display setting. Each
    request is recorded with the setting the server read it under: a changed setting that sends none would be shown
    an answer kept from another setting (a narrowed one the wider one's leave types). An unchanged setting shares the
    kept answer, and a sign-out leaves none behind."""
    findings, api, panel = ((client_modules/name).as_uri() for name in ('findings.js', 'api.js', 'rota_availability.js'))
    script = (
        GLOBALS + FAKE_DOM + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        # The panel's loading line asks the fake DOM for prepend.
        "N.prototype.prepend=function(...ns){const old=this.kids;this.kids=[];this.append(...ns);this.kids.push(...old);};"
        f"const f=await import({json.dumps(findings)}),api=await import({json.dumps(api)}),ra=await import({json.dumps(panel)});"
        "const sent=[];globalThis.fetch=async()=>{sent.push(f.leaveShown());return new Response(JSON.stringify({people:[],"
        "layers:[],timezone:'UTC',offset:0,has_more:false,rota_eligibility:null}),{status:200});};"
        "const settle=async()=>{for(let i=0;i<50;i++)await new Promise(r=>setTimeout(r,0));};"
        "const show=async display=>{f.setLeaveDisplay(display,'p1');ra.availabilityPanel({id:'w1',starts_on:'2027-02-01',"
        "ends_on:'2027-02-07'},7);await settle();return [...sent];};"
        "const out={};out.wide=await show('type');out.narrowed=await show('none');out.widened=await show('details');"
        "out.same=await show('details');api.clearSessionState();out.signedOut=await show('details');"
        "console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {
        'wide': ['type'], 'narrowed': ['type', 'none'], 'widened': ['type', 'none', 'details'],
        'same': ['type', 'none', 'details'], 'signedOut': ['type', 'none', 'details', 'details']}
