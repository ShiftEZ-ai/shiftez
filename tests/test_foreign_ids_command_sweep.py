"""Every id in every valid command, replaced one at a time by a neighbour's real id of the same kind.

Each request of api_command_cases.py, and the fuller ones of RICH below, is sent by its rightful actor with one id
changed to the matching record of another organisation, or of a sibling department where the actor holds no role. The
answer must be the one for an id that exists nowhere, word for word, and no stored record may change: a command can then
neither write to, point at, nor learn about the neighbour's data. The neighbour's record is an exact copy of the one the
request names (same revision, state and dates), so nothing but its owner can explain a refusal.

Not covered: the kinds of UNEXERCISED_COMMAND_KINDS (api_command_sweep.py); team leads and staffing combinations, which only
the rule catalogue may write (rule.propose:lines checks the same references); ranked fair turns, switched off in this version;
handover_overlap, allocation_overtime and absence_closure rules; and ids of a kind the request builders below never fill in.
"""
from datetime import date
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import String, UniqueConstraint, insert, select, update

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.contracts.tenancy import TABLES

from .api_command_cases import CASES, REASON, Change, at, bare, dates, draft, two_sessions
from .api_command_sweep import request_body
from .api_refusal_sweep import (ATTEMPT_RECORDS, RECEIPTS, changed, headers, named_records, neighbours_of, prepared,  # noqa: F401
                                stored, worlds)  # noqa: F401

SCOPES = ('organisation', 'sibling')
# The checks are the application's own on either database, and the other command sweeps run every kind on both.
SQLITE = pytest.mark.parametrize('worlds', ['sqlite'], indirect=True)

# (case, table, field) that is not refused, for an unknown id just as for a neighbour's; none of them reads or writes the record.
NOT_REFUSED = {
    ('bulk.stage', 'people', 'person_id'): "Kept as text in the caller's own staged list; bulk.apply refuses it",
    ('department_content.seen', 'department_content', 0): 'An id that is no longer on the page is skipped',
    ('tag.members', 'people', 'id'): 'Taking out a record that is not in the tag does nothing; additions are checked in tag.members:* and catalogue.create:tags',
    ('bulk.apply:tag.members', 'people', 'id'): 'The same',
    ('workspace.reconcile_closures', 'workspaces', 'target_id'): 'Only payload.workspace_id is read',
    **{(kind, table, 'id'): 'An Undo skips a record that is no longer there, and removes nothing' for kind, table in (
        ('eligibility.undo_create', 'eligibilities'), ('grant.undo_create', 'capability_grants'),
        ('bulk.apply:eligibility.undo_create', 'eligibilities'))},
    **{(kind, table, 0): 'A saved filter value is only compared with rows its reader may see; it opens no record' for kind, table in (
        ('table_view.create:conditions', 'categories'), ('table_view.create:conditions', 'people'),
        ('table_view.create:fairness', 'categories'), ('table_view.create:fairness', 'assignment_types'))},
}
# Requests that name no stored record. Any other request must name one, so a case cannot quietly stop testing anything.
NAMES_NO_RECORD = set('''absence_report.settings account.end_other_sessions ai_provider.enabled
    billing.details.save billing.plan.choose billing.plan.save billing.provider.save
    billing.settings.save
    branding.undo branding.update
    catalogue.create catalogue.create:people email.microsoft.connect email.microsoft.disconnect event_types.import_defaults
    feedback.create integration.github.connect integration.github.disconnect integration.github.test notification.ack_all
    policy.create policy.create:max_hours push.subscribe pwa.provider.resume pwa.system.update review_route.create
    rule.acknowledge rule.catalogue.check rule.migrate_to_catalogue rule.propose rule.unacknowledge staff_import.preview
    table_view.create table_view.set_tabs workspace.archive_due workspace.create'''.split())
# One organisation shares its sign-ins, so a sibling department is told who may change one (SHARED_SIGN_IN, api_command_sweep.py).
SHARED_SIGN_INS = {(kind, 'sibling', 'identities') for kind in (
    'account.end_sessions', 'account.resend', 'account.reset_link', 'account.revoke_invite', 'account.test_classification',
    'identity.disable', 'identity.enable', 'identity.link_person')}
# An event or announcement may name anyone in the organisation (services/events.py:check_audience), and nobody outside it.
SHARED_PEOPLE = {(kind, 'sibling', 'people') for kind in (
    'catalogue.create:department_content', 'catalogue.create:event_types', 'catalogue.create:events')}

# The installation offers these to every organisation, so no neighbour owns one.
SHARED_BY_ALL = {'billing_plans'}

# ---- Requests with every optional id filled in: named kind:what ----

RICH = {}
DATES = {'starts_on': date(2020, 1, 1)}
FROM = {'starts_on': '2026-10-01'}


def rich(*names):
    def register(build):
        RICH.update(dict.fromkeys(names, build))
        return build
    return register


def records(h):
    """One record of every kind a request can name, in this department."""
    made = SimpleNamespace(person=h.seed['people'][0], second=h.seed['people'][1], service=h.seed['services'][0],
                           location=h.seed['locations'][0], type=h.seed['type'], skill=h.seed['capability'], tags={})
    with transaction(h.app.state.engine, write=True) as db:
        def add(cls, **values):
            row = cls(department_id=h.seed['department_id'], **values)
            db.add(row)
            db.flush()
            return row.id
        for label in ('people', 'services', 'locations', 'assignment_types', 'programmes', 'events'):
            made.tags[label] = add(m.Tag, name='Synthetic ' + label, labels=[label])
        made.rank = add(m.Category, name='Synthetic rank', **DATES)
        made.place_type = add(m.LocationType, name='Synthetic place type', **DATES)
        made.calendar = add(m.OperatingCalendar, name='Synthetic calendar', definition={'schema_version': 1, 'timezone': 'UTC'}, **DATES)
        made.pool = add(m.ResourcePool, name='Synthetic pool', capacity=9, **DATES)
        made.programme = add(m.Programme, name='Synthetic programme', **DATES)
        for person in (made.person, made.second):
            add(m.ProgrammeMembership, person_id=person, programme_id=made.programme, ends_on=date(2030, 1, 1), **DATES)
        made.cohort = add(m.Cohort, name='Synthetic cohort', programme_id=made.programme, ends_on=date(2030, 1, 1), **DATES)
        made.rotation = add(m.RotationType, name='Synthetic rotation type', **DATES)
        made.entry = add(m.ProgrammeCalendarEntry, programme_id=made.programme, name='Synthetic break', kind='academic_block',
                         starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1))
        made.event_type = add(m.EventType, name='Synthetic event type', **DATES)
        made.leave = add(m.LeaveType, name='Synthetic leave', short_code='SYN')
        made.template = add(m.RotationTemplate, name='Synthetic template', programme_id=made.programme,
                            blocks=[{'rotation_type_id': made.rotation, 'service_id': made.service, 'length': 1, 'unit': 'months'}])
    made.holidays = dates(h)[0]['id']
    return made


def tree(**fields):
    return {'match': 'all', 'conditions': [{'field': key, 'op': 'any', 'values': value} for key, value in fields.items()]}


def who(r):
    return tree(person_ids=[r.person, r.tags['people']], category_ids=[r.rank], capability_ids=[r.skill],
                programme_ids=[r.programme, r.tags['programmes']], rotation_type_ids=[r.rotation], cohort_ids=[r.cohort],
                eligible_service_ids=[r.service])


def where(r):
    return tree(service_ids=[r.service, r.tags['services']], location_ids=[r.location, r.tags['locations']],
                assignment_type_ids=[r.type, r.tags['assignment_types']], usual_assignee_ids=[r.person], date_set_ids=[r.holidays])


def audience(r):
    return {'person_ids': [r.person], 'category_ids': [r.rank], 'service_ids': [r.service], 'programme_ids': [r.programme],
            'capability_ids': [r.skill], 'where': tree(person_ids=[r.second, r.tags['people']], service_ids=[r.tags['services']])}


CATALOGUE = {
    'operating_calendars': lambda r: {'definition': {'timezone': 'UTC', 'date_set_rules': [{'date_set_id': r.holidays}]}},
    'resource_pools': lambda r: {'capacity': 1, 'location_id': r.location, 'calendar_id': r.calendar},
    'services': lambda r: {'calendar_id': r.calendar},
    'locations': lambda r: {'location_type_id': r.place_type, 'parent_id': r.location, 'calendar_id': r.calendar},
    'assignment_types': lambda r: {'definition': {'allowed_category_ids': [r.rank], 'allowed_location_type_ids': [r.place_type],
        'required_programme_ids': [r.programme], 'resources': [{'resource_pool_id': r.pool, 'units': 1}],
        'requirements': [{'from_minute': 0, 'to_minute': 60, 'minimum': 1, 'maximum': 3, 'capabilities': [{'capability_id': r.skill, 'minimum': 1}]}],
        'supervision': {'trainee_category_ids': [r.rank], 'capability_id': r.skill, 'trainees_per_supervisor': 2},
        }},
    'cohorts': lambda r: {'programme_id': r.programme, 'ends_on': '2027-01-01'},
    'programme_memberships': lambda r: {'person_id': r.person, 'programme_id': r.programme, 'starts_on': '2035-01-01', 'ends_on': '2036-01-01'},
    'mentorships': lambda r: {'person_id': r.person, 'mentor_id': r.second, 'programme_id': r.programme,
                              'assignment_type_ids': [r.type], 'service_ids': [r.service]},
    'programme_calendar_entries': lambda r: {'programme_id': r.programme, 'kind': 'break', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'},
    'rotations': lambda r: {'person_id': r.person, 'cohort_id': r.cohort, 'rotation_type_id': r.rotation, 'service_id': r.service,
                            'mentor_id': r.second, 'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
    'rotation_templates': lambda r: {'programme_id': r.programme, 'blocks': [{'rotation_type_id': r.rotation, 'service_id': r.service}]},
    'recurring_series': lambda r: {'assignment_type_id': r.type, 'location_id': r.location, 'definition': {'anchor': '2026-10-04',
        'timezone': 'Europe/Berlin', 'service_ids': [r.service], 'default_person_ids': [r.person], 'attributes': {},
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}]}},
    'department_content': lambda r: {'audience': audience(r), 'notify': False},
    'event_types': lambda r: {'default_audience': audience(r), 'default_tag_ids': [r.tags['events']]},
    'events': lambda r: {'event_type_id': r.event_type, 'heading': 'Synthetic event', 'start': at(6), 'end': at(6, '09:00'),
                         'location_id': r.location, 'organiser_ids': [r.person], 'presenter_ids': [r.second],
                         'audience': audience(r), 'tag_ids': [r.tags['events']]},
}


@rich(*('catalogue.create:' + kind for kind in CATALOGUE))
def _(h, name):
    kind = name.split(':')[1]
    value = {'name': 'Synthetic new record', 'starts_on': '2020-01-01', **CATALOGUE[kind](records(h))}
    allowed = s.CATALOGUE_SCHEMAS[kind].model_fields
    return Change('admin', {'catalogue': kind, 'reason': REASON, 'value': {key: item for key, item in value.items() if key in allowed}})


RULES = {
    'max_hours': lambda r: {'hours': 12, 'window_days': 7},
    'rest_after_duty_run': lambda r: {'run_days': 3, 'hours': 24, 'assignment_type_ids': [r.type]},
    'max_consecutive_duty_days': lambda r: {'maximum': 3, 'assignment_type_ids': [r.type]},
    'shift_succession': lambda r: {'mode': 'avoid', 'from_type_ids': [r.type], 'to_type_ids': [r.type]},
    'shift_succession order': lambda r: {'mode': 'forward', 'type_order': [r.type, r.other_type]},
    'together_apart': lambda r: {'mode': 'apart', 'person_ids': [r.person, r.second]},
    'duty_alternation': lambda r: {'priority_groups': [tree(category_ids=[r.rank])]},
    'supervision_continuity': lambda r: {'minimum_pairings': 2, 'supervisor_conditions': tree(person_ids=[r.person])},
    'forbidden_transition': lambda r: {'from_type_ids': [r.type], 'to_type_ids': [r.type]},
    'travel_buffer': lambda r: {'from_location_id': r.location, 'to_location_id': r.other_location, 'minutes': 30},
    'maximum_participants': lambda r: {'maximum': 2, 'overflow_maximum': 1, 'overflow_category_ids': [r.rank]},
    'supervision_limit': lambda r: {'mode': 'capacity', 'maximum': 2, 'trainee_category_ids': [r.rank], 'overflow_maximum': 1,
                                    'overflow_category_ids': [r.rank]},
    'minimum_cover': lambda r: {'minimum': 1, 'when_person_ids': [r.person], 'credit_conditions': tree(category_ids=[r.rank]),
                                'credit_minimum_others': 1},
    'minimum_cover when': lambda r: {'minimum': 1, 'when_conditions': tree(category_ids=[r.rank]),
                                     'selection_order': [tree(category_ids=[r.rank])]},
    'allocation_preference': lambda r: {'priority': 1, 'session_priority': 5, 'supervisor_ids': [r.person]},
    'allocation_preference who': lambda r: {'priority': 1, 'session_priority': 5, 'supervisor_conditions': tree(person_ids=[r.person])},
    'balance_goal': lambda r: {'metric': 'duties', 'aim': 'target', 'person_amounts': {r.person: 3}, 'assignment_type_ids': [r.type]},
    'balance_goal pairs': lambda r: {'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1, 'partners': tree(person_ids=[r.second])},
    'balance_goal within': lambda r: {'metric': 'duties', 'aim': 'equal_share', 'distribution': 'share', 'within': tree(category_ids=[r.rank])},
    'block_quota': lambda r: {'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'metric': 'duties', 'comparison': 'maximum',
                              'amount': 2, 'assignment_type_ids': [r.type]},
}
ADVISORY = ('allocation_preference', 'balance_goal', 'supervision_continuity', 'shift_succession', 'together_apart', 'duty_alternation')


def extended(h):
    r = records(h)
    with transaction(h.app.state.engine, write=True) as db:
        for key, cls, ident in (('other_type', m.AssignmentType, r.type), ('other_location', m.Location, r.location)):
            row = db.get(cls, ident)
            values = {column.name: getattr(row, column.name) for column in cls.__table__.columns}
            copy = cls(**{**values, 'id': str(uuid.uuid4()), 'name': 'Synthetic second ' + key})
            db.add(copy)
            db.flush()
            setattr(r, key, copy.id)
    return r


def definition(r, kind, **more):
    severity = 'advisory' if kind.startswith(ADVISORY) else 'mandatory'
    return {'rule': {**RULES[kind](r), 'kind': kind.split(' ')[0]}, 'scope': {}, 'severity': severity, 'exception_allowed': False, **more}


def policy(value):
    return Change('coordinator', {'name': 'Synthetic rule', 'owner': 'Synthetic owner', 'source': 'Constructed fixture',
                                  'starts_on': '2020-01-01', 'definition': value})


@rich(*('policy.create:' + kind for kind in RULES))
def _(h, name):
    return policy(definition(extended(h), name.split(':')[1]))


@rich('policy.create:scope', 'policy.create:flat_scope', 'policy.create:flat_lists', 'policy.create:per_person', 'policy.create:per_programme',
      'policy.create:line_when', 'policy.create:line_supervisors', 'policy.create:line_supervisor_conditions',
      'policy.create:line_ranks', 'policy.create:overrides', 'policy.create:replaces')
def _(h, name):
    r, part = extended(h), name.split(':')[1]
    if part == 'scope':
        return policy(definition(r, 'max_hours', scope={'conditions': {'match': 'all', 'conditions': [
            *who(r)['conditions'], *where(r)['conditions']]}}, workspace_id=h.workspace()['id']))
    if part == 'flat_scope':
        return policy(definition(r, 'max_hours', scope={'person_id': r.person, 'category_id': r.rank,
            'service_id': r.service, 'location_id': r.location,
            'programme_id': r.programme, 'rotation_type_id': r.rotation, 'assignment_type_id': r.type, 'capability_ids': [r.skill]}))
    if part == 'flat_lists':
        return policy(definition(r, 'max_hours', scope={'person_ids': [r.person], 'category_ids': [r.rank], 'service_ids': [r.service]}))
    if part in ('per_person', 'per_programme'):
        line = {'service_ids': [r.service], 'assignment_type_ids': [r.type], 'category_ids': [r.rank], 'amount': 8}
        return policy(definition(r, 'max_hours', listed_only=True, per_person=[{**line, 'person_id': r.person} if part == 'per_person' else
                                                             {**line, 'programme_id': r.programme}]))
    if part.startswith('line'):  # a line's own settings
        kind, amount, own = {
            'line_when': ('minimum_cover', 1, {'when_person_ids': [r.second]}),
            'line_supervisors': ('allocation_preference', None, {'supervisor_ids': [r.second]}),
            'line_supervisor_conditions': ('supervision_continuity', 2, {'supervisor_conditions': tree(person_ids=[r.second])}),
            'line_ranks': ('supervision_limit', 2, {'trainee_category_ids': [r.rank], 'overflow_maximum': 1, 'overflow_category_ids': [r.rank]})}[part]
        return policy(definition(r, kind, listed_only=True, per_person=[{'person_id': r.person, 'amount': amount, 'settings': own}]))
    old = h.policy({'kind': 'max_hours', 'hours': 20, 'window_days': 7}, severity='advisory')['id']
    more = {'overrides': [old], 'scope': {'person_ids': [r.person]}} if part == 'overrides' else {'replaces_id': old}
    return policy({**definition(r, 'max_hours', **more), 'severity': 'advisory'})


@rich('rule.propose:lines')
def _(h, name):
    r = records(h)
    return Change('coordinator', {'catalogue_id': 'duties_per_period', 'expected_policy_id': None, 'expected_revision': None, 'reason': REASON,
        'lines': [{'id': str(uuid.uuid4()), 'measure': 'duties', 'period': {'kind': 'calendar_week'}, 'who': who(r), 'where': where(r),
                   'numbers': {'max': {'value': 4, 'level': 'mandatory'}}}]})


def on_workspace(h, **payload):
    workspace = h.workspace()
    return Change('coordinator', {'workspace_id': workspace['id'], **payload}, bare(workspace['revision']))


@rich('workspace.create:templates', 'workspace.create:after', 'workspace.create:copy', 'workspace.create:amendment', 'workspace.create:replacing')
def _(h, name):
    part, value = name.split(':')[1], {'name': 'Synthetic new rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    if part == 'templates':
        from .api_command_cases import series
        value['series_ids'] = [series(h)['id']]
    elif part == 'after':
        value.update(starts_on='2026-10-11', ends_on='2026-10-18', context_draft_id=draft(h)[0]['id'])
    elif part == 'copy':
        source = draft(h)[0]
        value.update(source_workspace_id=source['id'], source_revision=source['revision'], copy_people=True)
    else:
        if part == 'replacing':
            value['starts_on'] = '2026-10-06'
        value['base_publication_id' if part == 'amendment' else 'replaces_publication_id'] = h.publish(draft(h)[0])['publication_id']
    return Change('coordinator', value)


@rich('shift.create:supervised', 'bulk.apply:shift.create', 'bulk.apply:shift.update')
def _(h, name):
    created, change = name.endswith('create:supervised') or name.endswith('shift.create'), None
    times = {'start': at(4), 'end': at(4, '12:00')}
    seats = [{'person_id': h.seed['people'][0], 'participation': 'trainee', 'supervisor_person_id': h.seed['people'][1], **times},
             {'person_id': h.seed['people'][1], 'participation': 'supervisor', **times}]
    value = {'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
             'attributes': {}, 'participants': seats, 'override_reason': REASON, **times}
    if created:
        change = on_workspace(h, **value)
    else:
        workspace, shift = draft(h)
        change = Change('coordinator', {**value, 'workspace_id': workspace['id'], 'shift_id': shift['id']}, bare(workspace['revision']))
    return bulk(change, name.removeprefix('bulk.apply:')) if name.startswith('bulk') else change


def bulk(change, *kinds):
    """The same request as one item of a bulk change, whose checks read references in advance."""
    return Change(change.role, {'reason': REASON, 'items': [{'item_kind': kind, 'payload': change.payload,
        **({'target_id': change.target} if change.target else {}),
        **({'expected_revision': change.revision} if change.revision else {})} for kind in kinds]})


BULK = ('membership.create', 'eligibility.create', 'grant.create', 'availability.record', 'exception.create', 'wish.create',
        'membership.bulk_create', 'eligibility.bulk_create', 'grant.bulk_create', 'role.grant', 'tag.members', 'availability.update',
        'membership.end', 'policy.activate', 'role.revoke', 'identity.disable', 'eligibility.undo_create',
        'membership.undo_create', 'shift.action', 'shift.copy')


@rich(*('bulk.apply:' + kind for kind in BULK))
def _(h, name):
    kind = name.removeprefix('bulk.apply:')
    return bulk(CASES[kind](h, kind), kind)


@rich(*('bulk.apply:catalogue.create:' + kind for kind in ('rotations', 'mentorships', 'programme_memberships', 'recurring_series', 'locations')))
def _(h, name):
    kind = name.removeprefix('bulk.apply:')
    return bulk(RICH[kind](h, kind), 'catalogue.create')


@rich('job.create:scoped', 'job.create:proposed_rule', 'job.create:rule_definition')
def _(h, name):
    part = name.split(':')[1]
    if part == 'scoped':
        r, (workspace, shift) = records(h), draft(h, people=[])
        return Change('coordinator', {'workspace_id': workspace['id'], 'kind': 'generation', 'session_ids': [shift['id']],
            'generation_scope': {'conditions': {**who(r), 'match': 'any'}}},
            bare(workspace['revision']))
    r = extended(h)
    value = policy(definition(r, 'max_hours', scope={'person_id': r.person})).payload
    if part == 'proposed_rule':
        return on_workspace(h, kind='feasibility', proposed_rule=value)
    row = h.command('coordinator', 'policy.create', value)['record']
    return on_workspace(h, kind='feasibility', rule_changes=[{'policy_id': row['id'], 'expected_revision': row['revision'],
                                                              'definition': value['definition']}])


@rich('availability.record:leave', 'request.create:leave', 'request.edit:leave', 'availability.update:leave')
def _(h, name):
    kind, leave = name.split(':')[0], records(h).leave
    change = CASES[kind](h, kind)
    change.payload['leave_type_id'] = leave
    if kind == 'availability.record':
        change.payload['kind'] = 'recorded_leave'
    return change


@rich('request.create:absence_report')
def _(h, name):
    publication = h.publish(draft(h)[0])['publication_id']
    shift, = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    return Change('staff', {'kind': 'absence_report', 'publication_id': publication, 'assignment_id': shift['participants'][0]['id'],
                            'reason': REASON})


@rich('wish.create:type')
def _(h, name):
    return Change('staff', {'person_id': h.seed['people'][0], 'first_day': '2026-10-06', 'last_day': '2026-10-06', 'points': 1,
                            'kind': 'prefer_shift_type', 'assignment_type_id': h.seed['type']})


@rich('grant.create:service')
def _(h, name):
    r = records(h)
    return Change('credentialer', {'person_id': r.person, 'capability_id': r.skill, 'service_id': r.service, 'evidence': REASON,
                                   'starts_on': '2027-01-01'})


@rich('timeline.rotation:full', 'timeline.rotation:template', 'rotation.plan:template', 'rotation.request_change:service')
def _(h, name):
    from .api_command_cases import residency
    r = residency(h)
    service = h.configure('services', {'name': 'Synthetic clinic', 'starts_on': '2020-01-01'})['record']['id']
    if name.startswith('rotation.request_change'):
        row = h.configure('rotations', r.value)['record']
        return Change('staff', {'rotation_id': row['id'], 'rotation_type_id': r.types[1]['id'], 'service_id': service,
                                'starts_on': '2027-01-01', 'ends_on': '2027-01-20', 'private_reason': REASON})
    block = {'rotation_type_id': r.types[0]['id'], 'service_id': service, 'length': 1, 'unit': 'months'}
    template = h.configure('rotation_templates', {'name': 'Synthetic template', 'programme_id': r.programme['id'], 'blocks': [block]})['record']['id']
    if name.startswith('rotation.plan'):
        return Change('programme_lead', {'cohort_id': r.cohort['id'], 'person_ids': r.people[:1], 'starts_on': '2026-11-01',
                                         'blocks': [block], 'template_id': template, 'reason': REASON})
    if name.endswith('template'):
        return Change('programme_lead', {'action': 'template', 'person_id': r.value['person_id'], 'cohort_id': r.cohort['id'],
                                         'starts_on': '2027-01-01', 'template_id': template, 'reason': REASON})
    mentor = h.configure('people', {'display_name': 'Synthetic mentor'}, role='coordinator')['record']['id']
    return Change('programme_lead', {'action': 'create', **r.value, 'service_id': service, 'mentor_id': mentor, 'reason': REASON})


@rich('department.settings:references')
def _(h, name):
    change = CASES['department.settings'](h, 'department.settings')
    step = {'key': 'clinical', 'label': 'Synthetic review', 'role': 'approver'}
    review = h.command('admin', 'review_route.create', {'name': 'Synthetic swap route', 'starts_on': '2020-01-01', 'purpose': 'swap',
                                                        'definition': {'steps': [step]}, 'reason': REASON})['route']
    review = h.command('approver', 'review_route.activate', {'reason': REASON}, review['id'], review['revision'])['route']
    change.payload.update(operating_calendar_id=records(h).calendar, swap_review_route_id=review['id'])
    return change


@rich('calendar_feed.settings:event_types')
def _(h, name):
    change = CASES['calendar_feed.settings'](h, 'calendar_feed.settings')
    change.payload['hidden_event_type_ids'] = [records(h).event_type]
    return change


@rich('table_view.create:conditions', 'table_view.create:fairness', 'table_view.create:planner', 'table_view.create:print', 'planner_view.create:full')
def _(h, name):
    r, part = records(h), name.split(':')[1]
    planner = {'location_id': r.location, 'assignment_type_id': r.type, 'person_id': r.person}
    if part == 'full':
        return Change('coordinator', {'name': 'Synthetic view', 'definition': {'mode': 'month', **planner}})
    value = {'conditions': ('people', {'conditions': tree(category_ids=[r.rank], person_ids=[r.person])}),
             'fairness': ('fairness', {'fairness': {'assignment_type_ids': [r.type], 'who': tree(category_ids=[r.rank])}}),
             'planner': ('planner', {'planner': {**planner, 'colour_tags': [r.tags['people']]}}), 'print': ('planner', None)}[part]
    if part == 'print':
        view = h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'Synthetic printed', 'definition': {}})['view']['id']
        value = 'planner', {'print': {'view_id': view}}
    return Change('coordinator', {'table_key': value[0], 'name': 'Synthetic view', 'definition': value[1]})


@rich(*('publication.change:' + kind for kind in ('replace', 'absence', 'move', 'add', 'swap')))
def _(h, name):
    kind = name.split(':')[1]
    workspace, _ = two_sessions(h, [h.seed['people'][1]])
    publication = h.publish(workspace)['publication_id']
    first, second = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    value = {'kind': kind, 'shift_id': first['id'], 'reason': REASON}
    if kind != 'add':
        value['assignment_id'] = first['participants'][0]['id']
    if kind in ('replace', 'add'):
        value['person_id'] = h.seed['people'][2]
    if kind in ('move', 'swap'):
        value['target_shift_id'] = second['id']
    if kind == 'swap':
        value['target_assignment_id'] = second['participants'][0]['id']
    return Change('coordinator', value, {'id': publication})


@rich(*('tag.members:' + kind for kind in ('services', 'locations', 'assignment_types', 'programmes', 'events')), 'catalogue.create:tags')
def _(h, name):
    r, kind = records(h), name.split(':')[1]
    if kind == 'tags':
        return Change('admin', {'catalogue': 'tags', 'value': {'name': 'Synthetic team', 'labels': ['people']}, 'reason': REASON,
                                'members': {'add': [{'kind': 'people', 'id': r.person}], 'remove': []}})
    if kind == 'events':
        from .test_events import event
        ident = event(h)['id']
    else:
        ident = {'services': r.service, 'locations': r.location, 'assignment_types': r.type, 'programmes': r.programme}[kind]
    return Change('admin', {'add': [{'kind': kind, 'id': ident}], 'remove': [], 'reason': REASON}, {'id': r.tags[kind], 'revision': 1})


@rich('planning_group.create:co_editors')
def _(h, name):
    change, r = CASES['planning_group.create'](h, 'planning_group.create'), records(h)
    change.payload['definition'].update(co_editor_identity_ids=[h.seed['identities']['coordinator']],
                                        owner_identity_ids=[h.seed['identities']['admin']], membership=who(r))
    return change


@rich('policy.activate:replacing')
def _(h, name):
    from .api_command_cases import proposal
    row, old = proposal(h), h.policy({'kind': 'max_hours', 'hours': 30, 'window_days': 7})
    return Change('approver', {'reason': REASON, 'replaces_ids': [old['id']]}, row)


@rich('calendar.protection.propose:entry', 'person.workload.propose:conditions')
def _(h, name):
    r = records(h)
    if name.endswith('entry'):
        return Change('coordinator', {'kind': 'protected_time', 'calendar_entry_id': r.entry, 'catalogue_id': 'protected_time', 'reason': REASON,
            'line': {'id': str(uuid.uuid4()), 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}}})
    change = CASES['person.workload.propose'](h, 'person.workload.propose')
    change.payload['line']['where'] = where(r)
    return change


@rich('series.expand:many')
def _(h, name):
    change = CASES['series.expand'](h, 'series.expand')
    change.payload['series_ids'] = [change.payload.pop('series_id')]
    return change


@rich('workspace.rule_adjust:person')
def _(h, name):
    from .test_be5_rota_adjustments import binding_fixture, scoped_payload
    line, row, rota = binding_fixture(h)
    return Change('coordinator', scoped_payload(row, line, h.seed['people'][0]), rota)


@rich('score_import.decide:match')
def _(h, name):
    from .api_command_cases import scoring
    from .test_score_check_frontend_api import check, upload
    scoring(h)
    value = upload(h)
    item = next(item for item in check(h, value)['items'] if 'clinic' in (item['kind'], item['section']))
    return Change('coordinator', {'import_id': value['id'], 'item_id': item['id'], 'decision': {
        'kind': 'confirm', 'location_id': h.seed['locations'][0]}}, bare(value['revision']))


@rich('workspace.approve:delegated')
def _(h, name):
    from .governance_support import identity, route
    from .test_review_routes import delegation
    identity(h, 'programme', ['programme_lead'])
    review = route(h, [{'key': 'programme', 'label': 'Synthetic review', 'role': 'programme_lead'}])
    given = delegation(h, review)
    workspace = h.lifecycle(draft(h)[0], 'submit')['workspace']
    return Change('approver', {'reason': REASON, 'delegation_id': given['id']}, workspace)


class Neighbour:
    """Copies of this department's records that belong to another scope, with the records they hang from."""

    def __init__(self, world, scope):
        self.world, self.owner, self.copies, self.later = world, world.setup.seed, {}, []
        self.scope = self.owner['neighbours'][scope]
        self.identity = self.owner['identities'][{'organisation': 'b_coordinator', 'sibling': 'sibling_coordinator'}[scope]]

    def copy(self, db, table, ident):
        if (table.name, ident) in self.copies:
            return self.copies[table.name, ident]
        # The first is enough: a built-in contact type has the same id in every department.
        row = dict(zip(table.columns.keys(), db.execute(select(table).where(table.c.id == ident)).first()))
        row.update({name: value for name, value in self.scope.items() if name in row})
        if table.name.startswith('push_') and row.get('identity_id'):  # a browser belongs to its account, not to a department
            row['identity_id'] = self.identity
        self.copies[table.name, ident] = row['id'] = new = str(uuid.uuid4())
        linked = []
        for key in table.foreign_keys:
            column, parent = key.parent.name, key.column.table
            if (key.column.name == 'id' and row[column] and parent.name not in ('identities', 'departments', 'organisations')
                    and TABLES[parent.name].owner.kind == 'organisation'):
                if key.use_alter:  # the two records name each other
                    linked.append((column, parent, row[column]))
                    row[column] = None
                else:
                    row[column] = self.copy(db, parent, row[column])
        if table.name == 'workspaces':  # its sessions can only be written before it is published
            self.later.append((table, new, {'status': row['status']}))
            row['status'] = 'draft'
        for rule in [*table.constraints, *table.indexes]:
            columns = list(rule.columns)
            if columns == [table.c.id] or not (getattr(rule, 'unique', False) or isinstance(rule, UniqueConstraint)):
                continue
            if not any(column.name in ('department_id', 'organisation_id') for column in columns):  # unique on the deployment
                for column in columns:
                    # The generated primary key is already unique.  Rewriting it here
                    # would leave ``self.copies`` pointing at an id that was never
                    # inserted when a tenant-scoped composite index includes ``id``.
                    if column is table.c.id:
                        continue
                    if isinstance(column.type, String) and not column.foreign_keys and row[column.key]:
                        row[column.key] = row[column.key][:-8] + uuid.uuid4().hex[:8]
            elif own := db.scalar(select(table.c.id).where(*(column == row[column.key] for column in columns))):
                self.copies[table.name, ident] = own  # the neighbour already has exactly this one
                return own
        db.execute(insert(table).values(row))
        self.later += [(table, new, {column: self.copy(db, parent, linked_id)}) for column, parent, linked_id in linked]
        if table.name == 'identities':
            for binding in db.execute(select(m.RoleBinding.__table__).where(m.RoleBinding.identity_id == ident)).mappings().all():
                db.execute(insert(m.RoleBinding.__table__).values({**binding, 'id': str(uuid.uuid4()), 'identity_id': new,
                                                                   'department_id': self.scope['department_id']}))
        if table.name == 'people':  # on the neighbour's own roster
            db.add(m.DefinitionHistory(department_id=self.scope['department_id'], kind='people', object_id=new, object_revision=1,
                actor_id=self.owner['identities']['b_admin'], snapshot={}, reason='Synthetic neighbour'))
        return new

    def copy_all(self, targets):
        with transaction(self.world.owner, write=True) as db:
            made = [self.copy(db, table, ident) for _, table, ident in targets]
            for table, ident, values in reversed(self.later):
                db.execute(update(table).where(table.c.id == ident).values(values))
            return made


def places(value, path=()):
    """Every string in the request with its path; a dictionary's keys count too, since some are ids."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield (*path, ('key', key)), key
            yield from places(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from places(item, (*path, index))
    elif isinstance(value, str):
        yield path, value


def replaced(value, path, old, new):
    step, *rest = path
    if isinstance(step, tuple):
        return {new if key == step[1] else key: item for key, item in value.items()}
    copy = dict(value) if isinstance(value, dict) else list(value)
    copy[step] = replaced(value[step], rest, old, new) if rest else value[step].replace(old, new)
    return copy


def substitutions(world, body):
    """(where, table, id) for each place of the request that names a stored record."""
    named = named_records(world, body)
    for path, text in places(body):
        for ident, table in named.items():
            if ident in text:
                yield path, table, ident


def answer(reply, ident):
    text = re.sub(r'"correlation_id": ?"[^"]*"', '', reply.text.replace(ident, 'ID'))
    return reply.status_code, text


def problems(world, name, change, body):
    owner, found = world.client(change.role), []
    # The requests that are not refused come last, since they may save something of this department.
    targets = sorted((place for place in substitutions(world, body) if place[1].name not in SHARED_BY_ALL),
                     key=lambda target: (name, target[1].name, target[0][-1]) in NOT_REFUSED)
    if bool(targets) == (name in NAMES_NO_RECORD):
        found.append(f'{name} names {len(targets)} stored records: correct NAMES_NO_RECORD or the request')
    copies = {scope: Neighbour(world, scope).copy_all(targets) for scope in SCOPES}
    for scope in SCOPES:
        for (path, table, ident), theirs in zip(targets, copies[scope]):
            if theirs == ident:  # a built-in contact type: the id names this department's own row as well
                continue
            before, answers = stored(world), []
            for other in (str(uuid.uuid4()), theirs):
                reply = owner.post('/api/commands', headers=headers(world, owner), json=replaced(body, path, ident, other))
                answers.append(answer(reply, other))
            unknown, foreign = answers
            place = f'{scope} {table.name} at ' + '.'.join(step[1] if isinstance(step, tuple) else str(step) for step in path)
            if (name, table.name, path[-1]) in NOT_REFUSED:
                pass  # only the neighbour's own records matter, below
            elif foreign[0] < 300 and unknown[0] < 300:
                found.append(f'{place} is accepted, like any id: {foreign[1]}'[:300])
            elif unknown != foreign and (name.removeprefix('bulk.apply:'), scope, table.name) not in SHARED_SIGN_INS | SHARED_PEOPLE:
                found.append(f'{place} tells an unknown id from a real one:\n   {unknown}\n   {foreign}'[:900])
            after = stored(world)
            if foreign[0] >= 300 and unknown[0] >= 300 and (tables := changed(before, after, ATTEMPT_RECORDS | RECEIPTS)):
                found.append(f'{place}: refused, yet these tables changed: {tables}')
            if tables := changed(before, after, owners=neighbours_of(world)[scope]):
                found.append(f"{place}: the neighbour's own records changed: {tables}")
    return found


@SQLITE
@pytest.mark.parametrize('name', sorted(CASES))
def test_a_neighbours_id_is_refused_like_an_unknown_one(prepared, name):  # noqa: F811
    world, change = prepared(CASES[name], name)
    assert not (found := problems(world, name, change, request_body(name, change))), '\n'.join(found)


@SQLITE
@pytest.mark.parametrize('name', sorted(RICH))
def test_a_neighbours_id_in_an_optional_field_is_refused_like_an_unknown_one(prepared, name):  # noqa: F811
    world, change = prepared(RICH[name], name)
    body = request_body(name, change)
    found = problems(world, name, change, body)
    assert not found, '\n'.join(found)
    owner = world.client(change.role)
    accepted = owner.post('/api/commands', headers=headers(world, owner), json=body)
    # So each refusal above was about the one id that differs. A stale revision: one of NOT_REFUSED has saved it already.
    saved = accepted.status_code == 409 and '"STALE_REVISION"' in accepted.text and any(kind == name for kind, *_ in NOT_REFUSED)
    assert accepted.status_code == 200 or saved, accepted.text
