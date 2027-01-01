"""A remembered eligibility answer is reused only between duties that ask for the same programmes of the same ranks."""
from copy import deepcopy
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.services.timeline import _evaluate_rota_eligibility
from packages.domain import candidate_evidence as candidates, validation
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.cp_sat import generate
from packages.domain.time import aware
from tests.test_schedule_score import data, shift

CACHES = ('_qualification_cache', '_qualification_evidence_cache', '_qualification_failures_cache', '_person_dates_cache')


def supervised(sid, rank):
    session = shift(sid, 5, [])
    session['type_snapshot']['definition']['supervision'] = {
        'trainee_category_ids': [rank], 'capability_id': 'supervisor', 'trainees_per_supervisor': None,
        'programme_required': True}
    return session


def needing(sid, of_type, of_session):
    session = shift(sid, 5, [])
    session['type_snapshot']['definition']['required_programme_ids'] = of_type
    return {**session, 'required_programme_ids': of_session}


# Person a holds 'rank' and belongs to 'joined' only. Each pair differs in one input, and only the second duty takes them.
PAIRS = {
    'supervised ranks': (supervised('refused', 'rank'), supervised('accepted', 'other-rank')),
    'programmes of the session': (needing('refused', ['missing'], []), needing('accepted', ['missing'], ['joined'])),
}


def asked(view, session):
    return validation.qualified(view, 'a', session, session['type_snapshot']['definition'],
                                aware(session['start']), aware(session['end']))


@pytest.mark.parametrize('caches', [CACHES[:1], CACHES[:3], (CACHES[0], CACHES[3]), CACHES],
                         ids=['answers', 'failures', 'answers by interval', 'failures by interval'])
@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['refused first', 'accepted first'])
@pytest.mark.parametrize('pair', PAIRS)
def test_remembered_answers_match_fresh_ones(pair, order, caches):
    sessions = deepcopy(PAIRS[pair])
    snapshot = data(list(sessions))
    snapshot['policies'] = []
    if pair != 'supervised ranks':
        snapshot['programme_memberships'] = [{'id': 'joined-row', 'person_id': 'a', 'department_id': 'd',
                                              'programme_id': 'joined', 'starts_on': '2020-01-01'}]
    view = {**snapshot, **{name: {} for name in caches}}
    if '_qualification_evidence_cache' in view:
        view['_qualification_evidence_cache'] = view['_qualification_cache']
    assert [asked(snapshot, session) for session in sessions] == [False, True]
    for index in order:
        session = sessions[index]
        assert asked(view, session) is bool(index)
        assert candidate_evidence(view, 'a', session) == candidate_evidence(snapshot, 'a', session)


@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['refused first', 'accepted first'])
@pytest.mark.parametrize('pair', PAIRS)
def test_timeline_rota_eligibility_keeps_duties_apart(pair, order):
    sessions = [deepcopy(PAIRS[pair][index]) for index in order]
    snapshot = data(sessions)
    snapshot['policies'] = []
    snapshot['focus_ids'] = [session['id'] for session in sessions]
    if pair != 'supervised ranks':
        snapshot['programme_memberships'] = [{'id': 'joined-row', 'person_id': 'a', 'department_id': 'd',
                                              'programme_id': 'joined', 'starts_on': '2020-01-01'}]
    eligible, count = _evaluate_rota_eligibility(snapshot, ['a'])
    assert (eligible, count) == ({'a': True}, 2)


def duty_types(h):
    """A trainee without a programme, and two duty types alike except for the ranks they supervise."""
    trainee = h.seed['people'][0]
    h.command('coordinator', 'membership.create', {
        'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    other = h.configure('categories', {'name': 'Synthetic other rank', 'starts_on': '2020-01-01'})['record']['id']
    refuses, takes = [h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'maximum': 1}], 'supervision': {
            'trainee_category_ids': [rank], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': None, 'programme_required': True}}})['record']['id']
        for name, rank in (('Refuses the trainee', h.seed['trainee_category']), ('Takes the trainee', other))]
    return trainee, refuses, takes


@pytest.mark.parametrize('refused_first', [True, False], ids=['refused first', 'accepted first'])
def test_solver_and_check_keep_duties_with_different_supervised_ranks_apart(h, refused_first):
    """Duties at one time and clinic, alike except for the ranks they supervise, whichever is asked about first."""
    trainee, refuses, takes = duty_types(h)
    workspace = h.workspace()
    # Two of each: the fair share asks about one duty per person on its own, and the solver about the rest together.
    for typ in (refuses, takes):
        for place in (0, 1):
            workspace = h.shift(workspace, typ=typ, location=place, people=[])['workspace']
    snapshot = h.snapshot(workspace)
    # Duties at one time are prepared in id order.
    snapshot['shifts'].sort(key=lambda row: (row['assignment_type_id'] == refuses) is not refused_first)
    for row, sid in zip(snapshot['shifts'], sorted(row['id'] for row in snapshot['shifts'])):
        row['id'] = sid
    expected = {row['id']: row['assignment_type_id'] == refuses for row in snapshot['shifts']}

    result = generate(snapshot, 5)
    refused = {row['shift_id']: 'PROGRAMME_MISSING' in {reason['code'] for reason in row['exclusions']}
               for row in result['candidate_evidence'] if row['person_id'] == trainee}
    assert refused == expected
    assert not any(expected[row['shift_id']] for row in result.get('additions', ())
                   if row['participant']['person_id'] == trainee)

    def available(view):
        return {row['shift_id']: row['available_eligible'] for row in validation.evaluate(view)['coverage']}

    alone = {}
    for row in snapshot['shifts']:
        alone |= available({**snapshot, 'shifts': [row], 'focus_ids': [row['id']]})
    assert available(snapshot) == alone


def key_before_the_fix(data, person_id, shift, definition, a, b):
    return (person_id, validation.type_department(data, shift), tuple(shift['service_ids']),
            tuple(definition.get('allowed_category_ids', [])),
            bool((definition.get('supervision') or {}).get('programme_required')), a, b)


def test_a_check_stored_before_the_fix_is_made_again(h, monkeypatch):
    """Submit and Approve reuse a stored check of the current version, so the old answers need an older one."""
    trainee, refuses, takes = duty_types(h)
    workspace = h.workspace()
    for place, typ in enumerate((takes, refuses)):
        workspace = h.shift(workspace, typ=typ, location=place, people=[trainee])['workspace']

    def refusals(check):
        return [f['shift_id'] for f in check['findings'] if f['code'] == 'NOT_ELIGIBLE']

    with transaction(h.app.state.engine) as db:
        # The key by exact times serves people with a leaving date.
        person = db.get(m.Person, trainee)
        person.active, person.inactive_from = False, date(2027, 12, 1)
        db.flush()
        row = db.get(m.Workspace, workspace['id'])
        with monkeypatch.context() as before:
            before.setattr(validation, 'ENGINE_VERSION', 'manual-core-99')
            for module in (validation, candidates):
                before.setattr(module, '_qualification_key', key_before_the_fix)
            stored = planning.revalidate(db, row, reuse=False)
            db.flush()
        again, _ = planning.review_gate_check(db, row, reuse=True)
        fresh, _ = planning.review_gate_check(db, row, current_openings=True)
    assert refusals(again) == refusals(fresh)
    assert len(refusals(fresh)) == 1 and refusals(stored) != refusals(fresh)
