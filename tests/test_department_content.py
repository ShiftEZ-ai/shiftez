from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import BILLING_ROLE, DepartmentContentInput, DepartmentContentPage, PERMISSIONS, ROLE_NAMES

from .governance_support import identity, second_department

MANAGER_ONLY = {'audience', 'sent_outbox_id', 'receipts_checked_on', 'last_reminded_at', 'reminder_empty_checked_on',
                'also_email', 'email_sender', 'email_sender_identity_id', 'receipts'}
READER_FIELDS = {'id', 'revision', 'created_at', 'department_id', 'name', 'description', 'kind', 'url', 'starts_on',
                 'ends_on', 'active', 'importance', 'receipt', 'acknowledgement_required'}


def test_staff_sees_current_department_content_but_cannot_edit(h):
    for name, end in [('Current notice', None), ('Expired notice', '2021-01-01')]:
        h.configure('department_content', {'name': name, 'description': 'Departmental information',
            'starts_on': '2020-01-01', 'ends_on': end})
    items = h.get('staff', '/api/content')['items']
    assert [r['name'] for r in items] == ['Current notice']
    h.configure('department_content', {'name': 'Unauthorised', 'starts_on': '2020-01-01'}, role='staff', status=403)
    with pytest.raises(ValueError, match='HTTP'):
        DepartmentContentInput(name='Unsafe link', starts_on='2020-01-01', kind='link', url='javascript:alert(1)')


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_only_content_managers_receive_audience_and_delivery_details(h):
    everyone = h.configure('department_content', {'name': 'For everyone', 'description': 'Synthetic text',
        'starts_on': '2020-01-01', 'importance': 'must_acknowledge'}, role='coordinator')['record']
    narrow = h.configure('department_content', {'name': 'For reviewers', 'starts_on': '2020-01-01',
        'audience': {'roles': ['approver', 'coordinator']}, 'also_email': True}, role='coordinator')['record']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.DepartmentContent, narrow['id']).email_sender = 'smtp'
    readers = {role: [role] for role in ROLE_NAMES} | {'staff_and_coordinator': ['staff', 'coordinator']}
    managers = {name for name, roles in readers.items() if set(roles) & set(PERMISSIONS['catalogue.department'])}
    assert managers == {'admin', 'coordinator', 'staff_and_coordinator'}
    for name, roles in readers.items():
        if name not in h.seed['identities']:
            identity(h, name, roles)
        response = h.client(name).get('/api/content')
        if name == BILLING_ROLE:
            assert response.status_code == 403 and response.json()['error']['code'] == 'FORBIDDEN', response.text
            assert everyone['id'] not in response.text and narrow['id'] not in response.text
            continue
        assert response.status_code == 200, (name, response.text)
        DepartmentContentPage.model_validate_json(response.content, strict=True, extra='forbid')
        items = {row['id']: row for row in response.json()['items']}
        # The audience alone still decides who sees a notice here, managers included.
        reached = bool({'approver', 'coordinator'} & set(roles))
        assert (everyone['id'] in items, narrow['id'] in items) == (True, reached), name
        for row in items.values():
            assert row.keys() == READER_FIELDS | (MANAGER_ONLY if name in managers else set()), name
        assert items[everyone['id']]['description'] == 'Synthetic text'
        assert items[everyone['id']]['acknowledgement_required'] is True
        if name in managers and reached:
            row = items[narrow['id']]
            assert (row['audience']['roles'], row['also_email'], row['email_sender']) == (
                ['approver', 'coordinator'], True, 'smtp')

    # The editor's list and "who has read it" stay complete for the people who manage the notice.
    edited, = [row for row in h.get('coordinator', '/api/catalogues')['department_content'] if row['id'] == narrow['id']]
    assert MANAGER_ONLY <= edited.keys() and edited['audience']['roles'] == ['approver', 'coordinator']
    path = f"/api/content/{narrow['id']}/receipts"
    assert h.get('coordinator', path)['counts']['audience'] == 3
    h.get('staff', path, status=403)
    h.get('approver', path, status=403)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_managing_content_elsewhere_reveals_nothing_here(h):
    own = h.configure('department_content', {'name': 'Synthetic notice', 'starts_on': '2020-01-01'},
                      role='coordinator')['record']
    second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        organisation = m.Organisation(name='Synthetic other organisation')
        db.add(organisation)
        db.flush()
        department = m.Department(organisation_id=organisation.id, name='Synthetic other organisation department')
        db.add(department)
        db.flush()
        foreign = m.DepartmentContent(department_id=department.id, name='Synthetic foreign notice', starts_on=date(2020, 1, 1))
        db.add(foreign)
        db.flush()
        foreign_id, foreign_department = foreign.id, department.id
    identity(h, 'foreign_admin', ['admin'], department=foreign_department)
    assert h.get('separate-admin', '/api/content')['items'] == []
    assert [row['id'] for row in h.get('foreign_admin', '/api/content')['items']] == [foreign_id]
    for role in ('staff', 'coordinator'):
        assert [row['id'] for row in h.get(role, '/api/content')['items']] == [own['id']]
    for manager in ('separate-admin', 'foreign_admin'):
        h.get(manager, f"/api/content/{own['id']}/receipts", status=404)
