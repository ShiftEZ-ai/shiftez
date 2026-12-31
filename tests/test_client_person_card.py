"""The open person card (person_card.ts), in Node: every group at once, hours against the limit in force with its own
period, a second sign beside the colour when over, and each reader's own facts. Synthetic names."""
import json
import re

import pytest

from packages.domain.quotas import project_report

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS
from .test_client_person_summary import CARD, LISTS, summary
from .test_client_shared_quota_period import own_rule, rows_of
from .test_dated_person_quota import P, on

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


def drawn(client_modules, card, lists=None, own=False, tab=True, breaks=False):
    """Each group's title and words, as drawn for one reader; `breaks`: "|" where a long word may go on in the next line."""
    source = (client_modules / 'person_card.js').read_text(encoding='utf-8')

    source = re.sub(r"from '\./([\w-]+\.js)'", lambda name: f"from {json.dumps((client_modules / name[1]).as_uri())}", source) + '\nexport {draw as drawForTest};'
    return node(DOM_GLOBALS + f"""
Object.defineProperty(N.prototype,'classList',{{value:{{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}}}});
Date.now=()=>Date.parse({json.dumps(NOW)});
const m=await import('data:text/javascript;charset=utf-8,'+encodeURIComponent({json.dumps(source)}));
const ctx={{catalogues:{json.dumps(lists or {})},navigate(){{}},me:{{person_id:{json.dumps('p1' if own else 'me')},roles:[],organisation:{{timezone:'UTC'}}}}}};
const words=n=>n.textContent.replace(/\\s+/g,' ').trim(),titled=n=>n.children[0]?.tagName==='H3';
const parts=m.drawForTest(ctx,{{id:'p1',revision:1,display_name:'Dr Synthetic Person'}},{json.dumps(card)},[],{{{'tab(){}' if tab else ''}}});
const mark=n=>{{if(n.tagName==='WBR')n.append(document.createTextNode('|'));n.children?.forEach(mark);}};if({json.dumps(breaks)})parts.forEach(mark);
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
    some, none = (dict(drawn(client_modules, card(rules=[{}] * n, rules_incomplete=3), LISTS))['Rules'] for n in (5, 0))
    assert some == '5 apply · 3 could not be worked out' and none == '0 apply · 3 could not be worked out'  # never read as complete


def test_next_says_what_the_duties_share_once(client_modules):
    duty = lambda n, **more: {**CARD['today'][0], 'id': f'n{n}', 'start': f'2026-12-{n}T08:00:00Z', 'end': f'2026-12-{n}T12:00:00Z', 'services': ['Clinic 1'], **more}
    said = lambda *duties: dict(drawn(client_modules, card(coming_up=list(duties)), LISTS))['Next']
    alike = said(duty(28), duty(29), duty(30))
    assert alike.startswith('Clinic duty · Clinic 1') and alike.count('Clinic duty') == alike.count('Clinic 1') == 1
    assert all(day in alike for day in ('28 Dec', '29 Dec', '30 Dec'))
    # Only one part differs: the rest is still said once, and each row keeps its own.
    other = said(duty(28), duty(29, services=['Clinic 2']))
    assert other.count('Clinic duty') == 1 and other.count('Clinic 1') == other.count('Clinic 2') == 1
    # Nothing in common, or one duty: each says it all.
    assert said(duty(28)).endswith('Clinic duty · Clinic 1 · Main site')
    apart = said(duty(28), duty(29, duty_type='Night duty', services=['Clinic 2'], location='Other site'))
    assert 'Clinic duty · Clinic 1 · Main site' in apart and 'Night duty · Clinic 2 · Other site' in apart


@pytest.mark.parametrize('periods,said', [
    # The limit's own week, never the rota's 160 hours set against a weekly maximum.
    ([WEEK(limit(40, 48)), ROTA(limit(40, 48))], '40/ 48 hthis week0 unitsthis rota'),
    ([WEEK(limit(52, 48))], '52/ 48 hOver the limit by +4this week'),
    # No limit: the number and its period, no bar and no invented maximum.
    ([ROTA()], '160hthis rota0 unitsthis rota'),
    ([ROTA(units=1)], '160hthis rota1 unitthis rota'), ([ROTA(units=1.5)], '160hthis rota1.5 unitsthis rota')],
    ids=['within', 'over', 'no limit', 'one session', 'one and a half'])
def test_hours_say_their_limit_and_period(client_modules, periods, said):
    assert dict(drawn(client_modules, card(workload={'periods': periods}), LISTS))['Hours'] == said


@pytest.mark.parametrize('days,said', [
    ((0, 7), '4 units / 5 unitsthis rota'),
    ((2, None), '4 units / 5 unitsthis rota'),
    ((None, 2), '4 units / 2 unitsthis rota'),
], ids=['for all of the period', 'from its third day', 'until its second day'])
def test_sessions_stand_against_the_persons_own_dated_number(client_modules, days, said):
    """Two for everyone, five for this person on dates of their own. Two numbers inside one period: the one of the last work counts all of it."""
    report = project_report(rows_of([own_rule('session_units', 'week', 2, 5, [days])]), P)
    rows = [{**row, 'person_id': 'p1'} for row in report['rows']]
    counted = {**period('this_rota', on(0), on(7), 32, units=4), 'quotas': rows}
    assert dict(drawn(client_modules, card(workload={'periods': [counted]}), LISTS))['Hours'] == f'32hthis rota{said}'


def test_the_card_draws_a_colleague_and_oneself_as_before(client_modules):
    """The same facts as the person's page draws for a colleague and for oneself."""
    colleague = ' '.join(w for _, w in drawn(client_modules, card()))
    assert 'Resident' in colleague and 'Practice' in colleague
    assert not any(word in colleague for word in (*TAGS, 'Community', 'Cohort 27'))
    own = ' '.join(w for _, w in drawn(client_modules, card(), own=True))
    assert 'Community' in own and 'Cohort 27' in own and not any(tag in own for tag in TAGS)


def test_the_note_of_a_leave_is_on_no_card(client_modules):
    """The card and the hover say the leave's days and kind; its note stands in the Requests tab alone."""
    leave = [{'start': '2027-01-04T00:00:00Z', 'end': '2027-01-11T00:00:00Z', 'label': 'Annual leave', 'note': 'MARKER NOTE', 'absence_reason': 'MARKER REASON'}]
    full = card(availability={'availability': leave})
    for own in (False, True):
        words = ' '.join(w for _, w in drawn(client_modules, full, LISTS, own=own))
        assert 'Annual leave' in words and 'MARKER' not in words
    hover = summary(client_modules, f"m.awayLines({json.dumps(full)},'UTC',Date.parse({json.dumps(NOW)}))")
    assert [set(line) for line in hover] == [{'dates', 'label'}] and 'MARKER' not in json.dumps(hover)


def test_a_long_address_goes_on_before_its_at_sign_or_a_dot(client_modules):
    """On a phone the buttons leave an address less than its own width; a number keeps its spaces and gets no break."""
    contacts = [{'contact_type_id': kind, 'name': name, 'kind': kind, 'value': value, 'can_edit': False, 'dial_target': None}
                for kind, name, value in (('email', 'Work email', 'synthetic.long.name@example.test'), ('phone', 'Mobile', '+1 555 0177'))]
    said = lambda **more: ' '.join(w for _, w in drawn(client_modules, card(contacts=contacts), LISTS, **more))
    assert 'synthetic|.long|.name|@example|.test' in said(breaks=True) and 'Mobile+1 555 0177' in said(breaks=True)
    assert 'synthetic.long.name@example.test' in said()
