"""A setting that a form does not know is left out of its save. Leaving it out never changes it: who may work a duty type
stays limited, a contact type stays without its call action. An explicit value, and Undo, still change it."""
from packages.contracts import schemas as s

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
