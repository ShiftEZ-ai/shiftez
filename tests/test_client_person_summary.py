"""Who a person is on hover (person_chips.ts, person_summary.ts), in Node: the chips come from the lists this reader holds;
without lists, from what their person card already shows. Synthetic names."""
import json

from .test_client_app_fragments import cut, node
from .test_client_bidi import DOM_GLOBALS

PERSON = {'id': 'p1', 'revision': 1, 'display_name': 'Dr Synthetic Person', 'tags': ['Evenings', 'First aid'],
          'current_category_ids': ['r1'], 'current_programme_ids': ['g2', 'g1'], 'current_rotation_type_ids': ['t1'], 'current_cohort_ids': ['c1']}
LISTS = {'_versions': {}, 'people': [PERSON], 'categories': [{'id': 'r1', 'name': 'Resident'}, {'id': 'r2', 'name': 'Other rank'}],
         'programmes': [{'id': 'g1', 'name': 'Practice'}, {'id': 'g2', 'name': 'Fellowship'}],
         'rotation_types': [{'id': 't1', 'name': 'Community'}], 'cohorts': [{'id': 'c1', 'name': 'Cohort 27'}]}
CARD = {'person': {**PERSON, 'categorys': [{'id': 'r1', 'name': 'Resident'}], 'programmes': [{'id': 'g1', 'name': 'Practice'}],
                   'rotation_types': [{'id': 't1', 'name': 'Community'}], 'cohorts': [{'id': 'c1', 'name': 'Cohort 27'}]},
        'contacts': [], 'coming_up': [], 'permitted_sections': [], 'actions': [],
        'today': [{'id': 'd1', 'start': '2026-12-24T08:00:00Z', 'end': '2026-12-24T12:00:00Z', 'status': 'published', 'duty_type': 'Clinic duty',
                   'location': 'Main site', 'services': [], 'team': [], 'workspace_id': 'w1'}]}


def summary(client_modules, expression):
    return node(DOM_GLOBALS + f"""
Object.defineProperty(N.prototype,'classList',{{value:{{add(){{}},remove(){{}},toggle(){{}}}}}});
const m={{...await import({json.dumps((client_modules / 'person_chips.js').as_uri())}),...await import({json.dumps((client_modules / 'person_summary.js').as_uri())})}};
const lists={json.dumps(LISTS)},card={json.dumps(CARD)},asked=[];
globalThis.fetch=async path=>{{asked.push(String(path));throw new Error('no network here');}};
const ctx=(catalogues,person_id='me')=>({{catalogues,me:{{person_id,organisation:{{timezone:'UTC'}}}}}});
const names=f=>f&&Object.fromEntries(Object.entries(f).map(([k,v])=>[k,v.map(x=>x.name??x)]));
const words=ns=>ns.map(n=>n.textContent.replace(/\\s+/g,' ').trim());
console.log(JSON.stringify({expression}));process.exit(0);  // a skeleton's own timers would keep Node waiting
""")


def test_a_reader_with_lists_gets_every_fact_at_once_and_an_empty_one_is_left_out(client_modules):
    got = summary(client_modules, "{facts:names(m.listFacts(lists,'p1')),"
                  "drawn:words(m.personHover(ctx(lists),new N('button'),'p1','Dr Synthetic Person')),"
                  "unread:m.personHover(ctx(lists),new N('button'),'p1','Dr Synthetic Person').map(n=>n.getAttribute('aria-hidden')),"
                  "bare:words(m.personHover(ctx({...lists,people:[{id:'p2',display_name:'Dr Bare'}]}),new N('button'),'p2','Dr Bare'))}")
    assert got['facts'] == {'ranks': ['Resident'], 'programmes': ['Practice', 'Fellowship'], 'rotations': ['Community'],
                            'cohorts': ['Cohort 27'], 'tags': ['Evenings', 'First aid']}
    name, who, tags = got['drawn']
    assert name == 'Dr Synthetic Person' and tags == 'EveningsFirst aid'
    # Each kind says what it is for a screen reader; the cohort is left to the opened card.
    assert who == 'Rank: ResidentProgramme: PracticeProgramme: FellowshipRotation: Community'
    assert got['bare'] == ['Dr Bare']
    assert got['unread'] == ['true', None, None]  # the control says the name; its description does not repeat it


def test_a_reader_without_lists_gets_the_facts_of_their_person_card(client_modules):
    """The same facts as the person card draws for a colleague and for oneself."""
    got = summary(client_modules, "{none:m.listFacts({people:lists.people},'p1'),colleague:names(m.cardFacts(card,false)),own:names(m.cardFacts(card,true))}")
    assert got['none'] is None  # the lists are held only with their versions (dom.ts holdsLists)
    assert got['colleague'] == {'ranks': ['Resident'], 'programmes': ['Practice'], 'rotations': [], 'cohorts': [], 'tags': []}
    assert got['own'] == {**got['colleague'], 'rotations': ['Community'], 'cohorts': ['Cohort 27']}


def test_a_name_passed_over_asks_for_nothing(client_modules):
    """Built for ten names, none of them rested on (no card stays open): the server is not asked once."""
    got = summary(client_modules, "await (async()=>{for(let i=0;i<10;i++)m.personHover(ctx({}),new N('button'),'p'+i,'Name '+i);"
                  "await new Promise(r=>setTimeout(r,400));return asked;})()")
    assert got == []


def test_tags_fill_two_rows_then_count_the_rest(client_modules):
    many = ['Evenings', 'Fire warden', 'First aid', 'Exam year', 'Teaching', 'Part time', 'Research', 'Committee', 'Bilingual']
    got = summary(client_modules, f"[m.tagsInTwoRows({json.dumps(many)}),m.tagsInTwoRows(['One','Two']),m.tagsInTwoRows(['x'.repeat(90),'y'.repeat(90),'z']),"
                  f"m.tagChips({json.dumps(many)},true).textContent,m.tagChips({json.dumps(many)}).children.length,m.tagChips([])]")
    shown, two, long, text, all_of_them, none = got
    assert 4 <= shown < len(many) and f'+{len(many) - shown}' in text
    assert two == 2 and 1 <= long <= 2
    assert all_of_them == len(many) and none is None  # the opened card lists them all


def test_leave_says_its_first_and_last_day_nearest_first(client_modules):
    rows = [{'start': '2027-02-01T00:00:00Z', 'end': '2027-02-03T00:00:00Z', 'label': 'Course'},
            {'start': '2027-01-04T00:00:00Z', 'end': '2027-01-05T00:00:00Z', 'label': 'Annual leave'},
            {'start': '2026-11-01T00:00:00Z', 'end': '2026-11-02T00:00:00Z', 'label': 'Over'}]
    got = summary(client_modules, f"m.awayLines({{...card,availability:{{availability:{json.dumps(rows)}}}}},'UTC',Date.parse('2026-12-24T09:00:00Z'))")
    assert [x['label'] for x in got] == ['Annual leave', 'Course']
    assert '–' not in got[0]['dates'] and '–' in got[1]['dates']


def test_the_hover_and_the_opened_card_share_one_answer_until_something_changes(client_modules):
    """The real personCard and the hover's read: one request, also while it is on its way; a live change asks again, news in the Inbox does not."""
    got = summary(client_modules, f"""await (async()=>{{
  const api=await import({json.dumps((client_modules / 'api.js').as_uri())}),pc=await import({json.dumps((client_modules / 'person_card.js').as_uri())}),out=[];
  globalThis.fetch=async path=>{{asked.push(String(path));return new Response(JSON.stringify(card),{{status:200}});}};
  const c=ctx(lists);c.me.roles=['staff'];const settle=()=>new Promise(r=>setTimeout(r,30)),open=async()=>{{pc.personCard(c,lists.people[0]);await settle();out.push(asked.length);}};
  const resting=m.cardRead('p1',true);await open();await resting;await open();
  api.forgetReads(new Set(['inbox']));await open();
  api.forgetReads(new Set(['catalogue']));await open();await open();
  return {{out,paths:[...new Set(asked)]}};}})()""")
    assert got == {'out': [1, 1, 1, 2, 2], 'paths': ['/api/people/p1/card?partial=true']}


DATED = {**LISTS,
         'people': [{**PERSON, 'active': True}, {**PERSON, 'id': 'p2', 'active': False, 'inactive_from': '2027-01-01'}],
         'categories': [{'id': 'r1', 'name': 'Resident'}, {'id': 'r2', 'name': 'Senior'}, {'id': 'r3', 'name': 'Closed rank', 'ends_on': '2027-02-01'}],
         'programmes': [{'id': 'g1', 'name': 'Practice'}, {'id': 'g2', 'name': 'Fellowship', 'active': False}],
         'cohorts': [{'id': 'c1', 'name': 'Cohort 27', 'programme_id': 'g1'}, {'id': 'c2', 'name': 'Fellows', 'programme_id': 'g2'}],
         'memberships': [{'person_id': p, 'category_id': r, 'starts_on': a, 'ends_on': b} for p, r, a, b in (
             ('p1', 'r1', '2026-01-01', '2027-03-01'), ('p1', 'r2', '2027-03-01', None), ('p1', 'r3', '2026-01-01', None),
             ('p2', 'r1', '2026-01-01', None), ('p3', 'r1', '2026-01-01', None))],
         'programme_memberships': [{'person_id': 'p1', 'programme_id': 'g1', 'starts_on': '2026-01-01'}, {'person_id': 'p1', 'programme_id': 'g2', 'starts_on': '2026-01-01'},
                                   {'person_id': 'p1', 'programme_id': 'elsewhere', 'starts_on': '2026-01-01'}],
         'rotations': [{'person_id': 'p1', 'rotation_type_id': 't1', 'cohort_id': c, 'starts_on': a, 'ends_on': b} for c, a, b in (
             ('c1', '2027-01-10', '2027-01-20'), ('c2', '2027-04-01', '2027-05-01'))]}


def test_the_facts_of_another_day_are_the_records_in_force_on_it(client_modules):
    """The one rule for a duty's card and People's As of (dated_facts.ts), as packages/domain/conditions.py rule_holds: a record
    counts while it and what it names are in force, a rotation while its cohort and programme are too, and nothing does once
    the person has left. What the lists do not hold is left out."""
    script = f"""const d=await import({json.dumps((client_modules / 'dated_facts.js').as_uri())}),lists={json.dumps(DATED)};
const at=(day,i=0)=>d.placedOn(lists,day)(lists.people[i]);
console.log(JSON.stringify({{january:at('2027-01-15'),march:at('2027-03-01'),april:at('2027-04-02'),stays:at('2026-12-31',1),left:at('2027-01-01',1),short:d.placedOn({{people:lists.people}},'2027-01-15')(lists.people[0])}}))"""
    got = node(script)
    assert got['january'] == {'ranks': ['r1', 'r3'], 'programmes': ['g1'], 'rotations': ['t1'], 'cohorts': ['c1']}
    # The first rank ends the day the next one starts; the closed rank and the closed programme hold nobody.
    assert got['march'] == {'ranks': ['r2'], 'programmes': ['g1'], 'rotations': [], 'cohorts': []}
    assert got['april'] == got['march']
    nothing = {'ranks': [], 'programmes': [], 'rotations': [], 'cohorts': []}
    assert got['stays'] == {**nothing, 'ranks': ['r1']} and got['left'] == nothing and got['short'] == nothing


def test_peoples_as_of_reads_the_same_rule(client_modules):
    """Another day on People: a closed rank or programme is nobody's (the table's column, its filter and "No rank")."""
    body = cut((client_modules / 'people_page.js').read_text(encoding='utf-8'), r'\n    (const infoFor = \(day\) => \{.*?\n    \};)\n')
    script = f"""const {{placedOn,activeOn}}=await import({json.dumps((client_modules / 'dated_facts.js').as_uri())}),catalogues={json.dumps(DATED)};
const people=catalogues.people,full=true,departmentToday=()=>'2026-12-24',none=new Map(),eligibleOf=none,grantsOf=none,ranksOf=new Map([['p1',catalogues.memberships.filter(r=>r.person_id==='p1')]]);
{body}
const of=day=>{{const x=infoFor(day).get('p1');return [x.ranks,x.programmes,x.member];}};console.log(JSON.stringify([of(''),of('2027-03-01')]));"""
    assert node(script) == [[['r1'], ['g2', 'g1'], True], [['r2'], ['g1'], True]]


def test_a_duty_of_another_day_says_the_day_only_where_its_facts_are_not_todays(client_modules):
    head = "(c,day)=>{const h=m.whoHead(c,'p1',day);return h&&words(h.childNodes);}"
    got = summary(client_modules, "(()=>{const T=d=>{const x=new Date(Date.now()+d*864e5).toISOString().slice(0,10);return x;},"
                  f"head={head},year=T(400).slice(0,4),"
                  "own={...lists,people:[{...lists.people[0],current_category_ids:['r1'],current_programme_ids:['g1'],current_rotation_type_ids:[],current_cohort_ids:[]}],"
                  "memberships:[{person_id:'p1',category_id:'r1',starts_on:'2020-01-01',ends_on:T(100)},{person_id:'p1',category_id:'r2',starts_on:T(100)}],"
                  "programme_memberships:[{person_id:'p1',programme_id:'g1',starts_on:'2020-01-01'}],rotations:[]};"
                  "return {year,today:head(own,T(0)),same:head(own,T(30)),other:head(own,T(400)),"
                  "unheld:head({...own,memberships:[],programme_memberships:[]},T(30)),short:head({_versions:{},people:own.people,categories:own.categories,programmes:own.programmes},T(30))};})()")
    now = ['Rank: ResidentProgramme: Practice', 'EveningsFirst aid']
    assert got['today'] == got['same'] == now
    who, tags = got['other']
    assert who.startswith('Rank: Other rankProgramme: Practiceon ') and who.endswith(got['year']) and tags == now[1]
    # Records this reader's lists do not hold, and the short lists of Home: left out, never "none", and no day is claimed.
    assert got['unheld'] == got['short'] == [now[1]]
