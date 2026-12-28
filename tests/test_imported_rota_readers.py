"""The routes about an imported rota: who opens them, before and after something is recorded for a person on it."""
from datetime import date
import json

from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api import models as m
from apps.api.db import transaction
from .conftest import TEST_PASSWORD
from .governance_support import identity, second_department
from .test_score_check import acknowledge_missing, change, csv_upload, decide, gap_for

NOTE = 'Synthetic note'
ROLES = ('admin', 'coordinator', 'approver', 'auditor', 'credentialer', 'programme_lead', 'staff', 'elsewhere')
TEAM = {'admin', 'coordinator', 'approver', 'auditor', 'programme_lead'}
OPEN = {'/api/benchmark': TEAM, '/api/benchmarks/{id}': TEAM,
        '/api/score-imports/{id}': {'admin', 'coordinator'}, '/api/score-imports/{id}/check': {'admin', 'coordinator'},
        '/api/score-imports/{id}/matches': {'admin', 'coordinator'}}
RECORDS = (('2026-10-05', '09:00', '10:00'), ('2026-10-12', '08:00', '12:00'))  # a part of a duty, a whole one


def test_an_imported_rota_is_read_by_its_planners_only(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Department).values(score_check_enabled=True))
    reader, colleague, third = h.seed['people'][:3]
    names = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
    identity(h, 'elsewhere', ['staff'], person=third)
    for name in ROLES:
        if name not in h.seed['identities']:
            identity(h, name, [name])
    other = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['elsewhere'], department_id=other, role='coordinator',
                             starts_on=date(2020, 1, 1)))
    signed = TestClient(h.app, base_url=h.settings.public_origin, headers={'origin': h.settings.public_origin})
    assert signed.post('/auth/login', json={'username': 'elsewhere', 'password': TEST_PASSWORD,
                                            'department_id': h.seed['department_id']}).status_code == 200
    h.clients['elsewhere'] = signed
    batch = csv_upload(h, [[names[who], '2026-10-05', 'Clinical review session', 'Continuity clinic', '08:00', '12:00']
                           for who in (reader, colleague)], starts_on='2026-10-04', ends_on='2026-10-11')['batch']
    batch = decide(h, batch, gap_for(batch, 'Continuity clinic'), 'confirm', location_id=h.seed['locations'][0])
    saved = change(h, acknowledge_missing(h, batch), 'save')
    rota = saved['workspace']['id']
    assert colleague in json.dumps(h.detail(saved['workspace'])['shifts'])
    # A second upload of the same rows stays open: its check still matches names to people.
    waiting = csv_upload(h, [[names[colleague], '2026-10-12', 'Clinical review session', 'Continuity clinic', '08:00', '12:00']],
                         starts_on='2026-10-11', ends_on='2026-10-18')['batch']['id']
    compared = h.command('coordinator', 'score_check.benchmark', {'workspace_ids': [rota]})['benchmark']['id']
    urls = {'/api/benchmark': [('/api/benchmark', {'workspace': rota})], '/api/benchmarks/{id}': [(f'/api/benchmarks/{compared}', {})],
            '/api/score-imports/{id}': [(f'/api/score-imports/{i}', {}) for i in (batch['id'], waiting)],
            '/api/score-imports/{id}/check': [(f'/api/score-imports/{i}/check', {}) for i in (batch['id'], waiting)],
            '/api/score-imports/{id}/matches': [(f'/api/score-imports/{i}/matches', {}) for i in (batch['id'], waiting)]}

    def read():
        for name in ROLES:
            for path, each in urls.items():
                for url, params in each:
                    reply = h.client(name).get(url, params=params)
                    assert (reply.status_code == 200) == (name in OPEN[path]), (name, path, reply.status_code)
                    assert NOTE not in reply.text, (name, path)
                    if reply.status_code != 200:
                        assert reply.json()['error']['details'] is None, (name, path, reply.text)

    read()
    for day, start, end in RECORDS:
        h.command('coordinator', 'availability.record', {'person_id': colleague, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
                  'start': f'{day}T{start}:00+02:00', 'end': f'{day}T{end}:00+02:00', 'private_reason': NOTE})
        read()
