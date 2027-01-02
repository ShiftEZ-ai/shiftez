"""Open places in published edits and Schedule must agree with the full summary."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api.services import finding_privacy, published_changes, schedule_view
from packages.domain import coverage, rota_summary
from packages.domain.published_problems import compare_with_published
from packages.domain.validation import evaluate
from tests.rota_strategies import snapshot, uid


def additions(count):
    case = dict(zone='Etc/UTC', first='2027-06-14', people=3, rules=[], placed=[], leave=[],
                duties=[[day, kind] for day in range(2) for kind in ('day', 'late')],
                cover={'day': [2, None], 'late': [1, None]})
    issued = snapshot(case)['shifts']
    added = [2 * i for i in range(count)]
    data = snapshot({**case, 'placed': [[i, 0] for i in added]})
    data['workspace']['base_publication_id'] = uid('publication')
    data.update(_published_sessions=issued, _published_session_checks=set(data['focus_ids']),
                _issued_type_versions=set(data['focus_ids']), person_rule_subjects={uid('p0')}, quota_subjects={uid('p0')})
    changes = []
    for i in added:
        duty = data['shifts'][i]
        duty['revision'] += 1
        changes.append(dict(kind='add', person_id=uid('p0'), before=[issued[i]], after=[duty]))
    check = compare_with_published(data, evaluate(data, session_parts=True, _skip_rounds=True))
    return SimpleNamespace(changes=changes), {**check, 'scope': 'published_changes'}


@pytest.mark.parametrize('count', [1, 2])
def test_add_projects_coverage_once_without_building_repairs(monkeypatch, count):
    row, check = additions(count)
    expected = rota_summary.rota_summary(check)
    places = {s['shift_id']: s['places_open'] for s in expected['sessions']}
    calls = {}
    for module, name in ((coverage, 'coverage_rows'), (rota_summary, 'requirement_references'),
                         (rota_summary, 'cause_groups'), (rota_summary, 'fix_list')):
        calls[name] = Mock(wraps=getattr(module, name))
        monkeypatch.setattr(module, name, calls[name])
    actual = published_changes.public_changes(row, check)
    sessions = [change['sessions'][0] for change in actual]
    assert [s['open_places'] for s in sessions] == [places[s['id']] for s in sessions] == [1] * count
    assert {name: fn.call_count for name, fn in calls.items()} == {
        'coverage_rows': 1, 'requirement_references': 0, 'cause_groups': 0, 'fix_list': 0}


def mixed_check():
    start, mid, end = (f'2027-06-14T{hour}:00:00+00:00' for hour in ('08', '12', '16'))
    check = dict(scope='published_changes', coverage=[
        dict(shift_id='alias', status='gap', start=start, end=mid, required=3, available_eligible=1),
        dict(shift_id='alias', status='gap', start=mid, end=end, required=2, available_eligible=1),
        dict(shift_id='peer', status='covered', required=1, available_eligible=1),
        dict(shift_id='extra', status='covered', required=0),
        dict(shift_id='legacy', status='gap'),
        dict(shift_id='closed', status='closed'),
        dict(shift_id='cancelled', status='cancelled'),
    ], findings=[
        dict(code='SCOPED_COVERAGE_GAP', severity='error', shift_id='alias', start=mid, end=end,
             detail=dict(required=6, available=2, affected_shift_ids=['alias', 'peer']), message='Shared shortfall'),
        dict(code='OPEN_EXTRA_COVER', severity='warning', shift_id='extra', start=start, end=mid,
             detail=dict(required=2, available=1), message='Extra cover'),
        dict(code='MIN_REST', severity='error', shift_id='peer', rule_id=uid('other-rule'),
             message='Private rule', already_published=True),
    ])
    before = [dict(id=sid, start=start, end=end, service_ids=[], location_id='room', cancelled=False,
                   participants=[dict(person_id='staff', participation='staff')])
              for sid in ('hidden', 'peer', 'extra', 'legacy', 'closed', 'cancelled', 'missing')]
    # The retained legacy gap must win over the two people removed, even when its alias is absent.
    before[3]['participants'].append(dict(person_id='second', participation='staff'))
    after = [{**s, 'closed': s['id'] == 'closed', 'cancelled': s['id'] == 'cancelled',
              'participants': s['participants'] if s['id'] == 'cancelled' else []} for s in before]
    change = dict(kind='remove', before=before, after=after, status='submitted',
                  submitted_session_ids={'hidden': 'alias', 'legacy': 'missing-alias'})
    return SimpleNamespace(changes=[change]), check


@pytest.mark.parametrize('case', [1, 2, 'mixed'])
def test_complete_projections_match_full_summary_without_mutation(monkeypatch, case):
    row, check = mixed_check() if case == 'mixed' else additions(case)
    original = deepcopy((row, check))
    actor = SimpleNamespace(department_id=uid('department'))
    db = object()
    cache = {uid('other-rule'): (uid('other-department'), 'Private rule', {})}
    visible = finding_privacy.redact_validation(db, actor, check, cache=cache)
    shifts = [s for change in row.changes for s in change['after']]
    prefetched = dict(stored=visible, found=[SimpleNamespace(id=s['id'], start=s['start'], project=False) for s in shifts],
                      assignments=[(p['person_id'], s['id']) for s in shifts for p in s['participants']])
    original_prefetch = deepcopy(prefetched)

    def projections():
        return (published_changes.public_changes(row, check, db=db, actor=actor, cache=cache),
                schedule_view.summary(None, 'draft', row, 'Etc/UTC', _prefetched=prefetched))

    changes, schedule = projections()
    assert (row, check) == original
    assert prefetched == original_prefetch
    fields = ('shift_id', 'places_needed', 'places_filled', 'places_open', 'extra_cover_places_open', 'has_gap')
    full = rota_summary.rota_summary(visible)['sessions']
    reference = Mock(return_value=[{key: s[key] for key in fields} for s in full])
    monkeypatch.setattr(coverage, 'coverage_sessions', reference)
    assert (changes, schedule) == projections()
    assert reference.call_count == 2
    normalized = rota_summary.normalized_check(visible)
    assert all(call.args == (normalized,) for call in reference.call_args_list)
    if case == 'mixed':
        change, = changes
        assert [s['open_places'] for s in change['sessions']] == [4, 0, 1, 1, 0, 0, 1]
        assert change['sessions'][5]['after_person_ids'] == ['staff']
        assert change['status'] == 'submitted'
        assert [f['code'] for f in change['must_fix']] == ['SCOPED_COVERAGE_GAP']
        assert 'Private rule' not in str((changes, schedule))
        assert [s['places_open_advisory'] for s in schedule['sessions']] == [0, 0, 1, 0]
