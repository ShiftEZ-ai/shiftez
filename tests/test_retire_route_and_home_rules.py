"""Backend API and tenancy tests for D-166: review-route retirement consequences and Home rule-changes reach."""
from __future__ import annotations

from datetime import date

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity, route


def _submitted(h, name='Submitted rota', start='2026-10-04', end='2026-10-11'):
    ws = h.shift(
        h.workspace(name, start, end),
        start=f'{start}T08:00:00+02:00',
        end=f'{start}T16:00:00+02:00',
    )['workspace']
    return h.lifecycle(ws, 'submit')['workspace']


def _swap_route(h, name='Swap review route', *, start='2026-10-01', end='2026-12-31',
                steps=None, activate=True):
    created = h.command('admin', 'review_route.create', {
        'name': name,
        'purpose': 'swap',
        'starts_on': start,
        'ends_on': end,
        'definition': {'schema_version': 1, 'steps': steps or [
            {'key': 'swap_review', 'label': 'Swap review', 'role': 'approver'},
        ]},
        'reason': 'Synthetic swap route',
    })['route']
    if not activate:
        return created
    return h.command('approver', 'review_route.activate', {
        'reason': 'Activate synthetic swap route',
    }, created['id'], created['revision'])['route']


def test_review_routes_retire_impact_lists_affected_rotas_and_replacement_requirement(h):
    identity(h, 'programme', ['programme_lead'])
    active = route(h, [{'key': 'clinical', 'label': 'Clinical review', 'role': 'approver'}],
                   start='2026-10-01', end='2026-12-31')

    # With no rotas under review, retire_impacts reports 0 affected rotas and replacement_required.
    reply = h.get('approver', '/api/review-routes')
    assert reply['routes'] == [active]
    impact = reply['retire_impacts'][active['id']]
    assert impact['affected_rotas'] == []
    assert impact['affected_rota_count'] == 0
    assert impact['in_use_as_swap_route'] is False
    assert impact['after_retirement'] == {
        'kind': 'replacement_required',
        'routes': [],
        'proposed_replacements': [],
    }

    # Add two affected rotas (one submitted, one approved awaiting publication) and a proposed replacement.
    sub = _submitted(h, 'October rota', '2026-10-04', '2026-10-11')
    app_ws = _submitted(h, 'November rota', '2026-11-01', '2026-11-08')
    app_ws = h.lifecycle(app_ws, 'approve', 'approver')['workspace']
    replacement = route(
        h,
        [{'key': 'prog', 'label': 'Programme review', 'role': 'programme_lead', 'approvals_required': 2}],
        start='2026-10-01',
        end='2026-12-31',
        activate=False,
    )

    reply = h.get('approver', '/api/review-routes')
    impact = reply['retire_impacts'][active['id']]
    assert impact['affected_rota_count'] == 2
    assert [(r['id'], r['name'], r['status']) for r in impact['affected_rotas']] == [
        (sub['id'], 'October rota', 'submitted'),
        (app_ws['id'], 'November rota', 'approved'),
    ]
    assert impact['after_retirement']['kind'] == 'replacement_required'
    assert impact['after_retirement']['proposed_replacements'] == [{
        'id': replacement['id'],
        'name': replacement['name'],
        'steps': [{'role': 'programme_lead', 'approvals_required': 2, 'label': 'Programme review'}],
    }]
    # Proposed routes are not retired and carry no retire_impacts entry.
    assert replacement['id'] not in reply['retire_impacts']


def test_swap_route_retire_impact_matches_subsequent_approval_authority(h):
    identity(h, 'programme', ['programme_lead'])
    swap_a = _swap_route(h, 'Swap route A', start='2026-10-01', end='2026-12-31')

    # No rota route and not selected in settings -> falls back to built-in independent approval.
    impact = h.get('approver', '/api/review-routes')['retire_impacts'][swap_a['id']]
    assert impact['in_use_as_swap_route'] is False
    assert impact['after_retirement']['kind'] == 'built_in'

    # Selected in Department settings -> blocked until cleared or switched.
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    base_settings = {
        'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': org['timezone'], 'week_start': org['week_start'],
        'reason': 'Configure swap review route',
    }
    saved = h.command('admin', 'department.settings', {**base_settings, 'swap_review_route_id': swap_a['id']},
                      dept['id'], org['revision'])
    impact = h.get('approver', '/api/review-routes')['retire_impacts'][swap_a['id']]
    assert impact['in_use_as_swap_route'] is True
    assert impact['after_retirement']['kind'] == 'blocked_swap_setting'

    # Switch settings to a second active swap route -> retiring Swap route A leaves Swap route B in charge.
    swap_b = _swap_route(h, 'Swap route B', start='2026-10-01', end='2026-12-31',
                         steps=[{'key': 'prog', 'label': 'Programme swap review', 'role': 'programme_lead'}])
    saved = h.command('admin', 'department.settings', {
        **base_settings, 'department_revision': saved['department']['revision'], 'swap_review_route_id': swap_b['id'],
    }, dept['id'], org['revision'])
    impact = h.get('approver', '/api/review-routes')['retire_impacts'][swap_a['id']]
    assert impact['in_use_as_swap_route'] is False
    assert impact['after_retirement'] == {
        'kind': 'route',
        'routes': [{'id': swap_b['id'], 'name': 'Swap route B',
                    'steps': [{'role': 'programme_lead', 'approvals_required': 1, 'label': 'Programme swap review'}]}],
        'proposed_replacements': [],
    }

    # Clear swap setting and activate a covering rota route -> swaps follow that active rota route.
    h.command('admin', 'department.settings', {
        **base_settings, 'department_revision': saved['department']['revision'], 'swap_review_route_id': None,
    }, dept['id'], org['revision'])
    rota_r = route(h, [{'key': 'prog', 'label': 'Programme rota review', 'role': 'programme_lead'}],
                   start='2026-10-01', end='2026-12-31')
    impact = h.get('approver', '/api/review-routes')['retire_impacts'][swap_a['id']]
    assert impact['after_retirement']['kind'] == 'route'
    assert [r['id'] for r in impact['after_retirement']['routes']] == [rota_r['id']]

    # Retire the covering rota route -> swaps in those dates now require a replacement route.
    h.command('approver', 'review_route.retire', {'reason': 'Retire rota route'}, rota_r['id'], rota_r['revision'])
    impact = h.get('approver', '/api/review-routes')['retire_impacts'][swap_a['id']]
    assert impact['after_retirement']['kind'] == 'replacement_required'


def test_home_rule_changes_names_multiple_rules_and_their_reach(h):
    rank = h.configure('categories', {'name': 'Junior Resident', 'short_code': 'JR', 'starts_on': '2020-01-01'})['record']
    clinic = h.configure('services', {'name': 'Acute Clinic', 'short_code': 'AC', 'starts_on': '2020-01-01'})['record']
    person_id = h.seed['people'][0]
    tag = h.configure('tags', {'name': 'night_team', 'labels': ['people']})['record']

    r1 = h.command('coordinator', 'policy.create', {
        'name': 'Night rest rule',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {'kind': 'min_rest', 'hours': 12},
            'scope': {'category_id': rank['id'], 'service_id': clinic['id']},
            'severity': 'mandatory',
        },
    })['record']

    # Single proposed rule: keeps deep link to the single proposal and reports its reach.
    item = next(i for i in h.get('approver', '/api/home')['attention'] if i['key'] == 'rules')
    assert item['count'] == 1
    assert item['link_target'] == '#rules?source=' + r1['id']
    assert item['sample'] == [{'name': 'Night rest rule', 'by': 'Coordinator · Demo'}]
    assert item['reach'] == 'Junior Resident · Acute Clinic'
    assert item['sample_reaches'] == ['Junior Resident · Acute Clinic']

    # Add 3 more proposed rules (person-scoped, tag-scoped catalogue rule, and clinic-scoped).
    h.command('coordinator', 'policy.create', {
        'name': 'Clinic cap rule',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {'kind': 'maximum_participants', 'maximum': 4},
            'scope': {'service_id': clinic['id']},
            'severity': 'mandatory',
        },
    })
    h.command('coordinator', 'policy.create', {
        'name': 'Personal rest rule',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {'kind': 'min_rest', 'hours': 14},
            'scope': {'person_id': person_id},
            'severity': 'mandatory',
        },
    })
    h.command('coordinator', 'policy.create', {
        'name': 'Tagged weekend rule',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {'kind': 'min_rest', 'hours': 16},
            'scope': {'conditions': {'match': 'all', 'conditions': [
                {'field': 'tags', 'op': 'any', 'values': [tag['id']]},
            ]}},
            'severity': 'mandatory',
        },
    })

    multi = next(i for i in h.get('approver', '/api/home')['attention'] if i['key'] == 'rules')
    assert multi['count'] == 4
    assert multi['link_target'] == '#rules?status=waiting'
    assert [row['name'] for row in multi['sample']] == [
        'Night rest rule', 'Clinic cap rule', 'Personal rest rule',
    ]
    assert multi['sample_reaches'] == [
        'Junior Resident · Acute Clinic',
        'Everyone · Acute Clinic',
        'Staff 01(test)',
    ]
    assert 'Junior Resident · Acute Clinic' in multi['reach']
    assert 'and 2 more' in multi['reach']

    # Adding a department-wide rule makes combined reach "Everyone".
    h.command('coordinator', 'policy.create', {
        'name': 'Department wide rule',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {'kind': 'maximum_participants', 'maximum': 5},
            'scope': {},
            'severity': 'mandatory',
        },
    })
    broad = next(i for i in h.get('approver', '/api/home')['attention'] if i['key'] == 'rules')
    assert broad['count'] == 5
    assert broad['reach'] == 'Everyone'


def test_retire_impact_and_home_rule_reach_preserve_organisation_isolation(h):
    my_route = route(h, start='2026-10-01', end='2026-12-31')
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name='Other Org', timezone='UTC', week_start=0)
        db.add(other_org)
        db.flush()
        other_dept = m.Department(organisation_id=other_org.id, name='Other Dept')
        db.add(other_dept)
        db.flush()
        other_user = m.Identity(
            issuer='local', subject='other-user',
            display_name='Other User',
        )
        db.add(other_user)
        db.flush()
        other_route = m.ReviewRoute(
            department_id=other_dept.id, name='Other org route', purpose='rota',
            starts_on=date(2026, 10, 1), ends_on=date(2026, 12, 31),
            definition={'schema_version': 1, 'steps': [{'key': 'r', 'label': 'Review', 'role': 'approver'}]},
            status='active', created_by=other_user.id, activated_by=other_user.id,
        )
        db.add(other_route)
        db.flush()
        other_ws = m.Workspace(
            department_id=other_dept.id, name='Secret other org rota',
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
            status='submitted', created_by=other_user.id, last_edited_by=other_user.id,
            review_snapshot={'schema_version': 1, 'route_id': my_route['id'], 'route_revision': 1,
                             'name': 'Cross tenant probe', 'mode': 'routine', 'steps': []},
        )
        db.add(other_ws)
        other_rank = m.Category(department_id=other_dept.id, name='Secret Rank', short_code='SR', starts_on=date(2020, 1, 1))
        db.add(other_rank)
        db.flush()
        other_policy = m.Policy(
            department_id=other_dept.id, name='Secret other org rule', kind='min_rest',
            starts_on=date(2020, 1, 1), status='proposed', owner='Other', source='Other',
            created_by=other_user.id,
            definition={'rule': {'kind': 'min_rest', 'hours': 11}, 'scope': {'category_id': other_rank.id},
                        'severity': 'mandatory'},
        )
        db.add(other_policy)

    routes_reply = h.get('approver', '/api/review-routes')
    assert routes_reply['retire_impacts'][my_route['id']]['affected_rota_count'] == 0
    assert 'Secret other org rota' not in str(routes_reply)
    assert other_route.id not in routes_reply['retire_impacts']

    home_reply = h.get('approver', '/api/home')
    assert not any(i['key'] == 'rules' for i in home_reply['attention'])
    assert 'Secret other org rule' not in str(home_reply)
    assert 'Secret Rank' not in str(home_reply)
