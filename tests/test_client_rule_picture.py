"""A rule's lines as a picture (rule_picture.ts), run in the real client: no line is left out or drawn as another, places
are only drawn together when all they say is the same, and nothing is called tighter where nothing compares."""
import json

from .test_client_rule_line_note import _run_node


def run(client_modules, body, payload):
    return _run_node(client_modules, f"const P=await import({json.dumps((client_modules / 'rule_picture.js').as_uri())});" + body, payload)


def ask(lo=None, hi=None, unit='', pref=False):
    return [{'text': f'≤ {hi}' if lo is None else f'≥ {lo}' if hi is None else f'{lo}–{hi}', 'unit': unit, 'lo': lo, 'hi': hi, 'pref': pref}]


def line(ident, asks, **more):
    return {'id': ident, 'asks': asks, 'says': ident, 'who': '', 'person': False, 'where': '', 'at': None, 'days': None, 'hours': '', 'reach': None,
            'lock': False, 'more': False, 'idle': '', 'miss': '', **more}


def session(ident, place, duty, days, asks, **more):
    return line(ident, asks, where=f'{place} · {duty}', at={'place': place, 'duty': duty}, days=days, **more)


PARTS = """const got=P.pictureOf(payload,[6,0,1,2,3,4,5]),lane=l=>[l.who,l.lines.map(x=>x.id)];
console.log(JSON.stringify({grids:got.grids.map(g=>({places:g.places,days:g.days,rows:g.rows.map(r=>[r.duty,r.cells.map(c=>c.map(l=>l.id))]),twins:[...g.twins],also:g.also.map(lane),alsoTwins:g.alsoTwins.map(l=>l.id)})),
  sections:got.sections.map(s=>({places:s.places,lanes:s.lanes.map(lane),twins:[...s.twins].map(([k,v])=>[k,v.map(l=>l.id)])})),own:got.own.map(lane)}));"""


def drawn(got):
    """Every line id the picture holds, from any of its parts."""
    ids = set()

    def walk(x):
        if isinstance(x, str):
            ids.add(x)
        elif isinstance(x, dict):
            ids.update([x['id']] if 'id' in x else [])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(got)
    return ids


def test_a_week_of_sessions_is_a_grid_and_equal_clinics_are_one(client_modules):
    lines = [session(f'{c}{duty}{d}', f'Clinic {c}', duty, [d], ask(1, 2 if d else 3)) for c in 'ABC' for duty in ('early', 'late') for d in range(3)]
    lines[-1]['asks'] = ask(1, 5)  # clinic C differs in one session
    lines += [line('A-max', ask(hi=2), where='Clinic A'), line('B-max', ask(hi=2), where='Clinic B'), line('all', ask(1)),
              session('A-senior', 'Clinic A', 'early', None, ask(1), who='Senior'), session('B-senior', 'Clinic B', 'early', None, ask(1), who='Senior'),
              line('one', ask(hi=1), where='Clinic A', who='Person 1', person=True), line('site', ask(hi=4), where='North site')]
    got = run(client_modules, PARTS, lines)
    assert [g['places'] for g in got['grids']] == [['Clinic A', 'Clinic B'], ['Clinic C']]
    first = got['grids'][0]
    assert first['days'] == [0, 1, 2] and first['rows'][0] == ['early', [['Aearly0'], ['Aearly1'], ['Aearly2']]]
    assert first['also'] == [['', ['A-max']], ['Senior', ['A-senior']]] and first['alsoTwins'] == ['B-max', 'B-senior']
    assert got['sections'][0] == {'places': [''], 'lanes': [['', ['all']]], 'twins': []} and got['own'] == [['Person 1', ['one']]]
    assert {x['id'] for x in lines} <= drawn(got)


def test_places_are_together_only_when_every_word_is_the_same(client_modules):
    base = [line(f'{c}-{who}', ask(hi=n), where=c, who=who) for c in ('A', 'B', 'C', 'D', 'E') for who, n in (('Resident', 4), ('', 6))]
    for ident, change in (('C-Resident', {'asks': ask(hi=4, pref=True)}), ('D-', {'idle': 'Covered by at most 2'}), ('E-', {'more': True})):
        next(x for x in base if x['id'] == ident).update(change)
    got = run(client_modules, PARTS, base)
    assert got['grids'] == [] and [s['places'] for s in got['sections']] == [['A', 'B'], ['C'], ['D'], ['E']]
    assert got['sections'][0]['twins'] == [['B', ['B-Resident', 'B-']]] and {x['id'] for x in base} <= drawn(got)


def test_darker_is_tighter_only_among_numbers_that_compare(client_modules):
    lines = [line('4', ask(hi=4, unit='/ week')), line('2', ask(hi=2, unit='/ week')), line('6', ask(hi=6, unit='/ week')), line('month', ask(hi=1, unit='/ month')),
             line('rest', ask(lo=20)), line('less', ask(lo=8)), line('range', ask(1, 3)), line('wish', ask(hi=1, unit='/ week', pref=True)), line('idle', ask(hi=1, unit='/ week'), idle='Covered by at most 4')]
    got = run(client_modules, "const ls=payload;console.log(JSON.stringify([...P.shade(ls)].map(([l,n])=>[l.id,n])));", lines)
    assert dict(got) == {'2': 1, '4': 4, '6': 6, 'rest': 1, 'less': 6}


def test_days_side_by_side_depend_on_the_first_day_of_the_week(client_modules):
    runs = "console.log(JSON.stringify([[[0,1,2,3,4],[6,0,1,2,3,4,5]],[[5,6],[0,1,2,3,4,5,6]],[[5,6],[6,0,1,2,3,4,5]],[null,[0,1,2,3,4,5,6]],[[0,2],[0,1,2,3,4,5,6]]].map(x=>P.dayRun(...x))));"
    assert run(client_modules, runs, {}) == [{'at': 1, 'len': 5}, {'at': 5, 'len': 2}, None, {'at': 0, 'len': 7}, None]


def test_places_that_differ_in_one_number_are_said_once(client_modules):
    cases = [['Clinic 1', 'Clinic 2', 'Clinic 3'], ['Clinic 5', 'Clinic 1', 'Clinic 2'], [f'Clinic {n} · Early' for n in (1, 2, 3, 9)],
             ['Clinic 1', 'Room 2'], ['Clinic 1 · Early', 'Clinic 2 · Late'], ['North', 'South'], ['Clinic 1']]
    said = run(client_modules, 'console.log(JSON.stringify(payload.map(P.placesWords)));', cases)
    assert said == ['Clinic 1–3', 'Clinic 1, 2, 5', 'Clinic 1–3, 9 · Early', 'Clinic 1, Room 2', 'Clinic 1 · Early, Clinic 2 · Late', 'North, South', 'Clinic 1']


def test_the_same_number_is_the_same_green_at_every_clinic(client_modules):
    """The scale is the rule's, not a card's; a place named by its card is not said again on its blocks."""
    lines = [line(str(n), ask(hi=n, unit='/ week')) for n in (1, 4, 6)] + [line('A4', ask(hi=4, unit='/ week'), where='Clinic A'), line('A6', ask(hi=6, unit='/ week'), where='Clinic A')]
    got = run(client_modules, """const el=P.rulePicture(P.pictureOf(payload,[0,1,2,3,4,5,6]),{open(){},pointed:null,all:true,showAll(){}});
console.log(JSON.stringify([...el.querySelectorAll('.pic-block')].map(b=>[b.getAttribute('data-line'),b.getAttribute('data-tint'),b.textContent])));""", lines)
    tint = {ident: n for ident, n, _ in got}
    assert tint['A4'] == tint['4'] and tint['A6'] == tint['6'] and tint['1'] == '1'
    assert not [words for _, _, words in got if 'Clinic A' in words]


def test_an_empty_day_offers_a_line_only_where_one_may_be_added(client_modules):
    """One clinic's empty Wednesday: the place, duty and day pressed are the ones handed on, and a grid stays one Tab stop."""
    lines = [session(f'{duty}{d}', 'Clinic A', duty, [d], ask(1, 2)) for duty in ('early', 'late') for d in range(4) if (duty, d) != ('late', 2)]
    got = run(client_modules, """const p=P.pictureOf(payload,[0,1,2,3,4,5,6]),asked=[],draw=o=>P.rulePicture(p,{open(){},pointed:null,all:true,showAll(){},...o});
const may=draw({add:(places,duty,day)=>asked.push([places,duty,day])}),mayNot=draw({});
may.querySelectorAll('.pic-add').forEach(b=>b.click());
console.log(JSON.stringify({asked,said:may.querySelectorAll('.pic-add').map(b=>b.getAttribute('aria-label')),none:mayNot.querySelectorAll('.pic-add').length,
  stops:may.querySelectorAll('tbody button').filter(b=>b.tabIndex===0).map(b=>b.getAttribute('data-line'))}));""", lines)
    assert got['asked'] == [[['Clinic A'], 'late', 2]] and got['none'] == 0
    assert got['said'] == ['Clinic A, late, Wednesday: nothing said. Add a line'] and got['stops'] == ['early0']


def test_a_week_grid_and_what_stands_under_it_are_one_flat_green(client_modules):
    """Only a fault speaks there: a limit for all duties of the clinic is no darker than its sessions."""
    lines = [session(f'early{d}', 'Clinic A', 'early', [d], ask(hi=1 + d)) for d in range(6)] + [line('clinic', ask(hi=2), where='Clinic A'), line('all', ask(hi=4)), line('few', ask(hi=1), where='Clinic B')]
    got = run(client_modules, """const el=P.rulePicture(P.pictureOf(payload,[0,1,2,3,4,5,6]),{open(){},pointed:null,all:true,showAll(){}});
console.log(JSON.stringify([...el.querySelectorAll('.pic-block')].map(b=>[b.getAttribute('data-line'),b.getAttribute('data-tint')])));""", lines)
    tint = dict(got)
    assert [tint[f'early{d}'] for d in range(6)] == [None] * 6 and tint['clinic'] is None
    assert tint['few'] == '1' and tint['all'] == '6'


def test_a_block_is_spoken_as_it_is_drawn_then_in_full(client_modules):
    """WCAG 2.5.3: who says the words on the block to their computer presses that block."""
    lines = [line('a', ask(hi=4, unit='/ week'), who='Resident', says='Resident: at most 4 duties per calendar week', lock=True),
             line('b', ask(hi=6, unit='/ week', pref=True), says='Everyone: at most 6 duties per calendar week', idle='Covered by at most 4')]
    got = run(client_modules, """const el=P.rulePicture(P.pictureOf(payload,[0,1,2,3,4,5,6]),{open(){},pointed:null,all:true,showAll(){}});
console.log(JSON.stringify([...el.querySelectorAll('.pic-block')].map(b=>[b.textContent.replace(/\\s+/g,' ').trim(),b.getAttribute('aria-label')])));""", lines)
    assert got == [['≤ 4 / week', '≤ 4 / week: Resident: at most 4 duties per calendar week. safety, always mandatory'],
                   ['prefer ≤ 6 / week covered by at most 4', 'prefer ≤ 6 / week covered by at most 4: Everyone: at most 6 duties per calendar week']]


def test_a_safety_lock_is_said_once_for_a_card_and_in_a_block_only_beside_other_lines(client_modules):
    """Where the badge beside the rule's name says it for every line, no card repeats it. Each block keeps its frame and says it when read out."""
    lines = [line('own', ask(hi=0), who='Consultant', where='Clinic 1', lock=True), line('behind', ask(hi=6), where='Clinic 1', lock=True, idle='Covered by at most 4'),
             line('safe', ask(hi=4), where='Clinic 2', lock=True), line('free', ask(hi=5), who='Resident', where='Clinic 2', lock=False)]
    got = run(client_modules, """console.log(JSON.stringify([true,false].map(some=>{
  const pic=P.rulePicture(P.pictureOf(payload,[0,1,2,3,4,5,6]),{open(){},pointed:null,all:true,showAll(){},...(some?{lock:()=>{const x=document.createElement('i');x.className='the-lock';return x;}}:{})});
  return {cards:[...pic.querySelectorAll('.pic-card')].map(c=>c.querySelectorAll('.the-lock').length),
    blocks:Object.fromEntries([...pic.querySelectorAll('.pic-block')].map(b=>[b.getAttribute('data-line'),[b.classList.contains('is-lock'),b.classList.contains('is-safe'),b.querySelectorAll('svg').length,b.getAttribute('aria-label').includes('safety, always mandatory')]]))};})));""", lines)
    mixed, every = got
    assert mixed['cards'] == [1, 0]
    assert mixed['blocks'] == {'own': [False, True, 0, True], 'behind': [False, True, 1, True], 'safe': [True, False, 1, True], 'free': [False, False, 0, False]}
    assert every['cards'] == [0, 0]
    assert every['blocks'] == {**mixed['blocks'], 'safe': [False, True, 0, True]}
