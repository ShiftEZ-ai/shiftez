"""A setting that a form does not know is left out of its save. Leaving it out never changes it: who may work a duty type
stays limited, a contact type stays without its call action. An explicit value, and Undo, still change it."""
from copy import deepcopy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.issues import best_replacements
from packages.contracts import schemas as s
from packages.domain import cp_sat, generation
from packages.domain.validation import evaluate

LIMITS = ('programme_required', 'required_programme_ids')


def current(h, kind, record_id):
    return next(row for row in h.get('admin', '/api/catalogues')[kind] if row['id'] == record_id)


def sent(kind, row, **changes):
    return {**{key: row[key] for key in s.CATALOGUE_SCHEMAS[kind].model_fields if key in row}, **changes}


def without_limits(definition):
    """The definition as the duty type form builds it: it knows none of the programme limits."""
    left = {key: value for key, value in definition.items() if key not in LIMITS}
    left['supervision'] = {key: value for key, value in definition['supervision'].items() if key != 'programme_required'}
    return left


def limited_type(h):
    programme = h.configure('programmes', {'name': 'Limit programme', 'starts_on': '2020-01-01'})['record']['id']
    skill = h.configure('capabilities', {'name': 'Limit skill', 'starts_on': '2020-01-01'})['record']['id']
    rank = h.get('admin', '/api/catalogues')['categories'][0]['id']
    definition = {'purpose': 'staffed', 'requirements': [{'minimum': 1}],
                  'supervision': {'trainee_category_ids': [rank], 'capability_id': skill, 'trainees_per_supervisor': 2}}
    open_type = h.configure('assignment_types', {'name': 'Limited duty', 'starts_on': '2020-01-01', 'definition': definition})['record']
    limits = {'programme_required': True, 'required_programme_ids': [programme]}
    saved = h.configure('assignment_types', sent('assignment_types', open_type, definition={
        **open_type['definition'], **limits, 'supervision': {**open_type['definition']['supervision'], 'programme_required': True}}),
        open_type['id'], open_type['revision'])
    return saved, limits


def limits_of(row):
    definition = row['definition']
    return {**{key: definition.get(key) for key in LIMITS}, 'supervision': definition['supervision'].get('programme_required')}


def test_renaming_a_duty_type_keeps_who_may_work_it(h):
    saved, limits = limited_type(h)
    row = saved['record']
    assert limits_of(row) == {**limits, 'supervision': True}
    renamed = h.configure('assignment_types', sent('assignment_types', row, name='Limited duty, renamed',
                          definition=without_limits(row['definition'])), row['id'], row['revision'])['record']
    assert renamed['name'] == 'Limited duty, renamed'
    assert limits_of(current(h, 'assignment_types', row['id'])) == {**limits, 'supervision': True}


def test_an_explicit_value_and_undo_still_lift_the_limits(h):
    saved, limits = limited_type(h)
    row = saved['record']
    # Undo of the save that set them: the values from before say so.
    undone = h.configure('assignment_types', saved['previous_value'], row['id'], row['revision'])
    assert limits_of(undone['record']) == {'programme_required': None, 'required_programme_ids': None, 'supervision': None}
    again = h.configure('assignment_types', undone['previous_value'], row['id'], undone['record']['revision'])['record']
    assert limits_of(again) == {**limits, 'supervision': True}
    lifted = h.configure('assignment_types', sent('assignment_types', again, definition={
        **again['definition'], 'programme_required': False, 'required_programme_ids': [],
        'supervision': {**again['definition']['supervision'], 'programme_required': False}}), row['id'], again['revision'])['record']
    assert limits_of(lifted) == {'programme_required': None, 'required_programme_ids': None, 'supervision': None}


def test_supervision_that_is_taken_off_stays_off(h):
    row = limited_type(h)[0]['record']
    saved = h.configure('assignment_types', sent('assignment_types', row, definition={
        **without_limits(row['definition']), 'supervision': None}), row['id'], row['revision'])['record']
    assert saved['definition']['supervision'] is None and saved['definition']['programme_required'] is True


def test_renaming_a_contact_type_keeps_its_call_action_off(h):
    row = h.configure('contact_types', {'name': 'Quiet line', 'kind': 'phone', 'starts_on': '2020-01-01', 'action_off': True})['record']
    value = sent('contact_types', row, name='Quiet line, renamed')
    del value['action_off']  # the form does not know it
    renamed = h.configure('contact_types', value, row['id'], row['revision'])['record']
    assert (renamed['name'], renamed['action_off']) == ('Quiet line, renamed', True)
    on = h.configure('contact_types', {**value, 'action_off': False}, row['id'], renamed['revision'])['record']
    assert on['action_off'] is False



def rotas(h, duty, name, lead, member, outsider):
    """A rota with a session that has open places and one the member works, and a rota where the outsider was put in by hand."""
    times = lambda day: (f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00')
    rota = h.shift(h.workspace(name), *times('2026-10-05'), people=[lead], typ=duty)['workspace']
    rota = h.shift(rota, *times('2026-10-06'), people=[lead, member], typ=duty)['workspace']
    return rota, h.shift(h.workspace(name + ', by hand'), *times('2026-10-07'), people=[lead, outsider], typ=duty)['workspace']


def who_may_work(h, rota, seated, member, outsider):
    """Everybody who decides who works a session: the list of candidates, the rota check, the replacement and both
    schedulers."""
    detail = h.detail(rota)
    workspace, (open_shift, full_shift) = detail['workspace'], [
        shift['id'] for shift in sorted(detail['shifts'], key=lambda shift: shift['start'])]
    listed = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'], 'shift_id': open_shift, 'expected_revision': workspace['revision']})
    assert listed.status_code == 200, listed.text
    data = h.snapshot(workspace)
    replacement, = best_replacements(data, {(full_shift, member): ['replace']}, set(h.seed['people']))
    results = [scheduler.generate(deepcopy(data), 5) for scheduler in (generation, cp_sat)]
    return {
        'candidates': {row['person_id']: row['status'] for row in listed.json()['candidates']},
        'check': sorted({f['code'] for f in evaluate(h.snapshot(seated))['findings'] if f.get('person_id') == outsider}),
        'replacement': replacement['replacement_id'],
        'schedulers': [(result['status'], {row['participant']['person_id'] for row in result.get('additions', ())}) for result in results]}


@pytest.mark.parametrize('limit', ['duty', 'trainees'])
def test_a_rename_never_opens_the_duty_to_somebody_outside_the_programme(h, limit):
    """The limit is worth what it stops: every answer to "who may work it" is the same before the rename and after it."""
    outsider, member, lead = h.seed['people']
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.query(m.Membership).filter(m.Membership.person_id.in_((outsider, member))):
            row.category_id = h.seed['trainee_category']
    programme = h.configure('programmes', {'name': 'Limit programme', 'starts_on': '2020-01-01'})['record']['id']
    for person in (member, lead):
        h.configure('programme_memberships', {'person_id': person, 'programme_id': programme, 'starts_on': '2020-01-01', 'ends_on': '2030-01-01'})
    supervision = {'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': None}
    limits = ({'programme_required': True, 'required_programme_ids': [programme]} if limit == 'duty'
              else {'supervision': {**supervision, 'programme_required': True}})
    row = h.configure('assignment_types', {'name': 'Limited duty', 'starts_on': '2020-01-01', 'definition': {
        'purpose': 'staffed', 'requirements': [{'minimum': 3}], 'supervision': supervision, **limits}})['record']
    started = rotas(h, row['id'], 'Started before', lead, member, outsider)
    before = who_may_work(h, *started, member, outsider)
    # The third place stays open: the first scheduler says so, the second that the session's minimum cannot be met.
    assert before == {'candidates': {member: 'warn', outsider: 'blocked'}, 'check': ['NOT_ELIGIBLE'], 'replacement': None,
                      'schedulers': [('candidate_with_gaps', {member}), ('requirements_conflict', set())]}
    h.configure('assignment_types', sent('assignment_types', row, name='Limited duty, renamed', definition=without_limits(row['definition'])),
                row['id'], row['revision'])
    # A session keeps the limits from the day it was added, so one that is added now shows what the rename did to them.
    added = rotas(h, row['id'], 'Added after', lead, member, outsider)
    assert who_may_work(h, *added, member, outsider) == before
    assert who_may_work(h, *started, member, outsider) == before
