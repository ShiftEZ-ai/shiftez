"""An in-place edit of a fact behind a kept answer fails under the guard; the checks themselves never make one."""
import pytest

from packages.domain import conditions, finding_causes, leadership, score, validation
from packages.domain.time import aware
from tests.fact_guard import facts_stay_fixed
from tests.test_validation_evaluate_parity import varied_department
from tests.test_validation_score_wave2_equivalence import _rich_department

LATER = '2026-10-09'  # After every session of the small department.


def small_department():
    return _rich_department(n_people=6, n_days=3, shifts_per_day=2, include_overlaps=False)


def ranks(data):
    """The ranks of the first membership's person at the first session, through the kept answers when data has them."""
    shift = data['shifts'][0]
    return validation.categories_for(data, data['memberships'][0]['person_id'], aware(shift['start']), aware(shift['end']))


def first(rows):
    return next(iter(rows.values()))


# Each changes a value inside a fact and leaves the size of the fact as it was.
EDITS = {
    'people': lambda data: first(data['people']).update(active=False),
    'memberships': lambda data: data['memberships'][0].update(starts_on=LATER),
    'locations': lambda data: first(data['locations']).update(parent_id='elsewhere'),
    'types': lambda data: first(data['types'])['definition']['requirements'][0].update(minimum=2),
    'policies': lambda data: data['policies'][0]['definition']['rule'].update(hours=8),
}


def test_without_the_guard_an_edit_of_the_same_size_gives_the_old_answer():
    """Why the guard exists: the token cannot see this edit."""
    data = {**small_department(), '_categories_cache': {}}
    before, token = ranks(data), conditions._fact_token(data)
    EDITS['memberships'](data)
    assert conditions._fact_token(data) == token
    assert before and ranks(data) == before
    assert ranks({**data, '_categories_cache': {}}) == set()


@pytest.mark.parametrize('fact', EDITS)
def test_the_next_read_after_an_edit_of_the_same_size_fails(fact):
    data = {**small_department(), '_categories_cache': {}}
    with pytest.raises(AssertionError, match=rf'kept: {fact}\.'), facts_stay_fixed():
        ranks(data)
        token = conditions._fact_token(data)
        EDITS[fact](data)
        if conditions._fact_token(data) != token:
            pytest.fail('The edit must keep the size of the fact')
        ranks(data)
        pytest.fail('The read after the edit must fail')


def test_the_session_answers_of_a_working_copy_are_guarded():
    data = small_department()
    shift = data['shifts'][0]
    scope, a, b = {'service_ids': shift['service_ids']}, aware(shift['start']), aware(shift['end'])
    with pytest.raises(AssertionError, match=r'kept: locations\.'), facts_stay_fixed():
        snapshot = conditions.EvaluationSnapshot(data)
        if not conditions.scope_matches_throughout(snapshot, scope, None, shift, a, b) or not snapshot.scope_answers:
            pytest.fail('The scope must match and its answer must be kept')
        EDITS['locations'](data)
        conditions.scope_matches_throughout(snapshot, scope, None, shift, a, b)
        pytest.fail('The read after the edit must fail')


def test_an_edit_that_nothing_reads_afterwards_fails_when_the_block_ends():
    data = {**small_department(), '_categories_cache': {}}
    with pytest.raises(AssertionError, match=r'kept: people\.'), facts_stay_fixed():
        ranks(data)
        EDITS['people'](data)


def test_an_edit_made_by_the_check_itself_fails(monkeypatch):
    prepare = leadership.prepare

    def editing(data):
        EDITS['memberships'](data)
        return prepare(data)
    monkeypatch.setattr(leadership, 'prepare', editing)
    with pytest.raises(AssertionError, match=r'kept: memberships\.'), facts_stay_fixed():
        validation.evaluate(small_department())


def trials_of(data):
    """Facts prepared once for several checks that share their kept answers, as the staffing panel does."""
    return {**validation.prepare_assignment_trials(data), '_scope_matches_cache': {}, '_categories_cache': {},
            '_capabilities_cache': {}}


def run_trials(data):
    trials, results = trials_of(data), []
    for participants in (data['shifts'][0]['participants'], []):
        trial = {**trials, 'shifts': [{**data['shifts'][0], 'participants': participants}, *data['shifts'][1:]]}
        checked = validation.evaluate(trial)
        results.append((checked, score.schedule_score(trial, checked)))
    return results


def test_trials_that_share_answers_pass_and_an_edit_between_them_fails():
    data = small_department()
    plain = run_trials(data)
    with facts_stay_fixed() as guarded:
        assert run_trials(data) == plain
    assert guarded

    with pytest.raises(AssertionError, match=r'kept: memberships\.'), facts_stay_fixed():
        trials = trials_of(data)
        validation.evaluate(trials)
        EDITS['memberships'](trials)
        validation.evaluate(trials)
        pytest.fail('The second trial must fail')


def test_a_whole_check_passes_with_the_same_result():
    """Clocks, dates, date sets, nested places, dated ranks and current safety definitions, causes included."""
    data, _ = varied_department()
    data['_current_safety_scope_inputs'] = {'locations': data['locations']}
    data['policies'][-1]['definition']['scope']['_current_safety_scope'] = True
    plain = validation.evaluate(data, explain_findings=True)
    with facts_stay_fixed() as guarded:
        checked = validation.evaluate(data, explain_findings=True)
    assert guarded and checked['findings'] and repr(checked) == repr(plain)


def test_replacing_a_fact_is_allowed():
    data = {**small_department(), '_categories_cache': {}}
    with facts_stay_fixed():
        assert ranks(data)
        moved = [{**data['memberships'][0], 'starts_on': LATER}, *data['memberships'][1:]]
        assert ranks({**data, 'memberships': moved}) == set()


def test_the_product_runs_its_own_code_again_after_the_block():
    def used():
        return [module.bound_fact_cache for module in (conditions, validation, score)] + [
            module.EvaluationSnapshot for module in (conditions, validation, finding_causes)]
    before = used()
    with facts_stay_fixed():
        assert all(guarded is not plain for guarded, plain in zip(used(), before))
    with pytest.raises(RuntimeError), facts_stay_fixed():
        raise RuntimeError
    assert all(now is plain for now, plain in zip(used(), before))


def test_view_and_guarded_snapshot_evaluate_preserve_mutation_guard_and_token_sharing():
    data = small_department()
    plain = conditions.EvaluationSnapshot(data)
    assert plain.view(_supervision_commitments={}).fact_token is plain.fact_token

    with pytest.raises(AssertionError, match=r'kept: locations\.'), facts_stay_fixed():
        snapshot = conditions.EvaluationSnapshot(data)
        view = snapshot.view(_supervision_commitments={})
        shift = view['shifts'][0]
        scope, a, b = {'service_ids': shift['service_ids']}, aware(shift['start']), aware(shift['end'])
        assert conditions.scope_matches_throughout(view, scope, None, shift, a, b)
        EDITS['locations'](data)
        conditions.scope_matches_throughout(view, scope, None, shift, a, b)
        pytest.fail('The read on the view after the edit must fail')

    with facts_stay_fixed() as guarded:
        checked = validation.evaluate(conditions.EvaluationSnapshot(data))
    assert guarded and checked == validation.evaluate(data)
