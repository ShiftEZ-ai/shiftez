"""Dated narrower lines that replace a broader line only for a time (#4628).

A line is offered for removal or described as "applies to no one" ONLY when it can never hold,
for nobody and on no date. Otherwise Needs attention, overlap notes, list counts, and proposal
review all agree that the line is only temporarily replaced and name the day it holds again."""
import json
import subprocess
from datetime import date, timedelta

import pytest

from apps.api.services.rule_catalogue import _line_overlaps
from packages.domain.rule_lines import attention, shadowed_lines
from packages.domain.rule_no_effect import without_effect
from tests.test_rule_catalogue_api import approve, propose

TODAY = date(2026, 3, 1)
APRIL_1 = '2026-04-01'
APRIL_5 = '2026-04-05'
MAY_1 = '2026-05-01'
JUNE_1 = '2026-06-01'
MARCH_20 = '2026-03-20'


def _who(field, values):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': values}]}


def _workload_line(lid, value, *, level='mandatory', who=None, starts_on=None, ends_on=None, numbers=None, calendar_entry_id=None):
    return {
        'id': lid,
        'who': who,
        'where': None,
        'starts_on': starts_on,
        'ends_on': ends_on,
        'numbers': numbers if numbers is not None else {'max': {'value': value, 'level': level}},
        'measure': 'duties',
        'period': {'kind': 'calendar_week'},
        **({'calendar_entry_id': calendar_entry_id} if calendar_entry_id is not None else {}),
    }


def _policy(lines, *, starts_on='2026-01-01', ends_on=None):
    return {
        'id': 'p-workload',
        'department_id': 'd1',
        'name': 'Workload limit',
        'kind': 'catalogue',
        'status': 'active',
        'active': True,
        'starts_on': starts_on,
        'ends_on': ends_on,
        'definition': {
            'rule': {
                'kind': 'catalogue',
                'id': 'workload_limit',
                'catalogue_version': 2,
                'on': True,
                'settings': {},
                'lines': lines,
            }
        },
    }


# ---- Domain unit tests ----

@pytest.mark.unit
@pytest.mark.parametrize('strength', ['mandatory', 'medium'], ids=['mandatory', 'advisory'])
def test_4628_dated_replacement_is_not_shadowed_and_never_offered_for_removal(strength):
    """Exact #4628 scenario: Everyone <= 3 (no end) + Ranks A & B <= 5 (until 31 March).
    Until 31 March line 1 holds for nobody today, and from 1 April it is the only limit."""
    l1 = _workload_line('l1', 3, level=strength)
    l2 = _workload_line('l2', 5, level=strength, who=_who('category_ids', ['rankA', 'rankB']), ends_on=APRIL_1)
    policy = _policy([l1, l2])
    would = {'l1': {'p1', 'p2'}, 'l2': {'p1', 'p2'}}

    found = shadowed_lines(policy, would, TODAY)
    assert found == {0: {'winners': [1], 'numbers': ['max'], 'permanent': False, 'holds_again_from': APRIL_1}}
    assert [x for x in attention([policy], would, TODAY) if x['kind'] == 'shadowed'] == []
    assert not any(f['kind'] == 'remove' and f.get('line_id') == 'l1' for x in attention([policy], would, TODAY) for f in x['fixes'])
    assert _line_overlaps(policy, would, shadowed=found)['l1'] == [{'line_id': 'l2', 'people': 2, 'winner': 'l2', 'holds_again_from': APRIL_1}]
    # Even when the dated replacement is tighter, without_effect never flags the longer-lived line.
    tighter = _policy([l1, _workload_line('l2', 2, level=strength, who=_who('category_ids', ['rankA', 'rankB']), ends_on=APRIL_1)])
    assert without_effect(tighter, would) == {}


@pytest.mark.unit
def test_dated_broader_line_outlasting_replacement_holds_again():
    l1 = _workload_line('l1', 3, ends_on=JUNE_1)
    l2 = _workload_line('l2', 5, who=_who('category_ids', ['rankA', 'rankB']), ends_on=APRIL_1)
    policy = _policy([l1, l2])
    would = {'l1': {'p1', 'p2'}, 'l2': {'p1', 'p2'}}

    assert shadowed_lines(policy, would, TODAY) == {0: {'winners': [1], 'numbers': ['max'], 'permanent': False, 'holds_again_from': APRIL_1}}
    assert [x for x in attention([policy], would, TODAY) if x['kind'] == 'shadowed'] == []


@pytest.mark.unit
def test_consecutive_dated_replacements_with_gap_or_earlier_end():
    both_ranks = _who('category_ids', ['rankA', 'rankB'])
    l1 = _workload_line('l1', 3)
    l2 = _workload_line('l2', 5, who=both_ranks, ends_on=APRIL_1)

    # Gap from 1 Apr to 4 Apr before line 3 begins on 5 Apr -> holds again from 1 Apr.
    l3_gap = _workload_line('l3', 4, who=both_ranks, starts_on=APRIL_5)
    p_gap = _policy([l1, l2, l3_gap])
    would_today = {'l1': {'p1', 'p2'}, 'l2': {'p1', 'p2'}, 'l3': set()}
    assert shadowed_lines(p_gap, would_today, TODAY) == {0: {'winners': [1], 'numbers': ['max'], 'permanent': False, 'holds_again_from': APRIL_1}}
    assert [x for x in attention([p_gap], would_today, TODAY) if x['kind'] == 'shadowed'] == []

    # Contiguous same-who line 3 from 1 Apr to 30 Apr -> holds again from 1 May.
    l3_next = _workload_line('l3', 4, who=both_ranks, starts_on=APRIL_1, ends_on=MAY_1)
    p_next = _policy([l1, l2, l3_next])
    assert shadowed_lines(p_next, would_today, TODAY) == {0: {'winners': [1], 'numbers': ['max'], 'permanent': False, 'holds_again_from': MAY_1}}
    assert [x for x in attention([p_next], would_today, TODAY) if x['kind'] == 'shadowed'] == []

    # Contiguous undated same-who line 3 from 1 Apr -> not offered for removal before line 3 starts, and no false 1 Apr date.
    l3_forever = _workload_line('l3', 4, who=both_ranks, starts_on=APRIL_1)
    p_forever = _policy([l1, l2, l3_forever])
    assert shadowed_lines(p_forever, would_today, TODAY) == {0: {'winners': [1], 'numbers': ['max'], 'permanent': False, 'holds_again_from': None}}
    assert [x for x in attention([p_forever], would_today, TODAY) if x['kind'] == 'shadowed'] == []


@pytest.mark.unit
def test_partial_date_or_number_or_calendar_entry_coverage_is_never_permanent():
    # Rank A undated, Rank B until 31 March -> line 1 holds again from 1 April for Rank B.
    l1 = _workload_line('l1', 3)
    l2 = _workload_line('l2', 4, who=_who('category_ids', ['rankA']))
    l3 = _workload_line('l3', 5, who=_who('category_ids', ['rankB']), ends_on=APRIL_1)
    p_split = _policy([l1, l2, l3])
    would_split = {'l1': {'p1', 'p2'}, 'l2': {'p1'}, 'l3': {'p2'}}
    assert shadowed_lines(p_split, would_split, TODAY) == {0: {'winners': [1, 2], 'numbers': ['max'], 'permanent': False, 'holds_again_from': APRIL_1}}
    assert [x for x in attention([p_split], would_split, TODAY) if x['kind'] == 'shadowed'] == []

    # Two numbers (min and max on a monthly quota): max replaced forever, min replaced only until 31 March -> holds again from 1 April.
    both_ranks = _who('category_ids', ['rankA', 'rankB'])
    month = {'block_quota': {'metric': 'duties', 'window_alignment': 'calendar_month', 'repeat': True, 'starts_on': '2026-01-01'}}
    l1_both = {**_workload_line('l1', None, numbers={'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}}), 'settings': month}
    l2_max = {**_workload_line('l2', 5, who=both_ranks), 'settings': month}
    l3_min = {**_workload_line('l3', None, who=both_ranks, ends_on=APRIL_1, numbers={'min': {'value': 2, 'level': 'mandatory'}}), 'settings': month}
    p_nums = _policy([l1_both, l2_max, l3_min])
    would_nums = {'l1': {'p1', 'p2'}, 'l2': {'p1', 'p2'}, 'l3': {'p1', 'p2'}}
    assert shadowed_lines(p_nums, would_nums, TODAY) == {0: {'winners': [1, 2], 'numbers': ['max', 'min'], 'permanent': False, 'holds_again_from': APRIL_1}}
    assert [x for x in attention([p_nums], would_nums, TODAY) if x['kind'] == 'shadowed'] == []

    # Winner scoped to a calendar_entry_id while line 1 is not -> never permanent.
    l2_cal = _workload_line('l2', 5, who=both_ranks, calendar_entry_id='cal-1')
    p_cal = _policy([l1, l2_cal])
    would_cal = {'l1': {'p1', 'p2'}, 'l2': {'p1', 'p2'}}
    assert shadowed_lines(p_cal, would_cal, TODAY) == {0: {'winners': [1], 'numbers': ['max'], 'permanent': False, 'holds_again_from': None}}
    assert [x for x in attention([p_cal], would_cal, TODAY) if x['kind'] == 'shadowed'] == []


@pytest.mark.unit
@pytest.mark.parametrize('l1_end,l2_end', [(None, None), (APRIL_1, APRIL_1), (MARCH_20, APRIL_1), (APRIL_1, None)],
                         ids=['both_undated', 'same_end', 'broader_ends_earlier', 'broader_dated_winner_undated'])
def test_permanent_replacement_still_offers_removal(l1_end, l2_end):
    """When line 1 truly can never hold on any remaining date, Needs attention still emits shadowed + Remove line 1."""
    l1 = _workload_line('l1', 3, ends_on=l1_end)
    l2 = _workload_line('l2', 5, who=_who('category_ids', ['rankA', 'rankB']), ends_on=l2_end)
    policy = _policy([l1, l2])
    would = {'l1': {'p1', 'p2'}, 'l2': {'p1', 'p2'}}

    assert shadowed_lines(policy, would, TODAY) == {0: {'winners': [1], 'numbers': ['max'], 'permanent': True, 'holds_again_from': None}}
    [issue] = [x for x in attention([policy], would, TODAY) if x['kind'] == 'shadowed']
    assert issue['line_ids'] == ['l1'] and issue['facts'] == {'winners': ['l2'], 'numbers': ['max']}
    assert [f['kind'] for f in issue['fixes']] == ['acknowledge', 'remove']


@pytest.mark.unit
def test_blank_strength_4577_temporary_replacement_never_offers_removal():
    """#4577: a blank line that takes mandatory today and advice when a future rank line starts is never permanent."""
    l1 = _workload_line('l1', 4, level='mandatory')
    l2 = _workload_line('l2', 5, level='medium', who=_who('category_ids', ['rankA']), starts_on=APRIL_1)
    l3 = _workload_line('l3', 6, level=None, who=_who('person_ids', ['p1']))
    policy = _policy([l1, l2, l3])
    would = {'l1': {'p1'}, 'l2': set(), 'l3': {'p1'}}

    assert shadowed_lines(policy, would, TODAY) == {0: {'winners': [2], 'numbers': ['max'], 'permanent': False, 'holds_again_from': None}}
    assert [x for x in attention([policy], would, TODAY) if x['kind'] == 'shadowed'] == []


# ---- Full API integration tests across all 4 surfaces ----

def _split_ranks(h, day):
    """Put the first person in trainee_category so both seed categories are populated and cover everyone."""
    member = h.seed['people'][0]
    roster = h.get('admin', '/api/catalogues?include=memberships')['memberships']
    old_rank = next(row for row in roster if row['person_id'] == member and row['category_id'] == h.seed['category'])
    h.command('admin', 'membership.update_dates', {'ends_on': day, 'reason': 'Split ranks for #4628 fixture'},
              old_rank['id'], old_rank['revision'])
    h.command('admin', 'membership.create', {'person_id': member, 'category_id': h.seed['trainee_category'], 'starts_on': day})
    return [h.seed['category'], h.seed['trainee_category']]


def test_4628_all_four_surfaces_agree_for_dated_and_permanent_replacements(h):
    """Needs attention, overlap notes, list counts, and proposal review all agree for the exact #4628 scenario."""
    today_str = h.get('coordinator', '/api/rules/catalogue?version=2')['day']
    today = date.fromisoformat(today_str)
    end_str = str(today + timedelta(days=30))
    ranks = _split_ranks(h, today_str)
    total_people = len(h.seed['people'])

    l1 = _workload_line('11111111-1111-4111-8111-111111111111', 3)
    l2 = _workload_line('22222222-2222-4222-8222-222222222222', 5, who=_who('category_ids', ranks), ends_on=end_str)

    # 1. Check endpoint (overlap notes + list counts + relations)
    checked = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check',
                                           json={'catalogue_version': 2, 'lines': [l1, l2]}).json()
    assert checked['issues'] == [] and checked['duplicates'] == []
    assert checked['line_holds_again'] == {l1['id']: end_str}
    assert checked['reach'][l1['id']] == 0 and checked['reach'][l2['id']] == total_people
    assert len(checked['overlaps']) == 1
    assert checked['overlaps'][0]['holds_again_from'] == end_str
    assert 'holds again from' in checked['overlaps'][0]['message']
    assert checked['line_overlaps'][l1['id']][0]['holds_again_from'] == end_str
    assert checked['relations'][l2['id']]['overrides'] is True
    assert checked['relations'][l2['id']]['holds_again_from'] == end_str
    assert not any(w['kind'] == 'no_effect' for w in checked['warnings'])

    # 2. Proposal review (GET /catalogue proposed + GET /policies/{id}/review)
    proposed = propose(h, 'workload_limit', [l1, l2], catalogue_version=2)['record']
    cat_pending = h.get('coordinator', '/api/rules/catalogue?version=2')
    entry_pending = next(e for e in cat_pending['entries'] if e['id'] == 'workload_limit')
    assert entry_pending['proposed']['line_holds_again'] == {l1['id']: end_str}
    assert entry_pending['proposed']['check']['overlaps'][0]['holds_again_from'] == end_str
    review = h.get('approver', f"/api/policies/{proposed['id']}/review")
    assert review['relations'][l2['id']]['overrides'] is True
    assert review['relations'][l2['id']]['holds_again_from'] == end_str

    # 3. Activated rule: Needs attention + list counts + overlap notes
    active = approve(h, proposed)
    cat = h.get('coordinator', '/api/rules/catalogue?version=2')
    entry = next(e for e in cat['entries'] if e['id'] == 'workload_limit')
    assert [x for x in cat['attention'] if x['kind'] == 'shadowed' and x['catalogue_id'] == 'workload_limit'] == []
    assert not any(f['kind'] == 'remove' and f.get('line_id') == l1['id']
                   for x in cat['attention'] if x['catalogue_id'] == 'workload_limit' for f in x['fixes'])
    assert entry['reach'][l1['id']] == 0 and entry['reach'][l2['id']] == total_people
    assert entry['line_holds_again'] == {l1['id']: end_str}
    assert entry['line_overlaps'][l1['id']][0]['holds_again_from'] == end_str

    # 4. Proposing removal of line 1 warns in proposal review that everyone leaves the mandatory limit with nothing left.
    removal = propose(h, 'workload_limit', [l2], policy_id=active['id'], revision=active['revision'], catalogue_version=2)['record']
    removal_review = h.get('approver', f"/api/policies/{removal['id']}/review")
    assert removal_review['leavers']['complete'] is True
    [left] = removal_review['leavers']['leave']
    assert left['line_id'] == l1['id'] and left['after'] == 'nothing' and left['people'] == total_people and left['days'] == []
    h.command('coordinator', 'policy.decline', {'reason': 'Withdraw test removal'}, removal['id'], removal['revision'])

    # 5. Positive permanent case: making line 1 end on end_str restores shadowed + Remove line 1 and clears line_holds_again.
    l1_ended = {**l1, 'ends_on': end_str}
    approve(h, propose(h, 'workload_limit', [l1_ended, l2], policy_id=active['id'], revision=active['revision'], catalogue_version=2)['record'])
    cat_perm = h.get('coordinator', '/api/rules/catalogue?version=2')
    entry_perm = next(e for e in cat_perm['entries'] if e['id'] == 'workload_limit')
    [shadowed] = [x for x in cat_perm['attention'] if x['kind'] == 'shadowed' and x['catalogue_id'] == 'workload_limit']
    assert shadowed['line_ids'] == [l1['id']]
    assert any(f['kind'] == 'remove' and f.get('line_id') == l1['id'] for f in shadowed['fixes'])
    assert entry_perm['line_holds_again'] == {}


# ---- Compiled client JS rendering tests (Node, zero browser) ----

NODE_DOM_STUB = r"""
class StubNode {
  constructor(tag = '#text', value = '') {
    this.tagName = tag === '#text' ? '#text' : String(tag).toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.value = value;
    this.childNodes = [];
    this.attributes = {};
    this.dataset = {};
    this.className = '';
    this.listeners = {};
    this.style = {setProperty(){}, removeProperty(){}};
  }
  append(...nodes) {
    for (const node of nodes.flat()) {
      if (node == null || node === false) continue;
      this.childNodes.push(typeof node === 'string' || typeof node === 'number' ? new StubNode('#text', String(node)) : node);
    }
  }
  prepend(...nodes) {
    const items = nodes.flat().filter(n => n != null && n !== false)
      .map(n => typeof n === 'string' || typeof n === 'number' ? new StubNode('#text', String(n)) : n);
    this.childNodes.unshift(...items);
  }
  replaceChildren(...nodes) { this.childNodes = []; this.append(...nodes); }
  setAttribute(key, value) {
    this.attributes[key] = String(value);
    if (key === 'class') this.className = String(value);
    if (key.startsWith('data-')) this.dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(value);
  }
  getAttribute(key) { return this.attributes[key] ?? null; }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  get textContent() { return this.nodeType === 3 ? this.value : this.childNodes.map(n => n.textContent ?? '').join(''); }
  set textContent(value) { this.childNodes = [new StubNode('#text', String(value))]; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
}
globalThis.Node = StubNode;
globalThis.Element = StubNode;
globalThis.HTMLElement = StubNode;
globalThis.HTMLButtonElement = class extends StubNode {};
globalThis.HTMLAnchorElement = class extends StubNode {};
globalThis.window = globalThis;
globalThis.location = {hash: ''};
globalThis.history = {pushState(){}, replaceState(){}};
globalThis.matchMedia = () => ({matches: false, addEventListener(){}});
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.document = {
  body: new StubNode('body'),
  documentElement: new StubNode('html'),
  activeElement: null,
  createElement: tag => new StubNode(tag),
  createElementNS: (_ns, tag) => new StubNode(tag),
  createTextNode: value => new StubNode('#text', String(value)),
  addEventListener() {},
  removeEventListener() {},
  querySelector: () => null,
  querySelectorAll: () => [],
};
"""


def test_client_reach_overlap_and_relation_wording_for_dated_replacement(client_modules):
    """Compiled client modules never say 'No one' for temporarily replaced lines, and show when they hold again."""
    script = NODE_DOM_STUB + f"""
        const rc = await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
        const api = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});
        const wb = await import({json.dumps((client_modules / 'wb_rules_model.js').as_uri())});
        const entry = {{id: 'workload_limit', name: 'Workload limit', numbers: {{max: []}}, levels: ['mandatory']}};
        const lines = [
          {{id: 'l1', who: null, where: null, numbers: {{max: {{value: 3, level: 'mandatory'}}}}}},
          {{id: 'l2', who: {{match: 'all', conditions: [{{field: 'category_ids', op: 'any', values: ['Rank A', 'Rank B']}}]}},
            where: null, ends_on: '2026-04-01', numbers: {{max: {{value: 5, level: 'mandatory'}}}}}},
        ];
        const names = {{label: (_f, v) => v, tag: () => undefined}};
        const textOf = n => typeof n === 'string' ? n : n?.textContent ?? '';
        const tipOf = n => typeof n === 'object' && n ? (n.dataset?.tip || '') : '';
        const rDated = rc.reachNode(0, lines[0], '2026-03-01', '2026-04-01');
        const rUnknown = rc.reachNode(0, lines[0], '2026-03-01', null);
        const rDead = rc.reachNode(0, lines[0], '2026-03-01', undefined);
        const mDated = wb.reachMark(0, '2026-04-01');
        const mUnknown = wb.reachMark(0, null);
        const mDead = wb.reachMark(0);
        const words = rc.checkWords(entry, () => lines, names);
        const ov = {{line_id: 'l1', winner_ids: ['l2'], numbers: ['max'], people: 2, holds_again_from: '2026-04-01'}};
        const rel = api.relationText({{line_id: 'l1', line_no: 1, overrides: true, reason: null, fix: null, holds_again_from: '2026-04-01'}},
          {{subject: 'Rank A, Rank B', broader: 'Everyone ≤ 3', holdsAgain: '1 Apr 2026'}});
        console.log(JSON.stringify({{
          rDated: [textOf(rDated), tipOf(rDated)],
          rUnknown: textOf(rUnknown),
          rDead: textOf(rDead),
          mDated: [textOf(mDated), tipOf(mDated)],
          mUnknown: textOf(mUnknown),
          mDead: textOf(mDead),
          gives: words.gives(ov),
          over: words.over(ov),
          rel: rel.lead + rel.link + rel.tail,
        }}));
    """
    result = subprocess.run(['node', '--input-type=module', '-e', script],
                            capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(result.stdout)
    assert got['rDated'] == ['Holds from 1 Apr 2026', 'Replaced today; holds again from 1 Apr 2026']
    assert got['rUnknown'] == ''
    assert got['rDead'] == '⚠ No one'
    assert got['mDated'] == ['Holds from 1 Apr 2026', 'Replaced today; holds again from 1 Apr 2026']
    assert got['mUnknown'] == ''
    assert got['mDead'] == 'No one'
    assert 'holds again from 1 Apr 2026' in got['gives']
    assert 'holds again from 1 Apr 2026' in got['over']
    assert got['rel'] == 'Overrides line 1 for Rank A, Rank B · Everyone ≤ 3 at the same clinics (line 1 holds again from 1 Apr 2026)'
