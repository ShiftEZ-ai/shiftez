"""The card "Which wins?" as it is drawn (wb_rules_lines.ruleLines): when "This number wins" is offered at all, and when
the card says that a mandatory number counts."""
import json
import re
import subprocess

import pytest

from .test_client_rules_checkbox_reason import PREAMBLE

RANK, TAG, SKILL = ({'field': field, 'op': 'any', 'values': [field]} for field in ('category_ids', 'tags', 'capability_ids'))
SAYS = 'The mandatory number always counts.'

CARD = r"""
const at = name => new URL(name, BASE).href;
const L = await import(at('wb_rules_lines.js')), M = await import(at('wb_rules_model.js')), G = {...await import(at('generated.js')), ...await import(at('generated_tables.js'))};
globalThis.CSS ??= {escape: s => s}; globalThis.getSelection ??= () => null;
/** An entry of each sort, and the number that is a safety number in it (or, without one, its first). */
const safe = (e, k) => (e.numbers[k] || []).some(slot => G.NEVER_OVERRIDDEN.includes(slot.kind));
const pick = {plain: e => e.id === 'workload_limit', order: e => e.id === 'allocation_order', safety: e => e.safety && !e.mixed_safety, mixed: e => e.mixed_safety};
function card(c) {
  const base = G.RULE_CATALOGUE_V2.find(pick[c.entry]), keys = Object.keys(base.numbers).filter(k => k !== 'apply');
  const key = c.entry === 'plain' ? 'max' : keys.find(k => safe(base, k)) || keys[0];
  if (!key) throw new Error('no such number in ' + base.id);
  const lines = c.lines.map((l, n) => ({id: 'l' + n, who: {match: l.match || 'all', conditions: l.who}, numbers: {[key]: l.number}}));
  const entry = {...base, rule: {id: 'rule', revision: 1, definition: {rule: {on: true, lines, settings: {}}}}, proposed: null}, draft = {on: true, lines, settings: {}, balance: true};
  let unsettled = c.unsettled || '';
  const issues = [{id: 'both', kind: 'both', rule_id: 'rule', catalogue_id: base.id, lines: [], line_ids: ['l0', 'l1'], people: 1, facts: {}, fixes: [], fingerprint: '', acknowledged: null}];
  const names = {label: (_, v) => String(v), tag: () => undefined}, marks = {stamp: x => x, mark: x => x, numbers: x => x};
  const list = {data: {attention: []}, issues: () => issues, conflicts: () => [], changes: () => 0, canEdit: true, kindOf: () => ({label: 'Both apply'}), what: () => '', choices: () => [], acknowledge() {}, names};
  const show = {reach: false, when: false, strength: false, replaces: false, note: false, question: false, where: false};
  const desk = {view: () => ({show}), list: () => list, matched: () => null, order: () => null, asked: () => null, open() {}, current: () => base.id, findings: () => M.sameIssues(issues, id => lines.find(l => l.id === id))};
  const r = {ctx: {catalogues: {}, me: {roles: [], department: {}, identity_id: 'x'}}, entry, draft, rows: lines.map((line, n) => ({entry, line, n})), day: '2026-10-14', editable: true, names, marks,
    proposed: () => false, changedLine: () => false, reach: () => 1, inherited: () => undefined, applied: () => undefined, replaces: () => undefined, checked: () => false, unsettled: () => unsettled,
    issues: () => [], pointed: () => null, check: () => '', open() {}, decide() {}, openTag() {}, edit(change) { change(draft); }, add() {}, start() {}, affected: () => false};
  const view = L.ruleLines(desk, r, () => null);
  view.refresh();
  const shown = view.root.querySelectorAll('.wr-settle')[0];
  if (c.meanwhile) {  // drawn, then the lines or their check move on before the press
    const button = shown.querySelectorAll('button').find(b => (b.getAttribute('aria-label') || '').startsWith('This number wins: line 2: '));
    if (!button) throw new Error('the card does not offer the button');
    if (c.meanwhile === 'an edit is being checked') unsettled = 'Being checked';
    if (c.meanwhile === 'the winner is now a wish') lines[1].numbers[key].level = 'low';
    button.click();
    return {out: draft.lines.map(l => l.who.conditions.filter(x => x.op === 'none').length)};
  }
  return {numbers: view.root.querySelectorAll('.wr-num').map(b => [b.textContent, b.getAttribute('aria-label')]), wins: shown.querySelectorAll('button').map(b => b.getAttribute('aria-label') || '').filter(x => x.startsWith('This number wins')).map(x => Number(/\d+/.exec(x)[0])),
    says: shown.textContent.includes('The mandatory number always counts.'), strengths: shown.querySelectorAll('.wr-pickside').map(p => p.querySelectorAll('.rc-level').map(b => b.dataset.level).join()), waits: ['Being checked', 'Not checked'].find(x => shown.textContent.includes(x)) || ''};
}
console.log(JSON.stringify(CASES.map(card)));process.exit(0);
"""


def cards(client_modules, cases):
    script = PREAMBLE + f'const BASE = {json.dumps(client_modules.as_uri() + "/")}, CASES = {json.dumps(cases)};\n' + CARD
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def of(value, level='mandatory', who=(RANK,), **more):
    return {'who': list(who), 'number': {'value': value, 'level': level}, **more}


@pytest.mark.parametrize('case,wins', [
    ({'entry': 'plain', 'lines': [of(4), of(5, who=[TAG])]}, [1, 2]),
    # People joined by "any of": leaving some out would need another line, so that line cannot lose.
    ({'entry': 'plain', 'lines': [of(4, who=[RANK, SKILL], match='any'), of(5, who=[TAG])]}, []),
    ({'entry': 'plain', 'lines': [of(4, who=[RANK, SKILL]), of(5, who=[TAG])]}, [2]),  # its two conditions cannot be left out of the other
    ({'entry': 'safety', 'lines': [of(1), of(2, who=[TAG])]}, []),
    ({'entry': 'mixed', 'lines': [of(1), of(2, who=[TAG])]}, []),
    ({'entry': 'plain', 'unsettled': 'Being checked', 'lines': [of(4), of(5, who=[TAG])]}, []),
    ({'entry': 'plain', 'unsettled': 'Not checked', 'lines': [of(4), of(5, who=[TAG])]}, []),
], ids=['two musts', 'joined by any', 'two conditions', 'a safety rule', 'a safety number', 'being checked', 'not checked'])
def test_a_number_can_win_only_where_its_people_can_be_left_out_safely(client_modules, case, wins):
    card = cards(client_modules, [case])[0]
    assert card['wins'] == wins and card['waits'] == case.get('unsettled', '')


@pytest.mark.parametrize('first,second,says', [
    ('mandatory', 'high', True), ('mandatory', None, True), ('mandatory', 'mandatory', False), ('high', 'low', False),
    ('high', None, False), (None, None, False), ('urgent', 'high', False),
])
def test_the_card_speaks_of_a_mandatory_number_only_where_a_line_is_mandatory(client_modules, first, second, says):
    """A strength left to a broader line may turn out to be a wish: the card then says nothing of a must."""
    lines = [of(4, first), of(5, second, who=[TAG])]
    assert [card['says'] for card in cards(client_modules, [{'entry': 'order', 'lines': lines}, {'entry': 'order', 'lines': lines[::-1]}])] == [says, says], SAYS


@pytest.mark.parametrize('meanwhile,out', [('nothing', [1, 0]), ('an edit is being checked', [0, 0]), ('the winner is now a wish', [0, 0])])
def test_a_press_looks_again_at_the_lines_as_they_now_stand(client_modules, meanwhile, out):
    """The button was drawn a moment ago. Pressed now, it leaves nobody out while an edit is being checked, nor for a line
    that no longer says everything the other one says."""
    assert cards(client_modules, [{'entry': 'plain', 'lines': [of(4), of(5, who=[TAG])], 'meanwhile': meanwhile}]) == [{'out': out}]


@pytest.mark.parametrize('first,second,strengths', [
    (of(4, 'high'), of(5, 'mandatory', who=[TAG]), ['advisory', 'mandatory', 'advisory']),
    (of(4), of(5, who=[TAG]), ['mandatory', 'mandatory', 'mandatory']),
    (of(5, 'high'), of(5, 'mandatory', who=[TAG]), ['advisory', 'mandatory', 'mandatory']),
], ids=['a stricter wish beside a must', 'two musts', 'the same number twice'])
def test_every_number_on_the_card_says_how_strong_it_is(client_modules, first, second, strengths):
    """Line 1, line 2, and "Keep both, stricter counts": a 4 that is only wished for never reads like the mandatory number."""
    assert cards(client_modules, [{'entry': 'plain', 'lines': [first, second]}])[0]['strengths'] == strengths


@pytest.mark.parametrize('entry', ['plain', 'order', 'safety', 'mixed'])
def test_the_name_of_a_number_holds_the_words_shown_on_it(client_modules, entry):
    """What a person reads on the button is what they say to press it (WCAG 2.5.3): the same words, side by side."""
    numbers = cards(client_modules, [{'entry': entry, 'lines': [of(4), of(5, who=[TAG])]}])[0]['numbers']
    assert len(numbers) >= 4, numbers  # each line on its own, and on the card "Which wins?"
    for shown, name in numbers:
        words, said = (re.findall(r'\w+', x) for x in (shown, name))
        assert words and any(said[i:i + len(words)] == words for i in range(len(said))), (shown, name)
