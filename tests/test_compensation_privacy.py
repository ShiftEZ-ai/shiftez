"""Compensation settings are private even on otherwise shared planning and catalogue reads."""
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_date_sets_api import date_set
from .test_mandatory_compensation import contract, duty
from .unit_seed import fast_lifecycle, fast_publish, fast_workspace


def bulk_views(h, role, collection, ident):
    selection = {'collection': collection, 'include_ids': [ident]}
    client = h.client(role)
    rows = client.post('/api/bulk/rows', json={'selection': selection})
    sample = client.post('/api/bulk/resolve', json=selection)
    assert rows.status_code == sample.status_code == 200
    return {'rows': rows.json()['rows'][0], 'sample': sample.json()['sample'][0]}


@pytest.mark.parametrize('role', ['programme_lead', 'credentialer'])
def test_type_terms_require_team_publication_access(h, role):
    if role == 'programme_lead':
        identity(h, role, [role])
    dates = date_set(h)
    old, new = contract(dates, 12500), contract(dates, 15000)
    typ = h.configure('assignment_types', duty(mandatory_compensation=old))['record']
    h.configure('assignment_types', duty(mandatory_compensation=new), typ['id'], typ['revision'])
    path = f"/api/catalogues/assignment_types/{typ['id']}/history"

    def views(reader):
        rows = h.get(reader, '/api/catalogues?include=assignment_types')['assignment_types']
        first, second = h.get(reader, path)['versions']
        return {'catalogue': next(row for row in rows if row['id'] == typ['id']),
                'first': first['snapshot'], 'second': second['snapshot'],
                **bulk_views(h, reader, 'assignment_types', typ['id'])}

    for reader in ('admin', 'coordinator'):
        for name, row in views(reader).items():
            assert row['definition']['mandatory_compensation'] == (old if name == 'first' else new)
    restricted = views(role)
    assert all(row['id'] == typ['id'] and row['definition']['purpose'] == 'staffed' for row in restricted.values())
    assert [name for name, row in restricted.items() if 'mandatory_compensation' in row['definition']] == []


def test_named_duties_hide_terms_without_team_publication_access(h):
    identity(h, 'programme_lead', ['programme_lead'])
    terms = contract(date_set(h), 13500)
    typ = h.configure('assignment_types', duty(mandatory_compensation=terms))['record']
    rota = h.shift(fast_workspace(h), typ=typ['id'])['workspace']
    pub = fast_publish(h, rota)['publication_id']
    window = 'start=2026-10-04&end=2026-10-11'
    workspace = '/api/workspaces/' + rota['id']
    amendment = fast_workspace(h, 'Cancellation', base=pub)
    copied, = h.detail(amendment)['shifts']
    h.command('coordinator', 'shift.action', {'workspace_id': amendment['id'], 'shift_ids': [copied['id']],
              'action': 'cancel', 'reason': 'Synthetic cancellation'}, revision=amendment['revision'])

    def views(reader):
        session, = h.get(reader, '/api/schedule/sessions?' + window)['shifts']
        full, = h.get(reader, workspace)['shifts']
        part, = h.get(reader, workspace + '/parts?part=shifts&' + window)['items']
        draft = h.get(reader, '/api/workspaces/' + amendment['id'])
        diff, = draft['change_diff']['sessions']
        compared, = h.get(reader, workspace + '/compare?other_id=' + amendment['id'])['changes']
        return {'session': session, 'full': full, 'part': part, 'draft': draft['shifts'][0],
                'before': diff['before'], 'after': diff['after'],
                'compared_before': compared['before'], 'compared_after': compared['after'],
                **bulk_views(h, reader, 'sessions', session['id'])}

    for row in views('coordinator').values():
        assert row['type_snapshot']['definition']['mandatory_compensation'] == terms
    admin, = h.get('admin', '/api/schedule/sessions?' + window)['shifts']
    assert admin['type_snapshot']['definition']['mandatory_compensation'] == terms
    restricted = views('programme_lead')
    assert restricted['session']['participants'][0]['person_id'] == h.seed['people'][0]
    assert all(row['type_snapshot']['name'] == typ['name'] for row in restricted.values())
    assert [name for name, row in restricted.items()
            if 'mandatory_compensation' in row['type_snapshot']['definition']] == []
    h.get('programme_lead', f'/api/reports/{pub}?format=compensation', status=403)


@pytest.mark.parametrize('kind', ['workspace.approve', 'workspace.reopen'])
def test_amendment_receipt_uses_current_reader_permissions(h, kind):
    reviewer = identity(h, 'reviewer', ['approver', 'programme_lead'])
    terms = contract(date_set(h), 15000)
    typ = h.configure('assignment_types', duty(mandatory_compensation=terms))['record']
    pub = fast_publish(h, h.shift(fast_workspace(h), typ=typ['id'])['workspace'])['publication_id']
    draft = fast_workspace(h, 'Additional duty', base=pub)
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', typ=typ['id'])['workspace']
    submitted = fast_lifecycle(h, draft, 'submit')['workspace']
    key = str(uuid4())

    def send():
        return h.command('reviewer', kind, {'reason': 'Independent review'}, submitted['id'],
                         submitted['revision'], key=key, hydrate_validation=False)

    def definition(reply):
        change, = reply['change_diff']['sessions']
        assert change['after']['type_snapshot']['name'] == typ['name']
        return change['after']['type_snapshot']['definition']

    assert definition(send())['mandatory_compensation'] == terms
    assert definition(h.committed('reviewer', key))['mandatory_compensation'] == terms
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == reviewer,
                  m.RoleBinding.role == 'approver')).revoked = True
    assert 'mandatory_compensation' not in definition(h.committed('reviewer', key))
    assert 'mandatory_compensation' not in definition(send())
