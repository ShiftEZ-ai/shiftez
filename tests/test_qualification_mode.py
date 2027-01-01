"""Extra cover changes which service grants apply, even for a regular booking on the same duty type."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import candidate_evidence as candidates, cp_sat, generation, validation
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.solver_control import SolverControl
from packages.domain.time import aware
from tests.rota_strategies import CLINIC, DEPARTMENT, participant, policy, snapshot, uid
from tests.scheduler_departments import apply

PERSON = uid('p0')


def revisions(*, extra_first=False, old_id_first=True, source='direct', mode='regular', kind='day'):
    data = snapshot({
        'first': '2027-03-27', 'zone': 'Europe/London', 'people': 1,
        'duties': [[0, kind], [2, kind]], 'cover': {kind: [1, 1]},
        'placed': [], 'leave': [], 'rules': [],
    })
    data['policies'].append(policy('offer', {'kind': 'allocation_overtime'}, severity='advisory'))
    old, new = data['shifts']
    old['id'], new['id'] = sorted(data['focus_ids'], reverse=not old_id_first)
    for duty, extra in ((old, extra_first), (new, not extra_first)):
        duty['type_snapshot']['definition'].update(extra_cover=extra, extra_cover_unfilled='gap')
    new['type_revision'] = 2
    data['types'][uid(kind)].update(revision=2, definition=deepcopy(new['type_snapshot']['definition']))
    data['_draft_type_safety'] = validation.prepare_draft_type_safety(data, data['shifts'])
    if source == 'direct':
        data['eligibilities'][0]['duty_mode'] = mode
    else:
        data['eligibilities'] = []
        rotation = uid('rotation')
        data['rotation_types'][rotation] = {'id': rotation, 'department_id': DEPARTMENT, 'name': 'Synthetic'}
        data['rotations'] = [{'id': uid('placement'), 'rotation_type_id': rotation, 'person_id': PERSON,
                              'starts_on': '2027-03-01', 'ends_on': '2027-04-30', 'department_available': True}]
        data['rotation_type_service_grants'] = [{'id': uid('grant'), 'rotation_type_id': rotation,
                                                 'service_id': CLINIC, 'department_id': DEPARTMENT, 'duty_mode': mode}]
    return data


def book(duty):
    duty['participants'] = [participant(duty['id'], PERSON, duty['start'], duty['end'])]


def inputs(data, duty):
    return duty, validation.effective_type_definition(data, duty), aware(duty['start']), aware(duty['end'])


def scoped(**kwargs):
    data = revisions(**kwargs)
    old, new = data['shifts']
    book(old)
    data['generation_session_ids'] = [new['id']]
    data['generation_options'] = {'mode': 'rebalance'}
    return data


def prepare(data, *, evidence=None):
    return cp_sat._prepare(data, 5, 1, SolverControl(check_budget=lambda: None),
                           GenerationOptions(mode='rebalance'), False, False, deterministic=True,
                           _candidate_evidence=evidence)


def booking_modes(*, booked_on_leave=False):
    data = snapshot({
        'first': '2027-03-27', 'zone': 'UTC', 'people': 2,
        'duties': [[0, 'day']], 'cover': {'day': [1, 2]},
        'placed': [[0, 0]] if booked_on_leave else [],
        'leave': [[0, 0]] if booked_on_leave else [], 'rules': [],
    })
    data['policies'].append(policy('offer', {'kind': 'allocation_overtime'}, severity='advisory'))
    return data


def test_prepare_skips_exclusion_filter_for_neither_mode_but_keeps_the_evidence(monkeypatch):
    data = booking_modes()
    [duty] = data['shifts']
    rejected, overtime = data['people']
    data['eligibilities'] = [{**data['eligibilities'][1], 'duty_mode': 'overtime'}]
    evidence = [candidates.candidate_evidence(data, pid, duty) for pid in sorted(data['people'])]
    expected = deepcopy(evidence)
    scans = []

    class TrackedExclusions(list):
        def __iter__(self):
            scans.append(self[0]['person_id'])
            return super().__iter__()

    for report in evidence:
        [reason] = report['exclusions']
        assert reason['code'] == 'ELIGIBILITY_MISSING'
        report['exclusions'] = TrackedExclusions([reason])

    # Coverage and scoring may read every exclusion after the choices have been built.
    before_coverage = []

    def track_coverage(*args, **kwargs):
        before_coverage.extend(scans)
        return candidates.direct_coverage_shortages(*args, **kwargs)

    monkeypatch.setattr(cp_sat, 'direct_coverage_shortages', track_coverage)
    prepared = prepare(data, evidence=evidence)
    assert before_coverage == [overtime]
    assert prepared['result']['candidate_evidence_reused'] == 2
    assert prepared['evidence'] == evidence == expected
    assert prepared['decisions'] == {(duty['id'], overtime)}
    assert (duty['id'], rejected) not in prepared['choices']


@pytest.mark.parametrize('mode, booked_overtime, partial, reason, stays', [
    (None, True, False, 'Approved', False),
    ('regular', True, False, 'Approved', False),
    ('overtime', True, False, 'Approved', True),
    ('overtime', True, True, 'Approved', False),
    ('overtime', True, False, '  ', False),
    ('any', False, False, 'Approved', True),
])
def test_prepare_leave_override_requires_qualified_mode_and_whole_booking(mode, booked_overtime, partial, reason, stays):
    data = booking_modes(booked_on_leave=True)
    [duty] = data['shifts']
    [booking] = duty['participants']
    booking.update(override_reason=reason, overtime=booked_overtime)
    if partial:
        booking['start'] = '2027-03-27T09:00:00+00:00'
    if mode is None:
        data['eligibilities'].pop(0)
    else:
        data['eligibilities'][0]['duty_mode'] = mode

    prepared = prepare(data)
    key = duty['id'], PERSON
    assert (key in prepared['decisions']) is stays
    assert (key in prepared['overtime_choices']) is (stays and booked_overtime)
    report = next(row for row in prepared['evidence'] if row['person_id'] == PERSON)
    assert [reason['code'] for reason in report['exclusions']] == (
        ['ELIGIBILITY_MISSING', 'UNAVAILABLE'] if mode in (None, 'overtime') else ['UNAVAILABLE'])


@pytest.mark.parametrize('source', ['direct', 'rotation'])
@pytest.mark.parametrize('mode', ['regular', 'overtime'])
@pytest.mark.parametrize('extra_first', [False, True])
@pytest.mark.parametrize('interval', [False, True], ids=['exact', 'interval'])
def test_all_readers_match_uncached_qualification(source, mode, extra_first, interval):
    data = revisions(extra_first=extra_first, source=source, mode=mode)
    first, second = data['shifts']
    # The timeline asks about two simultaneous duties. The interval path also spans different dates.
    if not interval:
        second.update(start=first['start'], end=first['end'])

    def cached(*, failures=True):
        view = EvaluationSnapshot(data)
        view['_qualification_cache'] = view['_qualification_evidence_cache'] = {}
        if failures:
            view['_qualification_failures_cache'] = {}
        if interval:
            view['_person_dates_cache'] = {}
        return view

    answers, failures, evidence, prepared = cached(failures=False), cached(), cached(), cached()
    people = validation.QualifiedPeople(cached())
    reader = candidates.PrepareCandidateEvidence(prepared)
    for duty in data['shifts']:
        args = inputs(data, duty)
        extra = args[1]['extra_cover']
        expected = extra == (mode == 'overtime')
        reasons = validation.qualification_failures(data, PERSON, *args)
        assert [row['code'] for row in reasons] == ([] if expected else ['ELIGIBILITY_MISSING'])
        assert validation.qualified(answers, PERSON, *args) is expected
        assert validation._cached_qualification_failures(failures, PERSON, *args) == tuple(reasons)
        fresh = candidates.candidate_evidence(data, PERSON, duty)
        assert fresh['exclusions'] == reasons
        assert candidates.candidate_evidence(answers, PERSON, duty) == fresh
        assert candidates.candidate_evidence(evidence, PERSON, duty) == fresh
        assert reader.shift_reader(*args)(prepared, PERSON) == fresh
        # A regular duty may also be filled through its overtime literal.
        assert people(*args) == ({PERSON} if not extra or expected else set())
    if not interval:
        from apps.api.services.timeline import _evaluate_rota_eligibility
        assert _evaluate_rota_eligibility(data, [PERSON]) == ({PERSON: True}, 2)


@pytest.mark.parametrize('extra_first', [False, True])
def test_operational_definition_decides_mode_even_when_both_issued_regular(extra_first):
    data = revisions()
    regular, current = data['shifts']
    regular['workspace_id'] = uid('published')
    current['type_snapshot'] = deepcopy(regular['type_snapshot'])
    current['type_revision'] = regular['type_revision']
    current.update(start=regular['start'], end=regular['end'])
    data['operational'] = True
    view = {**data, '_qualification_cache': {}}
    for duty in ([current, regular] if extra_first else [regular, current]):
        args = inputs(data, duty)
        assert args[1]['extra_cover'] is (duty is current)
        assert validation.qualified(view, PERSON, *args) is (duty is regular)
        assert candidates.candidate_evidence(data, PERSON, duty)['eligible_and_available'] is (duty is regular)


@pytest.mark.parametrize('source', ['direct', 'rotation'])
@pytest.mark.parametrize('extra_first,mode', [(False, 'regular'), (True, 'overtime')])
@pytest.mark.parametrize('old_id_first', [True, False])
@pytest.mark.parametrize('skip', [True, False])
def test_amendment_matches_each_duty_checked_alone(source, extra_first, mode, old_id_first, skip):
    data = revisions(extra_first=extra_first, old_id_first=old_id_first, source=source, mode=mode)
    old, new = data['shifts']
    book(old)
    book(new)
    data['workspace']['base_publication_id'] = uid('pub')
    data.update(_issued_type_versions=[old['id']], skip_coverage=skip)
    data['shifts'].sort(key=lambda duty: duty['id'])

    def facts(check):
        return ({(f['shift_id'], f['code'], f['severity']) for f in check['findings']},
                {r['shift_id']: r['available_eligible'] for r in check['coverage']})

    alone = [facts(validation.evaluate({**data, 'shifts': [duty], 'focus_ids': [duty['id']]}))
             for duty in data['shifts']]
    checked = validation.evaluate(data)
    assert not checked['valid']
    findings, coverage = facts(checked)
    assert findings == alone[0][0] | alone[1][0] == {
        (new['id'], 'NOT_ELIGIBLE', 'error'),
        ((old if extra_first else new)['id'], 'EXTRA_COVER_NOT_OVERTIME', 'warning')}
    assert coverage == alone[0][1] | alone[1][1] == ({} if skip else {old['id']: 1, new['id']: 0})


@pytest.mark.parametrize('source', ['direct', 'rotation'])
@pytest.mark.parametrize('kind', ['day', 'night'])
@pytest.mark.parametrize('extra_first,mode', [(False, 'regular'), (True, 'overtime')])
@pytest.mark.parametrize('old_id_first', [True, False])
def test_scoped_generation_checks_actual_addition_mode(source, kind, extra_first, mode, old_id_first):
    data = scoped(extra_first=extra_first, old_id_first=old_id_first, source=source, mode=mode, kind=kind)
    old, new = data['shifts']
    prepared = prepare(data)
    key = new['id'], PERSON
    assert (key in prepared['decisions']) is extra_first
    assert (key in prepared['overtime_choices']) is extra_first
    assert (old['id'], PERSON) not in prepared['decisions']
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    for reports in (prepared['evidence'], result['candidate_evidence']):
        assert {r['shift_id']: [e['code'] for e in r['exclusions']] for r in reports} == {
            old['id']: [], new['id']: ['ELIGIBILITY_MISSING']}
    assert result['removals'] == []
    if not extra_first:
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        assert result['additions'] == []
        return
    assert (result['status'], result['solver_status']) == ('candidate_with_gaps', 'OPTIMAL')
    [addition] = result['additions']
    person = addition['participant']
    assert (addition['shift_id'], person['person_id'], person['overtime']) == (*key, True)
    assert not validation.qualification_failures(data, PERSON, *inputs(data, {**new, 'overtime': person['overtime']}))
    draft = apply(data, result)
    assert draft['shifts'][0] == old
    assert {f['code'] for f in validation.evaluate(draft)['findings']} == {
        'TYPE_VERSION_CHANGED', 'EXTRA_COVER_NOT_OVERTIME'}


@pytest.mark.parametrize('extra_first', [False, True])
@pytest.mark.parametrize('old_id_first', [True, False])
def test_unrestricted_grants_preserve_evidence_results_and_model_bytes(extra_first, old_id_first, monkeypatch, tmp_path):
    data = scoped(extra_first=extra_first, old_id_first=old_id_first, mode='any')
    actual = prepare(data)
    # Before the fix the cache considered only the booking flag. Both modes are authorized here.
    setup = validation._qualification_setup

    def previous(view, duty, definition):
        return setup(view, duty, {**definition, 'extra_cover': False})

    for module in (validation, candidates):
        monkeypatch.setattr(module, '_qualification_setup', previous)
    expected = prepare(data)
    assert actual['decisions']
    for key in ('decisions', 'evidence', 'participants', 'shortages', 'score_program', 'result'):
        assert actual[key] == expected[key], key
    assert actual['model'].export_to_file(str(tmp_path / 'actual.bin'))
    assert expected['model'].export_to_file(str(tmp_path / 'expected.bin'))
    model = (tmp_path / 'expected.bin').read_bytes()
    assert model and (tmp_path / 'actual.bin').read_bytes() == model


@pytest.mark.parametrize('old_id_first', [True, False])
@pytest.mark.parametrize('mode', ['regular', 'any'])
def test_greedy_keeps_issued_regular_and_only_adds_authorized_overtime(old_id_first, mode):
    data = scoped(old_id_first=old_id_first, mode=mode)
    old, new = data['shifts']
    data['workspace']['base_publication_id'] = uid('publication')
    data['_issued_type_versions'] = [old['id']]
    result = generation.generate(data, 5, deterministic=True)
    assert result['algorithm_version'] == generation.ALGORITHM_VERSION
    assert result['removals'] == []
    assert apply(data, result)['shifts'][0] == old
    if mode == 'regular':
        assert result['status'] == 'candidate_with_gaps'
        assert not result['additions']
        assert [f['code'] for f in result['validation']['findings']] == ['COVERAGE_GAP']
    else:
        assert result['status'] == 'candidate_feasible'
        [addition] = result['additions']
        assert addition['shift_id'] == new['id'] and addition['participant']['overtime'] is True
        assert result['validation']['valid']


@pytest.mark.parametrize('reverse', [False, True])
def test_midnight_coverage_uses_each_booking_mode(reverse):
    data = snapshot({
        'first': '2027-03-27', 'zone': 'Europe/London', 'people': 2,
        'duties': [[0, 'night']], 'cover': {'night': [2, 2]},
        'placed': [[0, 0], [0, 1]], 'leave': [], 'rules': [],
    })
    [duty] = data['shifts']
    data["policies"].append(policy("offer", {"kind": "allocation_overtime"}, severity="advisory"))
    for row in data['eligibilities']:
        row['duty_mode'] = 'regular' if row['person_id'] == PERSON else 'overtime'
    for person in duty['participants']:
        person['overtime'] = person['person_id'] != PERSON
    duty['participants'].sort(key=lambda row: row['person_id'], reverse=reverse)
    check = validation.evaluate(data)
    assert check['valid'] and [r['available_eligible'] for r in check['coverage']] == [2, 2]
    for person in duty['participants']:
        person['overtime'] = not person['overtime']
    invalid = validation.evaluate(data)
    assert {f['person_id'] for f in invalid['findings'] if f['code'] == 'NOT_ELIGIBLE'} == set(data['people'])
    assert [r['available_eligible'] for r in invalid['coverage']] == [0, 0]


@pytest.mark.parametrize('old_id_first', [True, False])
@pytest.mark.parametrize('extra_first,mode', [(False, 'regular'), (True, 'overtime')])
@pytest.mark.parametrize('reduced', [False, True])
def test_reconcile_rechecks_the_actual_booking(old_id_first, extra_first, mode, reduced):
    from packages.domain.proposal_reconciliation import reconcile
    from packages.domain.validation_scope import assignment_scope, evaluate_assignments

    data = scoped(extra_first=extra_first, mode=mode, old_id_first=old_id_first)
    old, new = data['shifts']
    data['shifts'].sort(key=lambda duty: duty['id'])
    person = participant(new['id'], PERSON, new['start'], new['end'])
    proposal = {'additions': [{'shift_id': new['id'], 'participant': person}], 'removals': []}
    scope = assignment_scope(data, [new], [{**new, 'participants': [person]}])

    def check():
        return reconcile(data, data, proposal, [0], [], subset_search_percent=50,
                         evaluator=(lambda view: evaluate_assignments(view, scope)) if reduced else None)

    rejected = check()
    assert (rejected['status'], rejected['addition_indexes']) == ('unresolved', [])
    [conflict] = rejected['conflicting_placements']
    assert conflict['code'] == 'MANDATORY_CONFLICT'
    assert ('NOT_ELIGIBLE', new['id']) in {(f['code'], f['shift_id']) for f in conflict['findings']}
    assert rejected['data']['shifts'] == data['shifts']
    if extra_first:
        person['overtime'] = True
    else:
        data['eligibilities'][0]['duty_mode'] = 'any'
    allowed = check()
    assert (allowed['status'], allowed['addition_indexes']) == ('ready', [0])
    assert next(s for s in allowed['data']['shifts'] if s['id'] == old['id']) == old
