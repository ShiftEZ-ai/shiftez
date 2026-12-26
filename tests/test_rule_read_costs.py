"""The rule reads ask each question once: the same answers, however many sessions, lines and pairs a rota has."""
from collections import Counter
from datetime import date, datetime

from sqlalchemy import delete, event

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import rule_lines, rule_map as rules
from packages.domain.recurrence import usual_assignee_ids
from packages.domain.time import local_midnight
from packages.domain.validation import every_day_all_day, within_dates
from tests.synthetic_departments import seed_synthetic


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
    shift = data['shifts'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Assignment(shift_id=shift['id'], person_id=pid, start=datetime.fromisoformat(shift['start']),
                                end=datetime.fromisoformat(shift['end'])) for pid in sorted(data['people'])[:3])
    read, real = [], rule_lines.source_lines
    monkeypatch.setattr(rule_lines, 'source_lines', lambda policy: read.append(policy) or real(policy))
    reply = h.get('approver', f"/api/workspaces/{data['workspace']['id']}/shifts/{shift['id']}/rules")
    assert len(reply['people']) == 3 and all(row['rules'] for row in reply['people'])
    assert read and max(Counter(map(id, read)).values()) == 1
