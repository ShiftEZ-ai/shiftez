"""The cards, goals and limits of a person's Workload tab (person_profile.ts periodCards), drawn from the server's answer by
the compiled module in Node. Who may see a rank is the server's decision (test_person_fairness); here it is said or not."""
import json
import re

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS
from .test_client_read_recovery import run
from .test_client_settings_footer import FOOTER_DOM


@pytest.fixture
def drawn(client_modules, tmp_path):
    """The words of each card and of each line, per section."""
    source = (client_modules / 'person_profile.js').read_text(encoding='utf-8')
    source = re.sub(r"from '\./([\w-]+\.js)'", lambda name: f"from {json.dumps((client_modules / name[1]).as_uri())}", source)
    module = tmp_path / 'person_profile_cards.mjs'  # the compiled client is shared and never written to
    module.write_text(source + '\nexport {periodCards};\n', encoding='utf-8')
    return lambda period, fair=None: node(DOM_GLOBALS + f"""
Object.defineProperties(N.prototype,{{lastChild:{{get(){{return this.childNodes.at(-1)??null;}}}},classList:{{value:{{add(){{}}}}}}}});
const {{periodCards}}=await import({json.dumps(module.as_uri())});
const ctx={{catalogues:{{}},zone:'UTC',me:{{organisation:{{timezone:'UTC'}}}}}};
const parts=periodCards(ctx,{{id:'p1'}},{json.dumps(period)},{json.dumps(fair)},null).filter(part=>part&&part.querySelectorAll);
const lines=part=>part.tagName==='LI'?[part]:(part.childNodes||[]).flatMap(lines);
const words=part=>part.textContent.replace(/\\s+/g,' ').trim();
console.log(JSON.stringify({{cards:parts[0].children.map(card=>card.children.map(words)),
  sections:parts.slice(1).map(part=>lines(part).map(words))}}));""")


PERIOD = {'key': 'this_rota', 'starts_on': '2026-12-01', 'ends_on': '2027-01-01', 'weekends': [{'value': 1}], 'quotas': [], 'limits': [],
          'totals': {'duties': 4, 'session_units': 4, 'hours': 16, 'overtime_offered_hours': 0}}


def goal(**person):
    return {'goals': [{'name': 'Fair duties', 'aim': 'fair_share', 'metric': 'duties', 'unit': 'duties', 'starts_on': '2026-12-01',
                       'ends_on': '2027-01-01', 'pairs': [], 'people': [{'actual': 4, 'expected': 3, 'low': 2, 'high': 4, 'cost': 1,
                                                                          'status': 'within', **person}]}]}


@pytest.mark.parametrize('sent,said', [({'rank': 2, 'peers': 7}, 'rank 2 of 7'), ({}, 'Fair duties')], ids=['with a rank', 'without'])
def test_fairness_says_a_rank_only_when_the_server_sends_one(drawn, sent, said):
    cards = drawn(PERIOD, goal(**sent))['cards']
    assert [card[0] for card in cards] == ['Duties', 'Session units', 'Hours', 'Weekends', 'Fairness']
    assert cards[-1] == ['Fairness', 'Within tolerance', said]


@pytest.mark.parametrize('person,said', [
    ({'high': None}, 'On aim'), ({'status': 'above', 'actual': 6}, 'Above by 3'), ({'status': 'below', 'actual': 1}, 'Below by 2')])
def test_fairness_is_a_short_status_never_a_bare_fraction(drawn, person, said):
    assert drawn(PERIOD, goal(**person))['cards'][-1][1] == said


@pytest.mark.parametrize('units,expected', [(0, '0 units'), (1, '1 unit'), (4, '4 units'), (1.5, '1.5 units')])
def test_people_detail_drawer_uses_session_unit_words(drawn, units, expected):
    period = {**PERIOD, 'totals': {**PERIOD['totals'], 'session_units': units}}
    assert drawn(period)['cards'][1] == ['Session units', expected]


def test_a_daily_limit_is_one_line_with_its_fullest_day(drawn):
    """A maximum checked every day of the period reads as one line, not a line a day; another rule keeps its own."""
    day = lambda n, actual, **rule: {'policy_id': 'daily', 'policy_name': 'One duty a day', 'group': '', 'kind': 'max_duties', 'maximum': 1,
                                     'start': f'2026-12-{n:02d}', 'end': f'2026-12-{n + 1:02d}', 'actual': actual, **rule}
    limits = [*(day(n, 1 if n == 9 else 0) for n in range(1, 31)),
              day(1, 20, policy_id='month', policy_name='Hours a month', kind='max_hours', maximum=48, end='2027-01-01')]
    sections = drawn({**PERIOD, 'limits': limits})['sections']
    assert len(sections) == 1 and len(sections[0]) == 2, sections
    daily, month = sections[0]
    assert 'One duty a day' in daily and 'Maximum 1 · 30 periods · fullest 9 Dec 2026 – 9 Dec 2026' in daily
    assert 'Hours a month' in month and 'Maximum 48 h' in month and 'periods' not in month


def test_open_places_paging_preserves_focus_on_stale_ended_and_last_page(client_modules, tmp_path):
    """Paging open places keeps keyboard focus off document.body on stale/ended rotas, empty last pages,
    and detached active elements, while never stealing focus when the user moved elsewhere in flight."""
    source = (client_modules / 'person_profile.js').read_text(encoding='utf-8')
    source = re.sub(r"from '\./([\w-]+\.js)'", lambda name: f"from {json.dumps((client_modules / name[1]).as_uri())}", source)
    module = tmp_path / 'person_profile_open_places.mjs'
    module.write_text(source + '\nexport {scoreCard};\n', encoding='utf-8')
    got = node(FOOTER_DOM + f"""
const _timers=[];
globalThis.window.setTimeout=(cb,ms)=>{{_timers.push({{cb,ms}});return _timers.length;}};
globalThis.window.clearTimeout=()=>{{}};
const flushShortTimers=()=>{{
  const due=_timers.filter(t=>t.ms<=100);_timers.length=0;
  for(const t of due)t.cb();
}};
document.getElementById=id=>document.body.querySelectorAll('*').find(n=>n.attrs?.id===id)||null;
Object.defineProperty(N.prototype,'tabIndex',{{
  get(){{return this._tabIndex??-1;}},
  set(v){{this._tabIndex=Number(v);this.setAttribute('tabindex',String(v));}},
  configurable:true,
}});
const _prevMatches=N.prototype.matches;
N.prototype.matches=function(sel){{
  if(sel.trim()==='button:not(:disabled)')return this.tagName==='BUTTON'&&!this.disabled;
  return _prevMatches.call(this,sel);
}};
let resetOnDetach=true;
const _origReplaceWith=N.prototype.replaceWith;
N.prototype.replaceWith=function(...ns){{
  const hadFocus=document.activeElement&&this.contains(document.activeElement);
  _origReplaceWith.call(this,...ns);
  if(hadFocus&&resetOnDetach)document.activeElement=document.body;
}};
const {{scoreCard}}=await import({json.dumps(module.as_uri())});
const person={{id:'p1',display_name:'Dr Synthetic Person'}};
const baseRota=(more={{}})=>({{
  workspace_id:'w1',publication_id:null,name:'December rota',starts_on:'2026-12-01',ends_on:'2027-01-01',
  basis:'stored_draft_check',fresh:true,score:0,person_score:0,contributions:[],findings:[],rule_weights:[],
  contributions_complete:true,open_places:[],open_places_total:25,opportunity_score:0,
  opportunity_basis:'current_recorded_inputs',open_limit:20,open_offset:0,open_has_more:true,...more,
}});
const onePlace={{shift_id:'s1',start:'2026-12-05T08:00:00Z',end:'2026-12-05T12:00:00Z',
  session_label:'Day shift',service_names:['Clinic 1'],location_name:'Room 1',status:'ok',team_lead:false,score_delta:2}};
const requests=[],queue=[];
let pending=null;
globalThis.fetch=(url)=>{{
  requests.push(String(url));
  const next=queue.shift();
  if(next==='HOLD')return new Promise(resolve=>{{pending=resolve;}});
  if(next.status&&next.status>=400)return Promise.resolve(new Response(JSON.stringify(next.body),{{status:next.status,headers:{{'Content-Type':'application/json'}}}}));
  return Promise.resolve(json(next));
}};
const liveText=()=>{{flushShortTimers();return document.getElementById('sr-live-polite')?.textContent||'';}};
const clickButton=(root,label)=>{{
  const btn=root.querySelectorAll('button').find(b=>b.textContent===label&&!b.disabled);
  if(!btn)throw new Error('Missing enabled button: '+label);
  btn.focus();
  btn.dispatchEvent(new Event('click'));
}};
const outside=document.createElement('button');outside.textContent='Outside control';
document.body.append(outside);
outside.focus();

// 1. Initial load never steals focus; paging to an empty last page focuses Earlier and announces.
queue.push({{draft:baseRota({{open_places:[onePlace],open_offset:0,open_has_more:true}}),published:null}});
const host=document.createElement('div');document.body.append(host);
host.append(scoreCard(ctx,person,baseRota()));
await settle();
const afterInitialFocus=document.activeElement===outside;
const initialPager=(host.querySelector('.dt-pager')?.querySelectorAll('button')||[]).map(b=>[b.textContent,b.disabled]);

queue.push({{draft:baseRota({{open_places:[],open_offset:20,open_has_more:false}}),published:null}});
clickButton(host,'Later');
await settle();
const page2={{
  text:host.textContent.includes('None on this page.'),
  focused:document.activeElement?.textContent,
  focusedConnected:!!document.activeElement?.isConnected,
  announced:liveText(),
}};

queue.push({{draft:baseRota({{open_places:[onePlace],open_offset:0,open_has_more:true}}),published:null}});
clickButton(host,'Earlier');
await settle();
const page1Back={{
  focused:document.activeElement?.textContent,
  announced:liveText(),
}};

// 2. Stale rota on paging (fresh: false) moves focus to the warning note instead of document.body.
queue.push({{draft:baseRota({{fresh:false,open_places:[],open_offset:20,open_has_more:false}}),published:null}});
clickButton(host,'Later');
await settle();
const staleNote=host.querySelector('.notice.warning');
const stale={{
  hasWarning:!!staleNote,
  tabindex:staleNote?.getAttribute('tabindex'),
  focusedWarning:document.activeElement===staleNote,
  notBody:document.activeElement!==document.body,
  announced:liveText(),
}};

// 3. Ended draft (409 WORKFLOW_STATE) with detached activeElement still recovers focus to the warning note.
const host2=document.createElement('div');document.body.append(host2);
queue.push({{draft:baseRota({{open_places:[onePlace],open_offset:0,open_has_more:true}}),published:null}});
host2.append(scoreCard(ctx,person,baseRota()));
await settle();
resetOnDetach=false;
queue.push({{status:409,body:{{error:{{code:'WORKFLOW_STATE',message:'Draft ended'}}}}}});
clickButton(host2,'Later');
await settle();
resetOnDetach=true;
const endedNote=host2.querySelector('.notice.warning');
const ended={{
  hasWarning:!!endedNote,
  tabindex:endedNote?.getAttribute('tabindex'),
  focusedWarning:document.activeElement===endedNote,
  announced:liveText(),
}};

// 4. If the user moved focus to another live control while paging is in flight, stale response does not steal focus.
const host3=document.createElement('div');document.body.append(host3);
queue.push({{draft:baseRota({{open_places:[onePlace],open_offset:0,open_has_more:true}}),published:null}});
host3.append(scoreCard(ctx,person,baseRota()));
await settle();
queue.push('HOLD');
clickButton(host3,'Later');
outside.focus();
pending(json({{draft:baseRota({{fresh:false,open_places:[],open_offset:20,open_has_more:false}}),published:null}}));
await settle();
const keptOutside={{
  hasWarning:!!host3.querySelector('.notice.warning'),
  stayedOnOutside:document.activeElement===outside,
}};

console.log(JSON.stringify({{afterInitialFocus,initialPager,page2,page1Back,stale,ended,keptOutside,requests,failures}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['afterInitialFocus'] is True
    assert got['initialPager'] == [['Earlier', True], ['Later', False]]
    assert got['page2'] == {
        'text': True,
        'focused': 'Earlier',
        'focusedConnected': True,
        'announced': 'Open places. Page 2: none on this page.',
    }
    assert got['page1Back'] == {
        'focused': 'Later',
        'announced': 'Open places. Page 1: 1 on this page.',
    }
    assert got['stale'] == {
        'hasWarning': True,
        'tabindex': '-1',
        'focusedWarning': True,
        'notBody': True,
        'announced': 'This rota changed. Reload the page for its current open places.',
    }
    assert got['ended'] == {
        'hasWarning': True,
        'tabindex': '-1',
        'focusedWarning': True,
        'announced': 'This rota changed. Reload the page for its current open places.',
    }
    assert got['keptOutside'] == {
        'hasWarning': True,
        'stayedOnOutside': True,
    }
    assert any('open_offset=20' in url and 'workspace_id=w1' in url for url in got['requests'])


WORKLOAD = r"""
const {personProfilePanels}=await mod('person_profile.js');
const open=()=>personProfilePanels(ctx,{id:'p1'},{}).find(([key])=>key==='workload')[2]();
const month={key:'this_month',starts_on:'2026-10-01',ends_on:'2026-11-01',weekends:[],quotas:[],limits:[],
  totals:{duties:7,session_units:7,hours:28}};
const rota={workspace_id:'w1',publication_id:'pub',name:'Autumn',starts_on:'2026-09-23',ends_on:'2026-10-11',
  fresh:true,contributions:[],rule_weights:[],findings:[],open_places:[],open_has_more:false};
const work={workspace:{id:'w1'},periods:[{...month,key:'this_rota',starts_on:rota.starts_on,ends_on:rota.ends_on,
  totals:{...month.totals,duties:3}}]};
const reads=[];
"""


@pytest.mark.parametrize('kind', ['published', 'draft'])
def test_late_rota_cannot_relabel_the_selected_month_or_read_open_places(client_modules, kind):
    run(client_modules, WORKLOAD + f"const kind={json.dumps(kind)};" + r"""
ctx.me.roles=['coordinator'];
const late=hold(),score={[kind]:kind==='draft'?{...rota,publication_id:null}:rota};
globalThis.fetch=async path=>{
  reads.push(path);
  if(path.includes('/score'))return json(score);
  if(path.endsWith('/workload'))return json({periods:[month]});
  if(path.includes('/fairness'))return late.promise;
  return json(work);
};
main.append(open());await settle();
const pick=named(main,'Period');
if(kind==='draft'){change(pick,'w1');await settle();}
assert.equal(pick.value,'w1');
assert.ok(reads.some(path=>path.includes('/fairness')));
pick.focus();change(pick,'this_month');await settle();
const shown=()=>[pick.value,main.querySelector('.pr-period').querySelector('small').textContent,
  main.querySelector('.ov-stat').textContent];
const october=['this_month','1 Oct 2026 – 31 Oct 2026','Duties7'];
assert.deepEqual(shown(),october);
late.send(json({workspace:work.workspace,goals:[]}));await settle();
assert.deepEqual(shown(),october);
assert.equal(document.activeElement,pick);
assert.deepEqual(reads.filter(path=>path.includes('open_limit')),[]);
""")


@pytest.mark.parametrize('dropped', [False, True])
def test_closed_workload_stops_after_score_even_when_the_read_drops(client_modules, dropped):
    run(client_modules, WORKLOAD + f"const dropped={json.dumps(dropped)};" + r"""
const late=hold();
globalThis.fetch=async path=>{reads.push(path);return path.endsWith('/score')?late.promise:json({periods:[month]});};
const root=open();main.append(root);await settle();root.remove();
late.send(dropped?Promise.reject(new TypeError('Connection lost')):json({published:rota}));await settle();
assert.deepEqual(reads,['/api/people/p1/score']);
""")


def test_shared_score_finishes_for_a_hidden_live_tab_and_reopening_reads_again(client_modules):
    run(client_modules, WORKLOAD + r"""
const late=hold();
globalThis.fetch=async path=>{
  reads.push(path);
  if(path.endsWith('/score'))return late.promise.then(()=>json({published:rota}));
  if(path.includes('open_limit'))return json({published:rota});
  return json(path.endsWith('/fairness')?{workspace:work.workspace,goals:[]}:work);
};
main.append(open());const live=open();main.replaceChildren(live);live.hidden=true;
late.send();await settle();
const expected=['score','workload?on=2026-09-23','fairness','score?open_limit=20&open_offset=0'].map(x=>'/api/people/p1/'+x);
assert.deepEqual(reads,expected);
live.hidden=false;assert.match(live.textContent,/Duties3.*Score in Autumn/);
main.replaceChildren(open());await settle();
assert.deepEqual(reads,[...expected,...expected]);
assert.match(main.textContent,/Duties3.*Score in Autumn/);
""")
