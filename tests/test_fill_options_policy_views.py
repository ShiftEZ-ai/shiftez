"""Assignment trials with separate person and session passes share only identical policy views."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

from apps.api.services import staffing
from packages.contracts.schemas import FillOptionsInput
from packages.domain import ranked_turns, validation
from packages.domain.conditions import EvaluationSnapshot
from tests.clock_support import freeze_clock
from tests.rota_strategies import DEPARTMENT, policy, snapshot, uid


def test_fill_options_reuses_person_policy_views_without_changing_pages(monkeypatch):
    data = snapshot({'zone': 'UTC', 'first': '2027-06-14', 'people': 25,
                     'duties': [[0, 'day'], [1, 'day']], 'placed': [[0, 3]],
                     'cover': {'day': [1, 2]}, 'rules': [], 'leave': [[4, 1]]})
    # Session priority requires a separate coverage pass. Only one person has the weekly cap.
    data['policies'] = [
        policy('priority', {'kind': 'allocation_preference', 'priority': 0, 'session_priority': 5},
               severity='advisory'),
        policy('weekly', {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': uid('p3')}),
    ]
    data['people'][uid('p5')]['active'] = False
    data['eligibilities'] = [r for r in data['eligibilities'] if r['person_id'] != uid('p6')]
    workspace = SimpleNamespace(**data['workspace'], revision=1)
    actor = SimpleNamespace(department_id=DEPARTMENT)
    value = FillOptionsInput(workspace_id=workspace.id, expected_revision=1, shift_id=uid('d1'))
    bundle = dict(source=data, base_index=staffing.people_index(data), focus_ids=data['focus_ids'],
                  shifts_by_id={row['id']: row for row in data['shifts']}, department_people=set(data['people']),
                  change_list=False, safety={(uid('weekly'), None, None)})
    monkeypatch.setattr(staffing, 'fill_options_workspace', lambda *_: workspace)
    monkeypatch.setattr(staffing, '_get_staffing_bundle', lambda *_: bundle)
    monkeypatch.setattr(staffing, 'assignment_stamp', lambda *_: 'assign:' + '1' * 64)
    freeze_clock(monkeypatch, datetime(2027, 6, 14, tzinfo=UTC))
    evaluate = staffing.evaluate
    asks = ranked_turns.asks_for_ranked_turns

    def run(*, fresh):
        pages, indexes, probes = [], [], []

        def ranked(rule):
            probes.append(rule['id'])
            return asks(rule)

        def trial(view, **kwargs):
            if not view.get('skip_coverage') or view.get('_staffing_baseline'):
                return evaluate(view, **kwargs)
            if fresh:
                policies = list(view['policies'])
                view = {**view, 'policies': policies, '_active_policies': policies}
            result = evaluate(view, **kwargs)
            cache = kwargs['trial_cache']
            indexes.append(cache.get('person_policy_index') or cache['eval_policy_index'])
            return result

        monkeypatch.setattr(ranked_turns, 'asks_for_ranked_turns', ranked)
        monkeypatch.setattr(staffing, 'evaluate', trial)
        result = staffing.fill_options(None, actor, value, progress=pages.append)
        return (pages, result), indexes, len(probes)

    expected, uncached, repeated = run(fresh=True)
    actual, indexes, probes = run(fresh=False)
    assert actual == expected
    pages, final = actual
    monkeypatch.setattr(staffing, 'evaluate', evaluate)
    monkeypatch.setattr(ranked_turns, 'asks_for_ranked_turns', asks)
    assert staffing.fill_options(None, actor, value) == final
    assert [page['evaluated_count'] for page in pages] == [1, 20]
    assert all(page['provisional_page'] for page in pages) and 'provisional_page' not in final
    rows = {row['person_id']: row for row in final['candidates']}
    assert rows.keys() == data['people'].keys()
    assert rows[uid('p0')]['status'] == 'ok'
    assert rows[uid('p3')]['findings'][0]['code'] == 'MAX_DUTIES'
    assert all(rows[uid(f'p{n}')]['status'] == 'blocked' for n in (3, 4, 5, 6))
    assert len(indexes) == len(uncached) == len({id(entry) for entry in uncached}) > 20
    assert len({tuple(p['id'] for p in entry[0]) for entry in indexes}) == 2
    assert len({id(entry) for entry in indexes}) <= 3  # shared rules, named cap, then shared rules again
    assert repeated - probes >= len(indexes)


def test_alternating_person_and_session_passes_keep_their_own_prepared_setup(monkeypatch):
    """Both passes share one set of facts. Each keeps its rule index and setup, and neither answers for the other."""
    data = snapshot({'zone': 'UTC', 'first': '2027-06-14', 'people': 4, 'duties': [[0, 'day'], [1, 'day']],
                     'placed': [[0, 1]], 'cover': {'day': [1, 2]}, 'rules': [], 'leave': []})
    data['policies'] = [
        policy('cover', {'kind': 'minimum_cover', 'minimum': 3}),
        policy('closed', {'kind': 'restriction'}, {'person_ids': [uid('p1')]}),
    ]
    facts = EvaluationSnapshot(validation.prepare_assignment_trials(data))
    personal = [row for row in facts['_counted_policies'] if row['id'] == uid('closed')]
    views = facts.view(_counted_policies=personal, skip_coverage=True), facts.view()
    cache = {'policy_setup_token': facts.fact_token}
    setup = Mock(wraps=validation.SetupPolicies)
    codes = []
    for view in views * 3:
        expected = validation.evaluate(view, trial_cache={}, explain_findings=False)
        with monkeypatch.context() as m:
            m.setattr(validation, 'SetupPolicies', setup)
            actual = validation.evaluate(view, trial_cache=cache, explain_findings=False)
        assert actual == expected
        codes.append({row['code'] for row in actual['findings']})
    assert codes == codes[:2] * 3
    assert 'RESTRICTION' in codes[0] & codes[1]
    assert 'COVERAGE_GAP' in codes[1] - codes[0]
    assert setup.call_count == 4  # restrictions and cover, prepared once for each pass
