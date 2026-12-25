"""What the Rules pages show is what the rule does. Generated: every field and operator a line's who and where may hold,
alone, in pairs and in groups, is worded by the real client, read back by a small reader of those words, and compared with
the domain evaluator over a made-up population; every catalogue rule's own, inherited and overridden numbers are compared
with the domain resolver, in the sentence, the row's chips, the lock and the approver's before and after."""
import itertools
import json
import re

import pytest

from apps.api.services.rule_catalogue import _safety_reason
from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2, slot_for_number
from packages.domain.conditions import evaluate
from packages.domain.rule_lines import inherited

from .test_client_rule_line_note import _run_node
from .test_client_rule_statements import CASES, SCRIPT

# Two values of every field, with a name no other value has.
KIND = {'person_ids': 'people', 'category_ids': 'categories', 'programme_ids': 'programmes', 'capability_ids': 'capabilities', 'rotation_type_ids': 'rotation_types',
        'cohort_ids': 'cohorts', 'tags': 'tags', 'eligible_service_ids': 'services', 'usual_assignee_ids': 'people', 'service_ids': 'services', 'location_ids': 'locations',
        'assignment_type_ids': 'assignment_types', 'date_set_ids': 'date_sets'}
VALUES = {field: [f'{kind}-a', f'{kind}-b'] for field, kind in KIND.items()}
NAMES = {kind: {f'{kind}-{x}': f'{kind.replace("_", " ").title()} {x.upper()}' for x in 'abc'} for kind in sorted(set(KIND.values()))}
VALUE = {name.lower(): ident for group in NAMES.values() for ident, name in group.items()}
WHO, WHERE = [sorted(fields & set(KIND)) for fields in (s.LEAD_FIELDS, s.SESSION_SCOPE_FIELDS)]


def draw(client_modules, body, cases, **payload):
    """The client's answer for every case, asked in parts a command line can carry."""
    parts, size = [[]], 0
    for case in cases:
        size += len(json.dumps(case))
        if size > 20_000:
            parts.append([])
            size = len(json.dumps(case))
        parts[-1].append(case)
    return [x for part in parts for x in _run_node(client_modules, SCRIPT + body, {'names': NAMES, 'cases': part, **payload})]


def leaves(field):
    """Every way a line can hold this field: each operator of the contract, on one value and on two, listed or as a value.
    `is_not` with listed values is refused at the door, but the evaluator reads it, so the page must too."""
    a, b = VALUES[field]
    operators = s.condition_field_definition(field)['operators']
    out = [{'field': field, 'op': op, 'values': v} for op in ('any', 'all', 'none', 'is_not') if op in operators for v in ([a], [a, b])]
    out += [{'field': field, 'op': op, 'values': [], 'value': {'kind': 'absolute', 'value': v}} for op in ('is', 'is_not') if op in operators for v in (a, [a, b])]
    return out + [{'field': field, 'op': op, 'values': []} for op in ('empty', 'not_empty') if op in operators]


def trees(fields):
    for field in fields:
        for leaf in leaves(field):
            yield {'match': 'all', 'conditions': [leaf]}
    # Pairs and a group beside a line, either way round: leaving out and taking in must not run together.
    first, second, third = fields[:3]
    few = [[x for x in leaves(f) if x.get('value') is None and x['values'] or x['op'] == 'empty'] for f in (first, second, third)]
    for match, x, y in itertools.product(('all', 'any'), few[0], few[1]):
        yield {'match': match, 'conditions': [x, y]}
        yield {'match': match, 'conditions': [y, x]}
    for outer, inner, x, y, z in itertools.product(('all', 'any'), ('all', 'any'), few[0][:6:2], few[1][:6:2], few[2][:6:2]):
        yield {'match': outer, 'conditions': [{'match': inner, 'conditions': [x, y]}, z]}
        yield {'match': outer, 'conditions': [z, {'match': inner, 'conditions': [x, y]}]}


def split(text, by):
    """`text` cut at `by` outside brackets."""
    parts, depth, at, i = [], 0, 0, 0
    while i < len(text):
        depth += (text[i] == '(') - (text[i] == ')')
        if not depth and text.startswith(by, i):
            parts.append(text[at:i])
            i += len(by)
            at = i
            continue
        i += 1
    return [*parts, text[at:]]


def read(words):
    """The words as a coordinator reads them: a test of what each field holds."""
    words = re.sub(r'^(Everyone|Every session) (?=except )', '', words)
    words = re.sub(r'^(Everyone|Every session) (where|on|with|when|at) ', '', words)
    if words in ('Everyone', 'Every session'):
        return lambda held: True
    for by, of in ((' or ', any), (' · ', all)):
        if len(parts := split(words, by)) > 1:
            tests = [read(p) for p in parts]
            return lambda held: of(t(held) for t in tests)
    if words.startswith('(') and words.endswith(')'):
        return read(words[1:-1])
    if m := re.match(r'(?:except|not) \(?(.*?)\)?$', words):
        inner = read(m[1])
        return lambda held: not inner(held)
    if m := re.match(r'(.+?) is (not )?empty$', words):
        field = next(f for f in KIND if label(f) == m[1].lower())
        return lambda held: bool(held.get(field)) if m[2] else not held.get(field)
    if m := re.match(r'.+? is (not )?(?:any of )?(.*)$', words):
        inner = read(m[2])
        return (lambda held: not inner(held)) if m[1] else inner
    words = re.sub(r'^(usual assignee|on) ', '', words)
    together, names = (all, words.split(' + ')) if ' + ' in words else (any, re.split(r', | and ', words))
    wanted = [VALUE[re.sub(r'^(can work at |usual assignee )', '', n.strip().lower()).lstrip('#')] for n in names]
    return lambda held: together(any(v in have for have in held.values()) for v in wanted)


def label(field):
    return s.condition_field_definition(field)['label'].lower()


def population(tree):
    """Every combination of what the tree's fields may hold."""
    fields = sorted({leaf['field'] for leaf in flat(tree)})
    options = [[set(c) for n in range(3) for c in itertools.combinations(VALUES[f], n)] for f in fields]
    return [dict(zip(fields, held)) for held in itertools.product(*options)]


def flat(tree):
    return [x for c in tree['conditions'] for x in (flat(c) if 'conditions' in c else [c])]


@pytest.mark.parametrize(('side', 'fields', 'entry'), [('who', WHO, 'days_in_a_row'), ('where', WHERE, 'people_per_session')])
def test_a_condition_reads_as_what_it_matches(client_modules, side, fields, entry):
    cases = list(trees(fields))
    drawn = draw(client_modules, r"""
const e=entry(payload.entry),n={value:4,level:'mandatory'};
console.log(JSON.stringify(payload.cases.map(t=>{const line=full({numbers:{max:n},[payload.side]:t}),st=ruleCatalogue.lineStatement(ctx,e,line,names),text=ruleCatalogue.statementText(st,line,names);
  const pills=ruleCatalogue.pills(ctx,t,names,'Everyone',undefined,'Who',99);
  return [text.split(': ')[0],clientDom.el('p',{},...ruleCatalogue.statementNodes(st,line,names)).textContent===text,pills.textContent];})));""",
                 cases, side=side, entry=entry)
    wrong = []
    for tree, (words, same, pills) in zip(cases, drawn):
        meant, held = read(words), population(tree)
        wrong += [f'{words!r} for {json.dumps(tree)}: read {meant(p)}, applies {evaluate(tree, lambda f, p=p: p.get(f, set()))} to {p}'
                  for p in held if meant(p) != evaluate(tree, lambda f, p=p: p.get(f, set()))][:1]
        assert same, words
        if len(tree['conditions']) == 1 and tree['conditions'][0]['op'] in {'none', 'is_not'}:
            assert re.search(r'\bnot\b|\bexcept\b', pills), (pills, tree)
    assert not wrong, '\n'.join([f'{len(wrong)} of {len(cases)} read as something else', *wrong[:12]])


def test_every_date_operator_reads_apart(client_modules):
    day = '2027-01-04'
    ops = [op for op in s.condition_field_definition('date')['operators'] if op != 'within']
    cases = [{'match': 'all', 'conditions': [{'field': 'date', 'op': op, 'values': [], **({} if 'empty' in op else {'value': [day, '2027-01-10'] if op == 'between' else day})}]} for op in ops]
    words = _run_node(client_modules, SCRIPT + "console.log(JSON.stringify(payload.cases.map(t=>ruleCatalogue.treeText(t,names,''))));", {'names': NAMES, 'cases': cases})
    assert len(set(words)) == len(ops), dict(zip(ops, words))
    assert all('4 Jan 2027' in w for op, w in zip(ops, words) if 'empty' not in op)


# ---- numbers ----
NUMBER = {'min': 37, 'target': 41, 'max': 53, 'priority': 61, 'session_priority': 67, 'lead_priority': 71}
OWN = {'min': 38, 'target': 42, 'max': 54, 'priority': 62, 'session_priority': 68, 'lead_priority': 72}
RANK = {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['categories-a']}]}
BASE = {'where': None, 'weekdays': list(range(7)), 'start_time': '00:00', 'end_time': '24:00', 'starts_on': None, 'ends_on': None, 'note': '', 'source_bindings': {}}


def policies():
    """Every rule of the catalogue as a line for everyone and one for a rank: each number of the first, with the second
    setting another, the same, or none of it, so that it inherits, overrides or takes it away."""
    for entry in RULE_CATALOGUE_V2:
        keys = list(entry['numbers'])
        for sample, *_ in CASES[entry['id']]:
            shape = {k: v for k, v in sample.items() if k in {'measure', 'period'}}
            settings = sample.get('settings') or {}
            for broad, own in itertools.product(keys, keys):
                for told in ('other', 'both', 'none'):
                    def number(k, value, level=None):
                        slot = slot_for_number(entry, k, {'settings': {}}, {'settings': settings}, [k])
                        return {'value': None if k == 'apply' else value, 'level': level or ('medium' if slot['advisory'] or 'mandatory' not in entry['levels'] else 'mandatory')}
                    if told != 'other' and own != broad or told == 'other' and own == broad or told == 'none' and broad == 'apply':
                        continue
                    second = {own: number(own, None if told == 'none' else OWN.get(own))}
                    lines = [{**BASE, **shape, 'id': 'broad', 'who': None, 'numbers': {broad: number(broad, NUMBER.get(broad))}, 'settings': settings},
                             {**BASE, **shape, 'id': 'rank', 'who': RANK, 'numbers': second, 'settings': settings}]
                    yield entry, {'id': 'p1', 'revision': 1, 'name': entry['name'], 'starts_on': None, 'ends_on': None, 'definition': {
                        'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'catalogue', 'id': entry['id'], 'catalogue_version': 2, 'on': True, 'lines': lines, 'settings': {}}}}


def effective(entry, policy):
    """Per line, each number that binds it (its own, else the one the domain resolver gives it) with whether it must hold
    and whether it is a safety kind's."""
    lines, taken = {x['id']: x for x in policy['definition']['rule']['lines']}, inherited(policy)
    out = {}
    for ident, line in lines.items():
        held = {k: (v, line) for k, v in line['numbers'].items() if k == 'apply' or v['value'] is not None}
        held |= {k: (v, lines[v['from']]) for k, v in taken.get(ident, {}).items()}
        out[ident] = {k: {'value': v['value'], 'must': v['level'] == 'mandatory',
                          'safety': bool(_safety_reason(slot_for_number(entry, k, {'settings': {}}, source, list(source['numbers']))))} for k, (v, source) in held.items()}
    return taken, out


@pytest.fixture(scope='module')
def shown(client_modules):
    cases = [(entry, policy, *effective(entry, policy)) for entry, policy in policies()]
    assert {entry['id'] for entry, *_ in cases} == {e['id'] for e in RULE_CATALOGUE_V2} and any(taken for _, _, taken, _ in cases)
    slots = {entry['id']: {k: [{**slot, 'mandatory_reason': reason} if (reason := _safety_reason(slot)) else slot for slot in xs] for k, xs in entry['numbers'].items()}
             for entry in RULE_CATALOGUE_V2}
    drawn = draw(client_modules, f"const G=await import({json.dumps((client_modules / 'rule_glance.js').as_uri())}).catch(()=>null);" + r"""
globalThis.NodeFilter??={SHOW_TEXT:4};document.createTreeWalker??=()=>({nextNode:()=>null});
console.log(JSON.stringify(payload.cases.map(([id,lines,taken])=>{
  const e={...entry(id),numbers:payload.slots[id],inherited:taken,reach:{},rule:{id:'p1',status:'active',definition:{rule:{kind:'catalogue',id,lines,settings:{}}}}};
  const says=lines.map(l=>{const st=ruleCatalogue.lineStatement(ctx,e,l,names,{},taken[l.id]);return {text:ruleCatalogue.statementText(st,l,names),facts:st.facts.map(f=>f.join(' ')).join(' '),levels:st.levels};});
  const glance=G&&G.glanceOf(lines.map((l,i)=>G.glanceLine(ruleCatalogue,e,l,ruleCatalogue.lineStatement(ctx,e,l,names,{},taken[l.id]),ruleCatalogue.lineStatement(ctx,e,G.plainLine(l),names),names,{})));
  const change=lines.map(l=>({kind:'changed',line:{...l,note:'new'},was:l})),proposal={...e,proposed:{inherited:taken,definition:e.rule.definition}};
  return {says,lock:ruleCatalogue.safetyMark(e,lines,taken).attrs['aria-label'].split('. ')[0],locked:lines.map(l=>ruleCatalogue.lockedLine(e,l,taken[l.id])),
    glance:glance&&{main:glance.main&&glance.main.text,lines:glance.mainLines.map(x=>x.line.id),chips:glance.chips.map(c=>[c.label,c.text,c.pref,c.lines.map(x=>x.line.id)]),rest:G.untold(G.stepsOf(glance),2,lines.length)},
    approval:ruleCatalogue.beforeAfter?change.map(c=>ruleCatalogue.beforeAfter(ctx,proposal,[c],names,{},{}).textContent):null};})));""",
                 [[entry['id'], policy['definition']['rule']['lines'], taken] for entry, policy, taken, _ in cases], slots=slots)
    return list(zip(cases, drawn))


# ---- strength in words ----
SOME = {(True,): 'must hold', (False,): 'only preferred', (False, True): 'some must hold, some only preferred'}


def in_words(numbers):
    return SOME[tuple(sorted({v['must'] for v in numbers}))]


def strength_policies():
    """Every rule and number as seven lines: one for everyone (with a second number of another strength where the rule has
    one), a group's told three times, a group with a place and a day, three groups at once, and other groups, each number
    as strong and as weak as the rule allows, turn about."""
    def who(*names):
        return {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [f'categories-{x}' for x in names]}]}
    ent = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['services-a']}]}
    for entry in RULE_CATALOGUE_V2:
        sample, *_ = CASES[entry['id']][0]
        shape, settings = {k: v for k, v in sample.items() if k in {'measure', 'period'}}, sample.get('settings') or {}
        for key, first in itertools.product(entry['numbers'], (0, 1)):
            def number(k, value, turn):
                slot = slot_for_number(entry, k, {'settings': {}}, {'settings': settings}, [k])
                weak = [x for x in entry['levels'] if x not in {'mandatory', 'off'}] if not _safety_reason(slot) else []
                strong = ['mandatory'] if 'mandatory' in entry['levels'] and not slot['advisory'] else []
                able = strong + weak[:1] if (turn + first) % 2 else weak[:1] + strong
                return {'value': None if k == 'apply' else value, 'level': able[0]}
            other = next((k for k in entry['numbers'] if k not in {key, 'apply'}), None) if key != 'apply' else None
            groups = [(None, None, range(7)), (who('a'), None, range(7)), (who('a'), None, range(7)), (who('a'), None, range(7)),
                      (who('b'), ent, [0]), (who('a', 'b', 'c'), None, range(7)), (who('c'), None, range(7))]
            lines = [{**BASE, **shape, 'id': f'l{i}', 'who': a, 'where': b, 'weekdays': list(days), 'settings': settings,
                      'numbers': {key: number(key, 5 if a == who('a') else 20 + i, int(i > 2)), **({other: number(other, 30, 1)} if other and not i else {})}}
                     for i, (a, b, days) in enumerate(groups)]
            yield entry, {'id': 'p1', 'revision': 1, 'name': entry['name'], 'starts_on': None, 'ends_on': None, 'definition': {
                'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'catalogue', 'id': entry['id'], 'catalogue_version': 2, 'on': True, 'lines': lines, 'settings': {}}}}


def test_a_chips_tip_and_a_rows_name_say_what_must_hold(client_modules):
    """A filled or outlined step never says it alone: each sentence is followed by its strength, the lines only counted by
    theirs, and the name says that opening the row reads every line."""
    cases = [(entry, policy, *effective(entry, policy)) for entry, policy in strength_policies()]
    drawn = draw(client_modules, f"const G=await import({json.dumps((client_modules / 'rule_glance.js').as_uri())});" + r"""
const tips=n=>[...(n.getAttribute?.('data-tip')?[n.getAttribute('data-tip')]:[]),...[...(n.children||[])].flatMap(tips)];
console.log(JSON.stringify(payload.cases.map(([id,lines,taken])=>{
  const e={...entry(id),inherited:taken,reach:{},rule:{id:'p1',status:'active',definition:{rule:{kind:'catalogue',id,lines,settings:{}}}}};
  const g=G.glanceOf(lines.map(l=>G.glanceLine(ruleCatalogue,e,l,ruleCatalogue.lineStatement(ctx,e,l,names,{},taken[l.id]),ruleCatalogue.lineStatement(ctx,e,G.plainLine(l),names),names,{})));
  const nodes=G.glanceNodes(ruleCatalogue,g,lines.length);
  return {told:G.stepsOf(g).slice(0,G.STEPS_SHOWN[0]).map(x=>x.lines).map(xs=>xs.map(x=>[x.line.id,x.says])),tips:nodes.flatMap(tips),prefer:G.stepsOf(g).slice(0,G.STEPS_SHOWN[0]).map(x=>!!x.pref),row:nodes.map(n=>n.textContent).join(''),
    order:[...new Set([...g.mainLines,...g.chips.flatMap(c=>c.lines),...g.lines])].map(x=>[x.line.id,x.says]),closed:G.glanceSays(g,lines.length),open:G.glanceSays(g,lines.length,true)};})));""",
                 [[entry['id'], policy['definition']['rule']['lines'], taken] for entry, policy, taken, _ in cases])
    seen = set()
    for (entry, policy, _, truth), got in zip(cases, drawn):
        def said(lines):
            return [f'{text} ({in_words(truth[ident].values())})' for ident, text in lines]

        def beyond(lines):
            return f"{len(lines)} more line{'s' * (len(lines) != 1)} ({in_words([v for ident, _ in lines for v in truth[ident].values()])})"
        assert len(got['told']) == len(got['tips']), (entry['id'], got)
        for lines, tip in zip(got['told'], got['tips']):
            assert tip.split('\n') == [*said(lines[:3]), *([f'{beyond(lines[3:])}: open the row to read {"it" if len(lines) == 4 else "them"}'] if lines[3:] else [])]
            seen.add((len(lines), *sorted({in_words(truth[ident].values()) for ident, _ in lines})))
        assert got['open'] == '. '.join([*said(got['order'][:3]), beyond(got['order'][3:])]), entry['id']
        assert got['closed'] == got['open'] + f". Open to read all {len(policy['definition']['rule']['lines'])}"
        assert 'hold' not in got['row'] and ('prefer' in got['row']) == any(got['prefer'])  # the row says it of a preference alone
    # The cases reached chips of several lines, both strengths, and a number whose line also asks the other strength.
    assert {(2, 'must hold'), (1, 'only preferred'), (1, 'some must hold, some only preferred')} <= seen, seen


def digits(text):
    return {int(x) for x in re.findall(r'\b\d+\b', text)}


ALL = {*NUMBER.values(), *OWN.values()}


def test_a_line_says_every_number_that_binds_it_and_no_other(shown):
    wrong = []
    for (entry, policy, taken, truth), got in shown:
        for line, said in zip(policy['definition']['rule']['lines'], got['says']):
            binds = {v['value'] for v in truth[line['id']].values() if v['value'] is not None}
            if digits(said['text']) & ALL != binds or binds and 'no number yet' in said['text']:
                wrong.append((entry['id'], line['id'], said['text'], sorted(binds)))
            # A number of the broader line says where it is from.
            if any('from the broader line' not in said['facts'] for _ in taken.get(line['id'], {})):
                wrong.append((entry['id'], line['id'], 'does not say it is from the broader line', said['facts']))
            levels = {x['key']: x['level'] == 'mandatory' for x in said['levels']}
            wrong += [(entry['id'], line['id'], k, 'strength', levels.get(k), v['must']) for k, v in truth[line['id']].items() if levels.get(k) != v['must']]
    assert not wrong, '\n'.join(map(str, [len(wrong), *wrong[:12]]))


def test_the_lock_counts_every_line_a_safety_number_binds(shown):
    wrong = []
    for (entry, policy, _, truth), got in shown:
        lines = policy['definition']['rule']['lines']
        # A line that takes a safety number away sets one all the same: it stays a safety line.
        own = [any(v['value'] is None and k != 'apply' and _safety_reason(slot_for_number(entry, k, {'settings': {}}, x, list(x['numbers']))) for k, v in x['numbers'].items()) for x in lines]
        locked = [any(v['safety'] for v in truth[x['id']].values()) or gone for x, gone in zip(lines, own)]
        n = sum(locked)
        words = 'Safety · always mandatory' if n == len(lines) else f'Safety · {n} of {len(lines)} lines locked' if n else 'Safety · preferences only'
        if got['locked'] != locked or got['lock'] != words:
            wrong.append((entry['id'], [list(x['numbers']) for x in lines], got['locked'], locked, got['lock']))
    assert not wrong, '\n'.join(map(str, [len(wrong), *wrong[:12]]))


def test_a_row_shows_only_what_a_line_says_in_full(shown):
    """The limit and each chip stand for lines bound by exactly that one number; every other line is counted."""
    for (entry, policy, _, truth), got in shown:
        glance, told = got['glance'], set()
        for text, idents in [(glance['main'], glance['lines']), *((c[1], c[3]) for c in glance['chips'])]:
            for ident in idents:
                numbers = list(truth[ident].values())
                assert len(numbers) == 1 and str(numbers[0]['value']) in text, (entry['id'], text, numbers)
                told.add(ident)
        assert all(c[2] is (not next(iter(truth[c[3][0]].values()))['must']) for c in glance['chips'])
        assert len(told) + glance['rest'] == len(policy['definition']['rule']['lines'])
        assert 'rank' not in glance['lines']  # one group's number is never everyone's


def test_the_approver_sees_every_number_that_binds_a_changed_line(shown):
    wrong = []
    for (entry, policy, _, truth), got in shown:
        for line, text in zip(policy['definition']['rule']['lines'], got['approval']):
            binds = {v['value'] for v in truth[line['id']].values() if v['value'] is not None}
            if not binds <= digits(text) or binds and 'no number yet' in text:
                wrong.append((entry['id'], line['id'], text, sorted(binds)))
    assert not wrong, '\n'.join(map(str, [len(wrong), *wrong[:12]]))
