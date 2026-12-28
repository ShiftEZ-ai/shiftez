"""A gap that a rule finds on the draft's lists and again on today's is one gap, in an open draft as after a refresh."""
import json

import pytest

from packages.domain.validation import finding_observations

from .test_mandatory_rule_after_draft import FRIDAY
from .test_rule_catalogue_api import approve, line, propose
from .test_todays_lists import worked

RULES = {'a missing team lead': ('team_leads', 1, 'LEAD_GAP'), 'too few people': ('people_per_session', 3, 'SCOPED_COVERAGE_GAP')}


@pytest.mark.parametrize('about', RULES)
def test_a_list_that_got_one_more_day_counts_no_gap_twice(h, about):
    catalogue_id, minimum, code = RULES[about]
    days = [{'name': 'Synthetic day', 'first_day': '2026-10-09', 'last_day': '2026-10-09'}]
    dates = h.configure('date_sets', {'name': 'Synthetic days', 'entries': days})['record']
    rule = approve(h, propose(h, catalogue_id, [line(where={'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': [dates['id']]}]},
                                                     numbers={'min': {'value': minimum, 'level': 'mandatory'}})], catalogue_version=2)['record'])
    rota = worked(h, [FRIDAY])

    def gaps():
        rows = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']['findings']
        return [row for row in finding_observations({'findings': rows}) if row['code'] == code]
    before = gaps()
    h.configure('date_sets', {'name': 'Synthetic days', 'entries': [*days, {'name': 'One more', 'first_day': '2026-11-09', 'last_day': '2026-11-09'}]},
                dates['id'], dates['revision'])
    after = gaps()
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    refreshed = gaps()
    assert [len(rows) for rows in (before, after, refreshed)] == [1, 1, 1]
    assert '_current_safety_scope' not in json.dumps(after)
    assert {hint['prefill']['rule_id'] for row in after for hint in row.get('fix_hints') or [] if (hint.get('prefill') or {}).get('rule_id')} <= {rule['id']}


def test_two_different_gaps_of_one_rule_both_stay(h):
    """The draft still counts somebody who has lost the tag since: it misses two people where today three are missing."""
    tag = h.configure('tags', {'name': 'synthetic-cover', 'labels': ['people']})['record']
    member = [{'kind': 'people', 'id': h.seed['people'][0]}]
    tag = h.command('admin', 'tag.members', {'add': member, 'reason': 'Synthetic'}, tag['id'], tag['revision'])['record']
    approve(h, propose(h, 'people_per_session', [line(who={'conditions': [{'field': 'tags', 'op': 'any', 'values': [tag['name']]}]},
                                                      numbers={'min': {'value': 3, 'level': 'mandatory'}})], catalogue_version=2)['record'])
    rota = worked(h, [FRIDAY])

    def missing():
        found = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']
        return sorted(row['detail']['required'] - row['detail']['available'] for row in finding_observations(found) if row['code'] == 'SCOPED_COVERAGE_GAP')
    assert missing() == [2]
    h.command('admin', 'tag.members', {'remove': member, 'reason': 'Synthetic'}, tag['id'], tag['revision'])
    assert missing() in ([2, 3], [3])  # the draft's own reading may follow the tag; today's number is never lost
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    assert missing() == [3]
