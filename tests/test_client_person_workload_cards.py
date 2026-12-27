"""The cards, goals and limits of a person's Workload tab (person_profile.ts periodCards), drawn from the server's answer by
the compiled module in Node. Who may see a rank is the server's decision (test_person_fairness); here it is said or not."""
import json
import re

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS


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
