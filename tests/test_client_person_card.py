"""The open person card (person_card.ts), in Node: every group at once, hours against the limit in force with its own
period, a second sign beside the colour when over, and nothing a reader was not shown before. Synthetic names."""
import json
import re

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS
from .test_client_person_summary import CARD, LISTS

NOW = '2026-12-24T09:00:00Z'
TAGS = [f'Tag {i}' for i in range(12)]


def limit(actual, maximum, start='2026-12-20', end='2026-12-27', **more):
    return {'policy_id': 'r', 'policy_revision': 1, 'policy_name': 'Hours a week', 'kind': 'max_hours', 'severity': 'mandatory', 'strength': 'high',
            'start': start + 'T00:00:00Z', 'end': end + 'T00:00:00Z', 'actual': actual, 'maximum': maximum, 'group_by': 'all', **more}


def period(key, start, end, hours, limits=(), units=0):
    return {'key': key, 'starts_on': start, 'ends_on': end, 'totals': {'hours': hours, 'session_units': units, 'duties': 1}, 'weekends': [], 'quotas': [],
            'limits': list(limits), 'complete': True}


WEEK = lambda *limits: period('this_week', '2026-12-20', '2026-12-27', 40, limits)
ROTA = lambda *limits, **more: period('this_rota', '2026-12-01', '2027-01-01', 160, limits, **more)


def drawn(client_modules, card, lists=None, own=False, tab=True, hooks=''):
    """Each group's title and words, as drawn for one reader."""
    source = (client_modules / 'person_card.js').read_text(encoding='utf-8')

    source = re.sub(r"from '\./([\w-]+\.js)'", lambda name: f"from {json.dumps((client_modules / name[1]).as_uri())}", source) + '\nexport {draw as drawForTest};'
    return node(DOM_GLOBALS + f"""
Object.defineProperty(N.prototype,'classList',{{value:{{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}}}});
Date.now=()=>Date.parse({json.dumps(NOW)});
const m=await import('data:text/javascript;charset=utf-8,'+encodeURIComponent({json.dumps(source)}));
const ctx={{catalogues:{json.dumps(lists or {})},navigate(){{}},me:{{person_id:{json.dumps('p1' if own else 'me')},roles:[],organisation:{{timezone:'UTC'}}}}}};
const words=n=>n.textContent.replace(/\\s+/g,' ').trim(),titled=n=>n.children[0]?.tagName==='H3';
const parts=m.drawForTest(ctx,{{id:'p1',revision:1,display_name:'Dr Synthetic Person'}},{json.dumps(card)},[],{{{hooks or ('tab(){}' if tab else '')}}});
console.log(JSON.stringify(parts.map(n=>titled(n)?[words(n.children[0]),words(n.children[1])]:['',words(n)])));process.exit(0);
""")


def card(**more):
    return {**CARD, 'person': {**CARD['person'], 'tags': TAGS}, **more}


def test_every_group_is_drawn_at_once_with_all_tags(client_modules):
    full = card(coming_up=[{**CARD['today'][0], 'id': 'd2', 'start': '2026-12-28T08:00:00Z', 'end': '2026-12-28T12:00:00Z'}],
                availability={'availability': [{'start': '2027-01-04T00:00:00Z', 'end': '2027-01-11T00:00:00Z', 'label': 'Annual leave'}]},
                can_work={'eligibilities': [{'id': 'e', 'service_id': 's1', 'starts_on': '2020-01-01'}],
                          'skills': [{'id': 'g', 'capability_id': 'k1', 'service_id': None, 'starts_on': '2020-01-01'},
                                     {'id': 'x', 'capability_id': 'k2', 'service_id': None, 'starts_on': '2020-01-01', 'revoked': True}]},
                workload={'periods': [WEEK(limit(40, 48)), ROTA(limit(40, 48))]}, rules=[{}] * 93)
    lists = {**LISTS, 'services': [{'id': 's1', 'name': 'Clinic 1'}], 'capabilities': [{'id': 'k1', 'name': 'Supervision'}, {'id': 'k2', 'name': 'Revoked skill'}],
             'memberships': [{'id': 'm', 'person_id': 'p1', 'category_id': 'r1', 'starts_on': '2024-10-01'}]}
    got = [g for g in drawn(client_modules, full, lists) if g[0] or 'Rank' in g[1]]
    assert [title for title, _ in got] == ['', 'Today', 'Next', 'Leave', 'Hours', 'Can do', 'Rules']
    who = got[0][1]
    assert all(tag in who for tag in TAGS) and '+' not in who
    assert 'Cohort: Cohort 27' in who and 'Rotation: Community' in who and 'since 1 Oct 2024' in who
    said = dict(got)
    assert 'Clinic duty' in said['Today'] and 'Annual leave' in said['Leave']
    assert 'Clinic 1' in said['Can do'] and 'Supervision' in said['Can do'] and 'Revoked skill' not in said['Can do']
    assert said['Rules'] == '93 apply'


@pytest.mark.parametrize('periods,said', [
    # The limit's own week, never the rota's 160 hours set against a weekly maximum.
    ([WEEK(limit(40, 48)), ROTA(limit(40, 48))], '40/ 48 hthis week'),
    ([WEEK(limit(52, 48))], '52/ 48 hOver the limit by +4this week'),
    # No limit: the number and its period, no bar and no invented maximum.
    ([ROTA()], '160hthis rota')], ids=['within', 'over', 'no limit'])
def test_hours_say_their_limit_and_period(client_modules, periods, said):
    assert dict(drawn(client_modules, card(workload={'periods': periods}), LISTS))['Hours'] == said


def test_staff_get_no_new_fact_about_a_colleague(client_modules):
    """Tags, rotation and cohort arrive with the answer; no screen showed them to staff, so the card does not either."""
    colleague = ' '.join(w for _, w in drawn(client_modules, card()))
    assert 'Resident' in colleague and 'Practice' in colleague
    assert not any(word in colleague for word in (*TAGS, 'Community', 'Cohort 27'))
    own = ' '.join(w for _, w in drawn(client_modules, card(), own=True))
    assert 'Community' in own and 'Cohort 27' in own and not any(tag in own for tag in TAGS)


def test_a_card_to_read_keeps_the_facts_and_offers_no_change(client_modules):
    """Someone else's card on a phone: the same facts, Copy stays, nothing edits the contact or adds leave."""
    full = card(actions=['schedule.open', 'availability.record'], rules=[{}], contacts=[
        {'id': 'c1', 'revision': 1, 'contact_type_id': 't', 'name': 'Mobile', 'kind': 'phone', 'icon': '', 'sort_order': 1, 'value': '+1 555 0142', 'can_edit': True}])
    edit, read = (drawn(client_modules, full, LISTS, hooks=h) for h in ('leave(){},tab(){}', 'leave(){},read:true'))
    assert 'Add leave' in str(edit) and 'Add leave' not in str(read)
    assert [g for g in edit if g[0]] == [g for g in read if g[0]]
