"""A weekly regular-only maximum of one duty counts saved regular work, never a valid offered overtime duty."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.conditions import active_rules
from packages.domain.time import aware
from packages.domain.validation import workload_selected
from tests.test_overtime_volunteer import decide, offer, offer_rule

REGULAR = ('2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
OVERTIME = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
SECOND = ('2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')


def _save(h, w, window, person, overtime, status=200):
    start, end = window
    return h.shift(w, start=start, end=end, status=status,
                   people=[{'person_id': person, 'start': start, 'end': end, 'overtime': overtime}])


def test_weekly_regular_only_maximum_one_counts_saved_regular_work_not_offered_overtime(h):
    person = h.seed['people'][0]
    offer_rule(h, volunteer_required=True)
    assert decide(h, offer(h)['record'])['record']['status'] == 'approved'
    cap = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'include_overtime': False},
                   {'person_id': person})

    regular = _save(h, h.workspace(), REGULAR, person, False)
    extra = _save(h, regular['workspace'], OVERTIME, person, True)
    saved = {regular['shift_id']: False, extra['shift_id']: True}
    w = extra['workspace']

    with transaction(h.app.state.engine) as db:
        rows = db.scalars(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id)
                          .where(m.Shift.workspace_id == w['id'])).all()
        persisted = {row.shift_id: (row.id, row.person_id, row.overtime) for row in rows}
    assert {key: value[1:] for key, value in persisted.items()} == {
        key: (person, overtime) for key, overtime in saved.items()}

    reloaded = h.detail(w)
    assert {s['id']: [(p['id'], p['person_id'], p['overtime']) for p in s['participants']]
            for s in reloaded['shifts']} == {key: [value] for key, value in persisted.items()}
    current = reloaded['workspace']
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check the saved synthetic week'},
                        current['id'], current['revision'])['workspace']['validation']
    assert not [f for f in checked['findings'] if f.get('rule_id') == cap['id']], checked['findings']

    data = h.snapshot(w)
    [policy] = [p for p in active_rules(data['policies'], context=data) if p['id'] == cap['id']]
    entries = [(s, p, aware(p['start']), aware(p['end'])) for s in data['shifts'] for p in s['participants']]
    counted, unknown = workload_selected(data, policy, person, entries)
    assert [s['id'] for s, *_ in counted] == [regular['shift_id']] and unknown == []

    # Draft saves defer workload limits to the rota check; the mandatory cap then blocks the rota, never relaxes.
    second = _save(h, h.detail(w)['workspace'], SECOND, person, False)
    check = second['workspace']['validation']
    breaches = [f for f in check['findings'] if f.get('rule_id') == cap['id']]
    assert [(f['code'], f['severity'], f['person_id'], f['shift_id'], f['start'], f['end'],
             f['detail']['actual'], f['detail']['maximum'], f['detail']['rule_severity']) for f in breaches] == [
        ('MAX_DUTIES', 'error', person, regular['shift_id'], '2026-10-03T22:00:00+00:00',
         '2026-10-10T22:00:00+00:00', 2, 1, 'mandatory')]
    assert check['valid'] is False
    refused = h.lifecycle(second['workspace'], 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert [(f['code'], f['rule_id'], f['detail']['actual']) for f in refused['details']['findings']
            if f.get('rule_id') == cap['id']] == [('MAX_DUTIES', cap['id'], 2)]
    assert h.detail(w)['workspace']['status'] == 'draft'
