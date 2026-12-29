"""The rule reads ask each question once: the same answers, however many sessions, lines and pairs a rota has."""
from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import delete, event

from apps.api import models as m, snapshots
from apps.api.db import transaction
from packages.domain import conditions, rule_lines, rule_map as rules
from packages.domain.recurrence import usual_assignee_ids
from packages.domain.time import aware, local_midnight
from packages.domain.validation import every_day_all_day, within_dates
from tests.synthetic_departments import seed_synthetic
from tests.test_rule_lines import line, rule


def bounds(data):
    zone = data['organisation']['timezone']
    return [local_midnight(date.fromisoformat(str(data['workspace'][key])), zone) for key in ('starts_on', 'ends_on')]


def test_rule_map_places_a_rule_only_in_sessions_it_selects(h, monkeypatch):
    """A rule's dates are compared with the sessions its scope selects, and once per kind of session it does not."""
    data = seed_synthetic(h, 's').snapshot()
    result = rules.rule_map(data)
    compared = Counter()
    kept = []  # Keeps identities apart.
    monkeypatch.setattr(rules, 'within_dates', lambda item, *rest: (
        kept.append(item), compared.update([id(item)]), within_dates(item, *rest))[-1])
    assert rules.rule_map(data) == result
    # A clock or a handover pairing drops selected sessions only after their dates are compared.
    copies = {id(item): item for item in kept if 'definition' in item and every_day_all_day(item['definition']['scope'])
              and item['definition']['rule']['kind'] not in {'handover_overlap', 'restriction'}}
    kinds = {(tuple(shift['service_ids']), shift['location_id'], shift['assignment_type_id'], usual_assignee_ids(shift))
             for shift in data['shifts']}
    sessions = {rule['id']: len(rule['sessions']) for rule in result['rules']}
    assert min(sessions.values()) + len(kinds) < len(data['shifts'])
    assert copies and all(compared[key] <= 1 + len(kinds) + sessions.get(copy['id'], len(data['shifts']))
                          for key, copy in copies.items())


def test_rule_map_reads_the_stored_check_once(h):
    department = seed_synthetic(h, 's')
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))  # As after a release: the check's stored stamp is gone too.
    loads = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        if statement.startswith('SELECT workspaces.validation '):
            loads.append(statement)
    url = f"/api/workspaces/{department.receipt['workspace']['id']}/rule-map"
    event.listen(h.app.state.engine, 'before_cursor_execute', capture)
    try:
        h.get('approver', url)
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', capture)
    assert len(loads) == 1


def test_session_rules_index_each_rule_once(h, monkeypatch):
    department = seed_synthetic(h, 's')
    data = department.snapshot()
    # Pick a clinic session whose workload rules have outranking lines, so selector indexing runs
    # even when non-matching sessions short-circuit before reading rule lines.
    clinic_services = {sid for sid, svc in data['services'].items() if svc['name'] == 'Fixture clinic 1'}
    shift = next(s for s in data['shifts'] if set(s['service_ids']) & clinic_services)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Assignment(shift_id=shift['id'], person_id=pid, start=datetime.fromisoformat(shift['start']),
                                end=datetime.fromisoformat(shift['end'])) for pid in sorted(data['people'])[:3])
    read, real = [], rule_lines.source_lines
    monkeypatch.setattr(rule_lines, 'source_lines', lambda policy: read.append(policy) or real(policy))
    reply = h.get('approver', f"/api/workspaces/{data['workspace']['id']}/shifts/{shift['id']}/rules")
    assert len(reply['people']) == 3 and all(row['rules'] for row in reply['people'])
    assert read and max(Counter(map(id, read)).values()) == 1


def test_session_rules_give_every_person_the_same_reading(h, monkeypatch):
    """Quota rules with a blank strength read many possible duties: the first people must not use up the last ones' share."""
    data = seed_synthetic(h, 's').snapshot()
    workspace, session = data['workspace'], data['shifts'][0]
    people, skill = sorted(data['people'])[:3], sorted(data['capabilities'])[0]
    clinics = [key for key, row in sorted(data['services'].items()) if row['department_id'] == workspace['department_id']][:3]
    day = aware(session['start']).date()
    window = {'starts_on': str(day - timedelta(days=2)), 'ends_on': str(day + timedelta(days=12))}

    def least(value, level):
        return {'min': {'value': value, 'level': level}}
    rules = [rule('workload_limit', line(numbers=least(1, 'high'), **window),
                  line(numbers=least(2, 'low'), who={'conditions': [{'field': 'capability_ids', 'values': [skill]}]}, **window),
                  line(numbers=least(3, None), who={'conditions': [{'field': 'person_ids', 'values': people}]}, **window),
                  department_id=workspace['department_id'], starts_on='2020-01-01', name=name) for name in ('Quota A', 'Quota B')]
    for item in rules:
        item['definition']['rule'].update(catalogue_version=2, settings={'block_quota': {'metric': 'duties'}})
    read = snapshots.domain_snapshot

    def with_clinic_skills(*args, **options):
        found = read(*args, **options)
        return {**found, 'policies': rules,
                'types': {key: {**row, 'definition': {**row['definition'], 'allow_shared_services': True}}
                          for key, row in found['types'].items()},
                'grants': [{'person_id': person, 'department_id': workspace['department_id'], 'capability_id': skill, 'service_id': clinic,
                            'starts_on': f'2020-01-0{n}', 'ends_on': None, 'revoked': False}
                           for person in people for n, clinic in enumerate(clinics, 1)],
                'shifts': [{**row, 'participants': [{'person_id': person, 'start': row['start'], 'end': row['end']} for person in people]}
                           if row['id'] == session['id'] else row for row in found['shifts']]}
    monkeypatch.setattr(snapshots, 'domain_snapshot', with_clinic_skills)
    duties, possible = [], conditions._scope_duty_contexts

    def counted(*args, **options):
        for duty in possible(*args, **options):
            duties.append(duty)
            yield duty
    monkeypatch.setattr(conditions, '_scope_duty_contexts', counted)
    url = f"/api/workspaces/{workspace['id']}/shifts/{session['id']}/rules"
    expected = h.get('approver', url)
    assert [len(person['rules']) for person in expected['people']] == [2, 2, 2] and len(duties) > 2
    monkeypatch.setattr(conditions, 'SCOPE_CONTEXT_BUDGET', len(duties) // 2)  # Enough for one person, not for all three.
    assert h.get('approver', url) == expected
