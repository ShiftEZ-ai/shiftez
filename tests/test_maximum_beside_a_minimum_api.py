"""A mandatory maximum counts any N x 24 hours and work outside the department (issue 4633), read through the server: in a preview of
the rule, among the choices for an open place, and beside a published rota."""
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import policies

pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)

LATE, EARLY = ('2026-10-05T14:00:00+02:00', '2026-10-05T22:00:00+02:00'), ('2026-10-07T06:00:00+02:00', '2026-10-07T14:00:00+02:00')
# 16 hours in 48, of which no two calendar days hold more than 8.
AT_MOST = {'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 15, 'starts_on': '2026-10-01',
           'ends_on': '2026-11-01', 'window_days': 2}


def rota(h, late, early):
    w = h.shift(h.workspace(), *LATE, people=late)['workspace']
    return h.shift(w, *EARLY, people=early)['workspace']


def counts(findings):
    return {(f['person_id'], f['detail']['actual']) for f in findings if f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['severity'] == 'error'}


@pytest.mark.parametrize('details', [False, True], ids=['the short check', 'the whole check'])
def test_a_preview_of_the_rule_names_the_rota_it_breaks(h, details, monkeypatch):
    person = h.seed['people'][0]
    w = rota(h, [person], [person])
    proposal = h.command('coordinator', 'policy.create', {'name': 'Synthetic limit', 'owner': 'Test', 'source': 'Constructed',
                         'starts_on': '2020-01-01', 'definition': {'rule': AT_MOST, 'severity': 'mandatory'}})['record']
    monkeypatch.setattr(policies, 'require_role', lambda *a, **k: None)
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed['department_id'])
        actor = SimpleNamespace(department_id=department.id, organisation_id=department.organisation_id, department=department, person_id=None,
                                roles={'approver', 'coordinator', 'admin'}, identity_id=h.seed['identities']['approver'], permits=lambda *a: True)
        impact = policies.policy_impact(db, actor, db.get(m.Policy, proposal['id']), details=details)
    assert {(x['workspace_id'], *found) for x in impact for found in counts(x['findings'])} == {(w['id'], person, 16)}


def test_someone_who_would_go_over_is_not_offered_as_free_of_problems(h):
    late, other = h.seed['people'][:2]
    w = rota(h, [late], [])
    h.policy(AT_MOST)
    [place] = [s for s in h.detail(w)['shifts'] if not s['participants']]
    w = h.detail(w)['workspace']
    options = h.client('coordinator').post('/api/planner/staffing-suggestions', json={
        'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_id': place['id']})
    assert options.status_code == 200, options.text
    said = {row['person_id']: {f['code'] for f in row['findings']} for row in options.json()['candidates']}
    assert 'QUOTA_ABOVE_MAXIMUM' in said[late] and 'QUOTA_ABOVE_MAXIMUM' not in said[other]


def test_a_published_rota_stays_as_issued_and_a_change_counts_anew(h):
    """Two people are over in the issued rota. Only the one who gets a duty now is told."""
    first, second, third = h.seed['people'][:3]
    w = rota(h, [first, third], [first, second])
    publication = h.publish(w)['publication_id']
    h.policy(AT_MOST)
    issued = h.get('coordinator', f'/api/publications/{publication}')
    assert counts(issued['original_validation']['findings']) == set()
    early = max(issued['snapshot']['shifts'], key=lambda s: s['start'])
    seat = next(p for p in early['participants'] if p['person_id'] == second)
    changed = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': early['id'], 'assignment_id': seat['id'],
                        'person_id': third, 'reason': 'Arrange cover for a published duty'}, target=publication)
    assert (third, 16) in counts(changed['validation']['findings']) and second not in {who for who, _ in counts(changed['validation']['findings'])}
    assert h.get('coordinator', f'/api/publications/{publication}')['original_validation'] == issued['original_validation']
