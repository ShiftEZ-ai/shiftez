"""What a change not saved yet does (change_effect.ts): its own issues lead, the rest of the rota's never look new or solved."""
import pytest

from tests.test_client_draft_move import run_node

EFFECT = r"""
const ce=await import(PLANNER_TOOLS.replace('planner_tools','change_effect'));
const pt=await import(PLANNER_TOOLS);
const cx={me:{organisation:{timezone:'UTC',week_start:6}},catalogues:{people:[{id:'p1',display_name:'Person A'},{id:'p2',display_name:'Person B'}],
  locations:[{id:'l1',name:'Unit 1'},{id:'l2',name:'Unit 2'}],services:[{id:'c1',name:'Clinic One'}],assignment_types:[]}};
const f=(code,shift_id,extra={})=>({severity:'error',code,shift_id,message:code+' words',start:'2026-10-05T08:00:00Z',...extra});
const row=(day,place,people,extra={})=>({start:`${day}T08:00:00Z`,end:`${day}T12:00:00Z`,location_id:place,service_ids:['c1'],type_snapshot:{name:'Clinic duty'},
  participants:people.map(id=>({person_id:id})),...extra});
const change=(id,before,after,fields=[])=>({kind:'changed',before_id:before&&id,after_id:after&&id,before,after,fields});
const move=[change('s1',row('2026-10-04','l1',['p1']),row('2026-10-04','l1',[]),['participants']),
  change('s2',row('2026-10-05','l2',[]),row('2026-10-05','l2',['p1']),['participants'])];
const codes=list=>list.map(x=>x.code+'@'+(x.shift_id||'')).sort();
const seen=e=>({compared:e.compared,added:codes(e.added),solved:codes(e.solved),near:codes(e.near),rest:codes(e.rest),words:ce.effectWords(e)});
"""


def show(client_modules, body):
    got = run_node(client_modules, EFFECT + body + "\nconsole.log(JSON.stringify({got,failures}));process.exit(0);")
    assert got['failures'] == [], got
    return got['got']


def test_new_solved_and_unrelated_issues_are_told_apart(client_modules):
    got = show(client_modules, r"""
const held={must:29,findings:[f('GAP','s2'),f('GAP','s9'),f('SURPLUS','s1',{severity:'warning'}),f('HOURS',null,{person_id:'p2',technical:'40 of 38'}),
  f('WEEKLY_TRAINEE_ROUNDS',null),f('RANKED_FAIR_TURNS',null),f('SUPERVISION_PAIRING','s9')]};
const after=[f('GAP','s1'),f('GAP','s9'),f('SURPLUS','s1',{severity:'warning'}),f('HOURS',null,{person_id:'p2',technical:'44 of 38'})];
const e=ce.changeEffect(held,after,move),html=ce.effectLines(cx,e);
const got={...seen(e),open:html.querySelectorAll('section').map(s=>s.children[0].textContent),rest:html.querySelector('details').textContent};
""")
    assert got['compared'] and got['added'] == ['GAP@s1'] and got['solved'] == ['GAP@s2']
    # More hours over the same limit is the same issue, but it got worse: it is never folded away.
    assert got['near'] == ['HOURS@', 'SURPLUS@s1']
    assert got['words'] == '1 new must fix · 1 solved.'
    assert got['open'] == ['New', 'Solved', 'Still there']
    assert got['rest'].startswith('Already in the rota · 29 must fix')  # the footer's own number


def test_without_the_footers_number_the_folded_line_has_none(client_modules):
    got = show(client_modules, r"""
const line=held=>ce.effectLines(cx,ce.changeEffect(held,[f('GAP','s8'),f('GAP','s9')],move)).querySelector('details').querySelector('summary').textContent;
const same={findings:[f('GAP','s8'),f('GAP','s9')]};
const got=[line(same),line(null),line({...same,must:1})];
""")
    assert got == ['Already in the rota', 'Elsewhere in the rota', 'Already in the rota · 1 must fix']


def test_a_warning_that_becomes_a_must_fix_is_new(client_modules):
    got = show(client_modules, "const got=seen(ce.changeEffect({findings:[f('GAP','s9',{severity:'warning'})]},[f('GAP','s9')],move));")
    assert got['added'] == ['GAP@s9'] and got['words'] == '1 new must fix.'


@pytest.mark.parametrize('held', ['null', 'undefined', '{findings:null,must:29}'])
def test_without_a_current_check_nothing_is_called_new_or_solved(client_modules, held):
    got = show(client_modules, f"const e=ce.changeEffect({held},[f('GAP','s1'),f('GAP','s9'),f('HOURS',null,{{person_id:'p1'}})],move);"
               "const got={...seen(e),text:ce.effectLines(cx,e).textContent};")
    assert (got['compared'], got['added'], got['solved'], got['near'], got['rest']) == (False, [], [], ['GAP@s1', 'HOURS@'], ['GAP@s9'])
    assert 'needs a check' in got['words'] and 'On these sessions and people' in got['text'] and 'Elsewhere in the rota' in got['text']


def test_after_the_rota_moved_on_what_the_person_has_not_seen_leads(client_modules):
    got = show(client_modules, "const e=ce.sinceSeen([f('GAP','s8'),f('GAP','s9')],move,x=>x.shift_id==='s8');const got={...seen(e),text:ce.effectLines(cx,e).textContent};")
    assert got['added'] == ['GAP@s8'] and got['rest'] == ['GAP@s9'] and got['text'].startswith('New')


def test_a_move_is_one_line_and_an_edit_names_only_what_differs(client_modules):
    got = show(client_modules, r"""
const lines=(changes,links=false)=>ce.changeLines(cx,changes,links).querySelectorAll('li').map(l=>l.textContent);
const was=row('2026-10-04','l1',['p1','p2']),now={...row('2026-10-04','l2',['p1']),start:'2026-10-04T09:00:00Z',locked:true,service_ids:[]};
const got={move:lines(move),edit:lines([change('s1',was,now,['start','location_id','locked','service_ids','participants'])]),
  removed:lines([change('s1',was,null)]),added:lines([change('s1',null,was)]),closed:lines([change('s1',was,{...was,cancelled:true,cancellation_reason:'x'},['cancelled','cancellation_reason'])]),
  unknown:lines([change('s1',was,{...was,series_modified:true},['series_modified'])]),
  many:ce.changeLines(cx,Array.from({length:15},(_,i)=>change('s'+i,was,null)),false).querySelector('summary').textContent};
""")
    assert len(got['move']) == 1
    assert 'Person A' in got['move'][0] and 'Unit 1' in got['move'][0] and 'Unit 2' in got['move'][0] and '→' in got['move'][0]
    edit = got['edit'][0]
    for word in ('was Sun 4 Oct · 08:00–12:00', 'was Unit 1', 'Locked', 'Removed: Clinic One', 'Removed: Person B'):
        assert word in edit, edit
    assert 'Person A' not in edit
    assert 'Session removed' in got['removed'][0] and 'New session' in got['added'][0]
    assert 'Closed' in got['closed'][0] and 'closure reason' not in got['closed'][0]
    assert 'Changed' in got['unknown'][0]
    assert got['many'] == '3 more'


def test_presence_in_parts_of_a_session_is_said_with_what_it_was(client_modules):
    got = show(client_modules, r"""
const part=(...h)=>h.map(([a,b])=>({start:`2026-10-04T${a}:00Z`,end:`2026-10-04T${b}:00Z`})),lines=c=>ce.changeLines(cx,c,false).querySelectorAll('li').map(l=>l.textContent);
const roster=(segments,extra={})=>({...row('2026-10-04','l1',[]),participants:[{person_id:'p1',segments}],...extra}),was=roster(part(['08:00','09:30'],['10:15','12:00']));
const longer=roster(part(['08:00','09:30'],['10:15','12:30']),{end:'2026-10-04T12:30:00Z'}),whole=roster([],{end:'2026-10-04T09:00:00Z'}),gone={...was,participants:[]};
const got={longer:lines([change('s1',was,longer,['end','participants'])]),whole:lines([change('s1',was,whole,['end','participants'])]),
  same:lines([change('s1',was,{...was,locked:true},['locked'])]),
  moved:lines([change('s1',was,gone,['participants']),change('s2',row('2026-10-05','l2',[]),row('2026-10-05','l2',['p1']),['participants'])])};
""")
    assert 'Person A · 08:00–09:30, 10:15–12:30 · was 08:00–09:30, 10:15–12:00' in got['longer'][0], got
    assert 'Person A · whole session · was 08:00–09:30, 10:15–12:00' in got['whole'][0], got
    assert 'Person A' not in got['same'][0], got
    assert len(got['moved']) == 1 and 'Person A · whole session · was 08:00–09:30, 10:15–12:00' in got['moved'][0], got


def test_a_drop_that_moves_nobody_says_why(client_modules):
    got = show(client_modules, r"""
const s=(id,people=[],extra={})=>({id,participants:people.map((p,i)=>({id:id+'-'+i,person_id:p})),...extra});
const data={workspace:{},shifts:[s('from',['p1']),s('full',['p2']),s('same',['p1']),s('locked',[],{locked:true}),s('closed',[],{cancelled:true}),s('other',[],{context:true})]};
const got=Object.fromEntries([['from'],['full'],['same'],['locked'],['closed'],['other'],[]].map(ids=>[ids[0]||'none',pt.dropWords(data,'from-0',ids)]));
""")
    assert got == {
        'from': '', 'full': 'No open place here. Drop on a person to exchange.', 'same': 'Already works in this session.',
        'locked': 'This session is locked. Unlock it first.', 'closed': 'This session is closed. Reopen it first.',
        'other': 'Not part of this draft, so nobody can be moved here.',
        'none': 'No session here. Drop on a session with an open place, or on a person to exchange.'}


BULK = r"""
const asks=[],saved=[];let hold=null;
globalThis.fetch=async(path,options)=>{const q=JSON.parse(options.body);
  if(String(path).includes('/planner/preview')){asks.push(q);if(hold)await hold;return json({source_fingerprint:'fp',impact:{counts:{},changes:[change('s1',row('2026-10-04','l1',['p1']),null)]},validation:{valid:true,error_count:0,warning_count:0,findings:[]}});}
  saved.push(q);return json({workspace:{id:'w1',revision:4},shifts:[]});};
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const wide={...cx,refresh:async()=>{},issuesAt:()=>({findings:[],must:0})};
pt.bulkImpactDialog(wide,{workspace:{id:'w1',revision:3,status:'draft'},shifts:[]},['s1'],'remove',()=>{});
const dialog=body.querySelector('dialog'),form=dialog.querySelector('form'),reason=form.querySelector('textarea');
const submit=()=>form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true})),wait=async ms=>{for(let t=0;t<ms;t+=5)await new Promise(r=>setTimeout(r,5));};
// Waits for what it needs, not for a time: a busy machine answers late. `wait` is for what must not happen, in small steps, so one stall never uses it up.
const until=async(what,f)=>{for(let i=0;i<1000&&!f();i++)await wait(10);if(!f())throw new Error('Never came: '+what);};
const checked=()=>until('the check',()=>form.textContent.includes('No new issues')),left=n=>until('save '+n,()=>saved.length===n);
const says=words=>until(words,()=>form.textContent.includes(words)),asked=n=>until('question '+n,()=>asks.length===n),closed=()=>until('the close',()=>!body.querySelector('dialog'));
const ask=()=>form.querySelectorAll('button').find(b=>b.textContent==='Calculate impact');
const type=v=>{reason.value=v;reason.dispatchEvent(new Event('input',{bubbles:true}));reason.dispatchEvent(new Event('change',{bubbles:true}));};
"""


def test_removing_sessions_checks_itself_and_the_reason_keeps_that_check(client_modules):
    got = show(client_modules, BULK + r"""
await checked();const shown=form.textContent,hidden=ask().hidden;
type('Double entry');await wait(20);const kept=form.textContent.includes('No new issues');
submit();await left(1);await closed();
const got={title:dialog.textContent.trim().startsWith('Remove 1 session'),buttons:form.querySelectorAll('button').map(b=>b.textContent),shown,hidden,kept,asks:asks.length,saved:saved.map(q=>[q.payload.reason,q.expected_fingerprint])};
""")
    assert got['title'] and 'Remove 1 session' in got['buttons']
    assert 'Not saved yet. No new issues.' in got['shown'] and 'Session removed' in got['shown']
    assert got['hidden'] and got['kept'] and got['asks'] == 1
    assert got['saved'] == [['Double entry', 'fp']]


def test_a_press_before_the_check_shows_it_first_and_saves_on_the_next(client_modules):
    got = show(client_modules, BULK + r"""
let go;hold=new Promise(r=>go=r);type('Double entry');await asked(1);submit();await wait(20);const early=saved.length;
go();await says('then press again.');const first={saved:saved.length,text:form.textContent};submit();await left(1);
const got={early,first,saved:saved.length,asks:asks.length};
""")
    assert got['early'] == 0 and got['first']['saved'] == 0 and got['saved'] == 1 and got['asks'] == 1
    assert 'Look at what this changes, then press again.' in got['first']['text']


MOVING = BULK + r"""
// The rota can move on (`revision`), and a check can be held (`gate`): its answer comes with `go()`.
let revision=3,gate=null,go=()=>{};const holdCheck=()=>{gate=new Promise(r=>go=()=>{gate=null;r();});};
const reply=(body,status=200)=>new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});
globalThis.fetch=async(path,options)=>{path=String(path);
  if(path.startsWith('/api/workspaces/'))return reply({workspace:{id:'w1',revision,status:'draft'}});
  const q=JSON.parse(options.body);
  if(path.includes('/planner/preview')){asks.push(q);const at=revision;if(gate)await gate;
    return reply({source_fingerprint:'at-'+at,impact:{counts:{},changes:[change('s1',row('2026-10-04','l1',['p1']),null)]},validation:{valid:true,error_count:0,warning_count:0,findings:[]}});}
  saved.push(q);if(q.expected_revision!==revision)return reply({error:{code:'STALE_REVISION',message:'Reload',details:{current_revision:revision}}},409);
  return reply({workspace:{id:'w1',revision:revision+1},shifts:[]});};
const save=form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit');
const press=()=>save.dispatchEvent(new Event('pointerdown',{bubbles:true}));
"""


def test_a_partial_check_never_calls_an_issue_new_or_solved(client_modules):
    got = show(client_modules, MOVING + r"""
const whole=globalThis.fetch;globalThis.fetch=async(path,options)=>{const r=await whole(path,options);if(!String(path).includes('/planner/preview'))return r;
  const b=await r.json();return reply({...b,validation:{...b.validation,scope:'command_changes'}});};
await says('can be told apart.');const got=form.textContent;
""")
    assert 'The rota needs a check before new and solved issues can be told apart.' in got and 'No new issues' not in got


def test_the_fields_only_show_from_the_moment_the_save_leaves_until_its_answer(client_modules):
    """Typed after the command left, a reason was lost: the window closed over the answer to the one before."""
    got = show(client_modules, MOVING + r"""
const quick=globalThis.fetch;let answer=null;
globalThis.fetch=(path,options)=>String(path)==='/api/commands'?new Promise(done=>{saved.push(JSON.parse(options.body));answer=done;}):quick(path,options);
const now=()=>({typed:reason.readOnly===true,button:ask().inert===true,cancel:form.querySelector('.form-footer').querySelectorAll('button')[0].inert===true,text:reason.value});
await checked();type('First');await wait(20);const before=now();
submit();await left(1);const sent=now();
answer(reply({error:{code:'DOMAIN_ERROR',message:'Not now'}},422));await until('the refusal',()=>form.textContent.includes('Not now')&&!reason.readOnly);const refused={...now(),open:!!body.querySelector('dialog'),said:form.textContent.includes('Not now')};
type('Second');await wait(20);submit();await left(2);const again=now();
answer(reply({workspace:{id:'w1',revision:4},shifts:[]}));await closed();
const got={before,sent,refused,again,closed:!body.querySelector('dialog'),saved:saved.map(q=>q.payload.reason)};
""")
    free, held = {'typed': False, 'button': False, 'cancel': False}, {'typed': True, 'button': True, 'cancel': False}
    assert got['before'] == {**free, 'text': 'First'} and got['sent'] == {**held, 'text': 'First'}
    assert got['refused'] == {**free, 'text': 'First', 'open': True, 'said': True}
    assert got['again'] == {**held, 'text': 'Second'} and got['closed'] and got['saved'] == ['First', 'Second']


def test_a_field_drawn_while_the_save_is_on_its_way_waits_as_the_others_do(client_modules):
    """A list that answers late draws its field into a form already sent: it only shows too, so nothing typed there is lost.
    A refusal lets it go as it was drawn; one drawn after that is never held."""
    got = show(client_modules, MOVING + r"""
const quick=globalThis.fetch;let answer=null;const watching=new Set();
globalThis.fetch=(path,options)=>String(path)==='/api/commands'?new Promise(done=>{saved.push(JSON.parse(options.body));answer=done;}):quick(path,options);
globalThis.MutationObserver=class{constructor(f){this.f=f;}observe(n){if(n===form)watching.add(this);}disconnect(){watching.delete(this);}};
const draw=(tag,own=false)=>{const n=new N(tag);n.readOnly=own;form.append(n);for(const w of [...watching])w.f([]);return n;};
const now=(...ns)=>ns.map(n=>n.tagName==='SELECT'?n.inert===true:n.readOnly===true);
await checked();type('First');await wait(20);submit();await left(1);
const text=draw('textarea'),pick=draw('select'),fixed=draw('textarea',true),sent=now(text,pick,fixed,reason);
answer(reply({error:{code:'DOMAIN_ERROR',message:'Not now'}},422));await until('the refusal',()=>form.textContent.includes('Not now')&&!reason.readOnly);
const refused=now(text,pick,fixed,reason),later=now(draw('textarea'),draw('select'));
submit();await left(2);const again=now(text,pick,fixed,reason);
const got={sent,refused,later,again,watching:watching.size,marked:text.dataset.sent===''&&fixed.dataset.sent===undefined};
""")
    assert got['sent'] == [True, True, True, True] and got['again'] == [True, True, True, True], got
    assert got['refused'] == [False, False, True, False] and got['later'] == [False, False], got  # the read-only one stays so
    assert got['marked'] and got['watching'] == 1, got


def test_a_bulk_change_that_could_not_be_checked_never_offers_to_save_without_the_check(client_modules):
    got = show(client_modules, MOVING + r"""
const whole=globalThis.fetch;let down=true;
globalThis.fetch=async(path,options)=>down&&String(path).includes('/planner/preview')?(asks.push(1),reply({error:{code:'BUSY',message:'Busy'}},503)):whole(path,options);
await says('Could not be checked.');type('Double entry');await wait(20);const failed=form.textContent,before=asks.length;
submit();await until('the second try',()=>asks.length>before&&form.textContent.includes('Nothing was saved.'));const pressed={asked:asks.length,saved:saved.length,text:form.textContent};
down=false;submit();await says('then press again.');const first={saved:saved.length,text:form.textContent};submit();await left(1);
const got={failed,asked:before,pressed,first,saved:saved.length};
""")
    assert 'Could not be checked. Press again to try.' in got['failed'] and 'save directly' not in got['failed']
    assert got['pressed']['asked'] > got['asked'] and got['pressed']['saved'] == 0 and 'Nothing was saved.' in got['pressed']['text']
    assert got['first']['saved'] == 0 and 'Look at what this changes, then press again.' in got['first']['text'] and got['saved'] == 1


def test_a_reason_typed_while_the_save_is_on_its_way_is_never_replaced_by_the_one_before(client_modules):
    """The rota moved on, so the save checks again and would go on by itself. A reason typed meanwhile stops it, as any edit does."""
    got = show(client_modules, MOVING + r"""
await checked();type('First reason');revision=4;holdCheck();submit();await asked(2);
const waiting={saved:saved.length,asks:asks.length};
type('Second reason');go();await wait(150);
const stopped={saved:saved.map(q=>q.payload.reason),open:form.isConnected,reason:reason.value};
for(let i=0;i<40&&saved.at(-1).expected_revision<4;i++){press();submit();await wait(150);}
const got={waiting,stopped,last:saved.at(-1).payload.reason,revision:saved.at(-1).expected_revision};
""")
    assert got['waiting'] == {'saved': 1, 'asks': 2}, got  # refused as out of date, and checking again
    assert got['stopped'] == {'saved': ['First reason'], 'open': True, 'reason': 'Second reason'}, got
    assert got['last'] == 'Second reason' and got['revision'] == 4, got


def test_after_a_changed_impact_was_shown_the_next_press_saves_it(client_modules):
    """What the save's own check brought is on screen as any other check is: the person is stopped once, never shut out."""
    got = show(client_modules, MOVING + r"""
const before=globalThis.fetch;let found=[];globalThis.fetch=async(path,options)=>{const r=await before(path,options);if(!String(path).includes('/planner/preview'))return r;
  const b=await r.json();return reply({...b,validation:{valid:!found.length,error_count:found.length,warning_count:0,findings:found}});};
await checked();type('Double entry');revision=4;found=[f('GAP','s1')];press();submit();await says('GAP words');await wait(20);
const stopped={saved:saved.length,open:form.isConnected,text:form.textContent};press();submit();await left(2);
const got={stopped,revisions:saved.map(q=>q.expected_revision),print:saved.at(-1).expected_fingerprint};
""")
    assert got['stopped']['saved'] == 1 and got['stopped']['open'] and 'GAP words' in got['stopped']['text'], got
    assert got['revisions'] == [3, 4] and got['print'] == 'at-4', got


def test_a_check_that_lands_under_a_held_save_button_waits_for_the_next_press(client_modules):
    """Drawn only as the button is let go, it was not there to be read when that press began."""
    got = show(client_modules, MOVING + r"""
holdCheck();type('Double entry');await asked(1);press();go();await wait(80);submit();await says('then press again.');
const first={saved:saved.length,text:form.textContent};press();submit();await left(1);
const got={first,saved:saved.length,asks:asks.length};
""")
    assert got['first']['saved'] == 0 and 'Look at what this changes, then press again.' in got['first']['text'], got
    assert got['saved'] == 1 and got['asks'] == 1, got


def test_the_page_compares_only_with_a_whole_current_check():
    from tests.test_client_draft_move import SRC
    source = (SRC / 'app.ts').read_text(encoding='utf-8')
    held = source[source.index('  issuesAt:(id,revision)'):source.index('  fill:(id,s,person)')]
    for need in ('d.workspace.revision!==revision', '!d.partial', '!d.inputs_behind', 'validation_current===true', "scope!=='command_changes'",
                 'must:footerFrom.get(id)?.must}'):  # the count is the footer's, never one of its own
        assert need in held, need
