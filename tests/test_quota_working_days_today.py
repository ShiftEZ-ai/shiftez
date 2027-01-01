"""A mandatory number for a period is made smaller by the working days of the part that lies in the rota. An open draft
counts those days as they are today, like a new draft; a publication keeps the ones it was checked with (#5010)."""
from functools import partial

import pytest

from apps.worker.main import process_one
from packages.contracts.schemas import BlockQuota, CATALOGUE_SCHEMAS
from packages.domain.cp_sat import generate
from .test_contextual_feasibility import use_checked_activation
from .test_duty_type_reads_today import errors_everywhere, refreshed, said
from .test_staff_wishes import department_settings
from .test_template_scheduler_audit import use_cp_sat
from .test_todays_lists import step
from .test_todays_lists_published import catalogue, publication, publish

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
WEEK = [{'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]} for day in range(7)]
DUTIES = tuple((f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00') for day in (5, 6, 7))
# Every part of a publication's snapshot that its readers get. What only the server needs
# is taken out in one place (`public_projection`); a new part fails here until somebody says that it may be read.
SENT = {'workspace', 'shifts', 'timezone', 'week_start', 'score_baseline', 'fairness_semantics', 'fairness_default_window', 'fairness_history_start',
        'leadership', 'department', 'wishes', 'wish_worked', 'availability_revision', 'input_revision', 'people', 'place_capacity', 'locations',
        'services', 'resource_pools', 'operating_calendars', 'date_sets', 'metric_version', 'overtime_offered_intervals', 'quota_report'}
# The rota is the first half of the period. Closed days in the other half make its share larger, closed days in it smaller.
OTHER_HALF, THIS_HALF, NEVER = ('2026-10-18', '2026-10-31'), ('2026-10-04', '2026-10-17'), ('2026-12-01', '2026-12-02')
PERIOD = {'kind': 'block_quota', 'metric': 'duties', 'starts_on': '2026-10-04', 'ends_on': '2026-11-01', 'amount': 4}
SOURCES = ('date set', 'week plan', 'calendar dates', 'chosen calendar', 'weekend', 'clinic calendar')
CODE = {'least': 'QUOTA_BELOW_MINIMUM', 'most': 'QUOTA_ABOVE_MAXIMUM'}


def test_edited_date_set_moves_working_days_only_for_calendars_that_use_it():
    from apps.api.workspace_baselines import _moved_working_days
    definition = {'overrides': [{'date_set_id': 'special', 'label': 'Reduced', 'windows': []}]}
    data = {'department': {'operating_calendar_id': 'opening'},
            'operating_calendars': {'opening': {'definition': definition}}}
    assert _moved_working_days(data, data, 'department', {'other'}) is None
    assert _moved_working_days(data, data, 'department', {'special'})['moved'] == ['department']


def days_of(first, last):
    from datetime import date, timedelta
    first, last = date.fromisoformat(first), date.fromisoformat(last)
    return [(first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1)]


def calendar(h, name, closed, ident=None, **more):
    value = {'name': name, 'starts_on': '2020-01-01', 'definition': {'timezone': 'Europe/Berlin', 'week': WEEK, 'overrides': [
        {'on': day, 'label': 'Closed', 'windows': []} for day in days_of(*closed)] if closed else [], **more}}
    return h.configure('operating_calendars', value, ident, ident and catalogue(h, 'operating_calendars', ident)['revision'])['record']['id']


def department(h, **value):
    me = h.get('admin', '/api/me')
    h.command('admin', 'department.settings', {**department_settings(h), **value}, me['department']['id'], me['organisation']['revision'])


def setting(h, source, side, severity='mandatory'):
    """A number for one person that two duties keep, and the changes that make them break it and keep it again."""
    person, more, duties = h.seed['people'][0], {}, 2
    fits, breaks = NEVER, OTHER_HALF if side == 'least' else THIS_HALF
    if source == 'date set':
        def dates(value):
            return {'name': 'Synthetic closed days', 'entries': [{'name': 'Closed', 'first_day': value[0], 'last_day': value[1]}]}
        ident = h.configure('date_sets', dates(fits))['record']['id']
        department(h, operating_calendar_id=calendar(h, 'Synthetic hours', None, date_set_rules=[{'date_set_id': ident, 'windows': []}]))

        def change(value):
            h.configure('date_sets', dates(value), ident, catalogue(h, 'date_sets', ident)['revision'])
    elif source == 'week plan':
        ident = calendar(h, 'Synthetic hours', fits)
        department(h, operating_calendar_id=ident)

        def change(value):
            calendar(h, 'Synthetic hours', value, ident)
    elif source == 'calendar dates':
        # Outside its own dates a calendar is closed: it ends with the rota, or begins after it.
        ident = calendar(h, 'Synthetic hours', None)
        department(h, operating_calendar_id=ident)
        dates = {NEVER: {}, OTHER_HALF: {'ends_on': '2026-10-18'}, THIS_HALF: {'starts_on': '2026-10-18'}}

        def change(value):
            now = catalogue(h, 'operating_calendars', ident)
            h.configure('operating_calendars', {'name': now['name'], 'starts_on': '2020-01-01', 'definition': now['definition'], **dates[value]},
                        ident, now['revision'])
    elif source == 'chosen calendar':
        idents = {value: calendar(h, f'Synthetic hours {n}', value) for n, value in enumerate((fits, breaks))}
        department(h, operating_calendar_id=idents[fits])

        def change(value):
            department(h, operating_calendar_id=idents[value])
    elif source == 'weekend':
        # Of 19 days, five weekdays lie outside the rota: the rota has all working days, or two of three.
        more, usual, long = {'ends_on': '2026-10-23', 'amount': 3}, (4, 5), (0, 1, 2, 3, 6)
        fits, breaks = (usual, long) if side == 'least' else (long, usual)
        duties = 2 if side == 'least' else 3

        def change(value):
            department(h, operating_calendar_id=None, weekend_days=list(value))
        change(fits)
    else:
        # Counted by rotation: the days of the clinic where the person is, out of those of the department.
        fits, breaks = (THIS_HALF, NEVER) if side == 'least' else (NEVER, THIS_HALF)
        duties, more = 1 if side == 'least' else 2, {'proration_basis': 'rotation_weekdays'}
        department(h, operating_calendar_id=calendar(h, 'Synthetic hours', None))
        ident, clinic = calendar(h, 'Synthetic clinic hours', fits), catalogue(h, 'services', h.seed['services'][1])
        fields = CATALOGUE_SCHEMAS['services'].model_fields
        h.configure('services', {**{key: clinic[key] for key in fields if key in clinic}, 'calendar_id': ident}, clinic['id'], clinic['revision'])
        programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']['id']
        span = {'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}
        h.configure('programme_memberships', {'person_id': person, 'programme_id': programme, **span})
        cohort = h.configure('cohorts', {'name': 'Synthetic cohort', 'programme_id': programme, **span})['record']['id']
        kind = h.configure('rotation_types', {'name': 'Synthetic rotation', 'starts_on': '2026-01-01'})['record']['id']
        h.configure('rotations', {'person_id': person, 'cohort_id': cohort, 'rotation_type_id': kind, 'service_id': clinic['id'], **span})

        def change(value):
            calendar(h, 'Synthetic clinic hours', value, ident)
    rule = {**PERIOD, **more, 'comparison': 'minimum' if side == 'least' else 'maximum',
            **({'proration_bounds': 'both', 'rounding': 'up'} if side == 'most' else {})}
    policy = h.policy(rule, {'person_id': person}, severity=severity)
    return policy, duties, lambda: change(breaks), lambda: change(fits)


def rota(h, name, duties, *, open_place=False):
    made = h.workspace(name, '2026-10-04', '2026-10-18')
    for n, (start, end) in enumerate(DUTIES[:duties + open_place]):
        made = h.shift(made, start, end, people=[h.seed['people'][0]] if n < duties else [])['workspace']
    return made


@pytest.mark.parametrize('change', ['breaks it', 'keeps it again'])
@pytest.mark.parametrize('side', CODE)
@pytest.mark.parametrize('source', SOURCES)
def test_an_older_draft_counts_like_a_new_one(h, source, side, change):
    _, duties, breaks, fits = setting(h, source, side)
    old = rota(h, 'Old', duties)
    assert said(h, old) == []
    breaks()
    if change == 'keeps it again':
        old = refreshed(h, old)
        fits()
    after = said(h, old)
    assert after == said(h, rota(h, 'New', duties))
    assert {code for code, _ in after} == ({CODE[side]} if change == 'breaks it' else set())
    if change == 'breaks it':
        assert CODE[side] in step(h, old, 'submit')
        assert said(h, refreshed(h, old)) == after
        return
    made = publish(h, old)
    first, before = errors_everywhere(h, made), publication(h, made)
    assert not any(first.values()), first
    breaks()
    later = errors_everywhere(h, h.detail(made)['workspace'])
    # The calendar of a clinic is read as it is today by every fresh check of a published rota, the department's as published.
    speaking = {False, True, 'coverage page', 'fix list'} if source == 'clinic calendar' else set()
    assert {name for name, found in later.items() if found} == speaking and all(CODE[side] in later[name] for name in speaking), later
    assert publication(h, made) == before


@pytest.mark.parametrize('source', SOURCES)
def test_a_change_between_approval_and_publishing_is_checked_first(h, source):
    _, duties, breaks, _ = setting(h, source, 'least')
    made = rota(h, 'Waiting', duties)
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver')] == ['accepted'] * 2
    breaks()
    assert h.detail(made)['review_progress']['stale_inputs'] is True
    assert CODE['least'] in step(h, made, 'publish')


@pytest.mark.parametrize('rule', ['advice', 'a most that is never made smaller', 'another calendar'])
def test_an_approval_does_not_wait_where_no_limit_is_sized_by_these_days(h, rule):
    policy, duties, breaks, _ = setting(h, 'clinic calendar' if rule == 'another calendar' else 'week plan', 'least',
                                        'advisory' if rule == 'advice' else 'mandatory')
    if rule != 'advice':
        h.command('approver', 'policy.retire', {'reason': 'Synthetic'}, policy['id'], policy['revision'])
        # The clinic's calendar counts only where the rule counts by rotation.
        kept = {'comparison': 'minimum'} if rule == 'another calendar' else {'comparison': 'maximum'}
        h.policy({**PERIOD, **kept}, {'person_id': h.seed['people'][0]})
    made = rota(h, 'Waiting', duties + (rule == 'another calendar'))
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver')] == ['accepted'] * 2
    breaks()
    assert h.detail(made)['review_progress']['stale_inputs'] is False
    assert step(h, made, 'publish') == 'accepted'
    assert 'working_days' not in (publication(h, made)[1]['fairness_qualification'].get('checked_lists') or {})


def trial(h, source, severity='mandatory', *, more=0, **kept):
    """A number that waits for approval, tried once on an open draft; and the change of the days."""
    policy, duties, breaks, _ = setting(h, source, 'least', severity)
    h.command('approver', 'policy.retire', {'reason': 'Synthetic'}, policy['id'], policy['revision'])
    waiting = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic waiting number', 'owner': 'Test policy owner', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {**policy['definition'], **({'rule': {**PERIOD, **kept}} if kept else {})}})['record']
    use_checked_activation(h)
    made = rota(h, 'Tried', duties + more)
    job = h.command('approver', 'job.create', {'workspace_id': made['id'], 'kind': 'feasibility', 'rule_changes': [
        {'policy_id': waiting['id'], 'expected_revision': waiting['revision']}]}, revision=h.detail(made)['workspace']['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings)
    return waiting, job, breaks


def current(h, waiting, job):
    """Whether the review may be decided with this trial, and whether the trial itself says that it is current."""
    return (h.get('approver', f"/api/policies/{waiting['id']}/review")['ready'],
            not h.get('approver', '/api/jobs/' + job['id'])['job']['check_stale'])


def activated(h, waiting, job):
    reply = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review', 'check_job_ids': [job['id']]},
                      waiting['id'], waiting['revision'], status=(200, 409))
    return (reply.get('error') or {}).get('code') or 'activated'


@pytest.mark.parametrize('source', SOURCES)
def test_a_waiting_number_is_tried_again_when_its_days_change(h, source):
    waiting, job, breaks = trial(h, source)
    assert current(h, waiting, job) == (True, True)
    breaks()
    assert current(h, waiting, job) == (False, False)
    assert activated(h, waiting, job) == 'RULE_CHECK_REQUIRED'


@pytest.mark.parametrize('rule', ['advice', 'a most that is never made smaller', 'another calendar'])
def test_a_trial_stays_current_where_the_days_do_not_size_the_waiting_number(h, rule):
    if rule == 'advice':
        waiting, job, breaks = trial(h, 'week plan', 'advisory')
    elif rule == 'another calendar':  # the clinic's calendar counts only where the rule counts by rotation
        waiting, job, breaks = trial(h, 'clinic calendar', more=1, comparison='minimum')
    else:
        waiting, job, breaks = trial(h, 'week plan', comparison='maximum')
    assert current(h, waiting, job) == (True, True)
    breaks()
    # The review only looks quickly: after any change of the department's settings it asks for another trial. The trial
    # itself and the activation read the rule's own inputs.
    assert current(h, waiting, job)[1] is True
    assert activated(h, waiting, job) == 'activated'


@both
@pytest.mark.parametrize('token', ['none', 'the lists alone'])
def test_a_trial_stored_before_the_days_belonged_to_it_is_run_once_more(h, token):
    """An older version wrote no token for a mandatory number, and never the days."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.workspace_baselines import safety_selector_currency
    waiting, job, _ = trial(h, 'weekend')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        actor = SimpleNamespace(organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'])
        lists = {} if token == 'none' else {'safety_selector_currency': safety_selector_currency(db, actor)}

        def older(value):
            [binding] = value['bindings']
            assert binding['safety_selector_currency'] not in lists.values()
            return {**value, 'bindings': [{**{key: kept for key, kept in binding.items() if key != 'safety_selector_currency'}, **lists}]}
        row.input_snapshot = older(row.input_snapshot)
        row.read_metadata = {**row.read_metadata, 'input_snapshot': older(row.read_metadata['input_snapshot'])}
        row.result_summary = {**row.result_summary, 'result': older(row.result_summary['result'])}
        stored = db.scalar(select(m.JobFeasibilityResult).where(m.JobFeasibilityResult.job_id == row.id))
        stored.payload = older(stored.payload)
    # The page of the trial and the button of the approver give the same answer.
    assert current(h, waiting, job) == (False, False)
    assert activated(h, waiting, job) == 'RULE_CHECK_REQUIRED'


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
@pytest.mark.parametrize('change', ['breaks it', 'keeps it again'])
@pytest.mark.parametrize('source', SOURCES)
def test_both_schedulers_keep_the_most_that_holds_today(h, source, change, engine):
    if engine == 'cp_sat':
        use_cp_sat(h)
    _, duties, breaks, fits = setting(h, source, 'most')
    for other in h.seed['people'][1:]:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', 'start': '2026-10-04T00:00:00+02:00',
                                                         'end': '2026-10-18T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    old = rota(h, 'Old', duties - 1, open_place=True)
    breaks()
    if change == 'keeps it again':
        old = refreshed(h, old)
        fits()
    now = h.detail(old)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': now['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=now['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings,
                       **({'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}))
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert bool((job.get('result') or {}).get('additions')) == (change == 'keeps it again'), (job['status'], job.get('error_code'))
    if change == 'keeps it again':
        assert job['result_stale'] is False
        breaks()
        assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['result_stale'] is True


def test_a_publication_without_the_kept_days_reads_as_before(h, monkeypatch):
    """An earlier release keeps none; its publication is read with the days of the draft, and nothing is written to it."""
    from apps.api import workspace_baselines
    _, duties, breaks, _ = setting(h, 'week plan', 'least')
    old = rota(h, 'Old', duties)
    with monkeypatch.context() as earlier:
        earlier.setattr(workspace_baselines, '_moved_working_days', lambda *args: None)
        breaks()
        made = publish(h, old)
    before = publication(h, made)
    assert 'checked_lists' not in before[1]['fairness_qualification']
    assert not any(found for name, found in errors_everywhere(h, made).items() if name is not True)
    assert publication(h, made) == before


def keys_of(value):
    """Every key of an answer, at every depth."""
    if isinstance(value, dict):
        yield from value
    for item in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from keys_of(item)


@both
def test_what_is_kept_of_places_and_working_days_stays_on_the_server(h):
    """No page, stream or file shows it, to nobody; it names only the rooms and pools the rota itself uses."""
    from .test_duty_type_reads_today import entry_of
    from .test_todays_lists import room
    from .test_todays_lists_published import every_row_that_names
    from packages.contracts.schemas import SCHEDULE_EXPORT_PATH
    from .test_schedule_export import published_source
    _, _, breaks, fits = setting(h, 'week plan', 'least')
    pool, leave, join = entry_of(h, 'pool room')
    value = {'name': 'Synthetic unused pool', 'capacity': 2, 'starts_on': '2020-01-01'}
    unused = h.configure('resource_pools', value)['record']
    spare = h.configure('locations', {'name': 'Synthetic unused room', 'starts_on': '2020-01-01', 'capacity': 5,
                                      'location_type_id': room(h)['location_type_id']})['record']
    h.seed['type'] = h.configure('assignment_types', {'name': 'Synthetic duty with a pool', 'starts_on': '2020-01-01', 'definition': {
        'maximum_duration_minutes': 960, 'requirements': [{'minimum': 1, 'maximum': None}],
        'resources': [{'resource_pool_id': pool, 'units': 1}]}})['record']['id']
    old = rota(h, 'Old', 2)
    breaks(), leave()
    old = refreshed(h, old)
    fits(), join()
    area = room(h)['parent_id']
    h.configure('resource_pools', {**value, 'location_id': area}, unused['id'], unused['revision'])
    h.configure('locations', {'name': spare['name'], 'starts_on': '2020-01-01', 'capacity': 5, 'location_type_id': spare['location_type_id'],
                              'parent_id': area}, spare['id'], spare['revision'])
    made = publish(h, old)
    assert not any(errors_everywhere(h, made).values())
    ident, snapshot = publication(h, made)
    kept = snapshot['fairness_qualification']['checked_lists']
    assert kept['places']['rooms'].keys() == {h.seed['locations'][0]} and kept['working_days']['moved'] == ['department']
    assert spare['id'] not in str(kept['places']) and unused['id'] not in str(kept['places'])
    assert 'fairness_qualification' in snapshot and snapshot.keys() - SENT <= {'fairness_qualification', 'staffing_role_bindings'}
    for role in ('coordinator', 'staff'):
        assert h.get(role, f'/api/publications/{ident}')['snapshot'].keys() <= SENT, role
    # As whole keys: a quota's line has a `full_working_days` of its own for everybody.
    signs = tuple(f'"{key}"' for key in ('fairness_qualification', 'checked_lists', '_duty_places', '_working_days', 'department_calendar', 'clinic_calendars', 'areas'))
    assert every_row_that_names(h, 'department_calendar') == every_row_that_names(h, '"areas"') == {'publications'}
    asked = [('GET', route.path.replace('{publication_id}', ident).replace('{workspace_id}', made['id']), None) for route in h.app.routes
             if 'GET' in (getattr(route, 'methods', None) or ()) and route.path.startswith('/api/') and not route.path.startswith('/api/events')]
    # The stream's own rows are read above; the description of the API names fields and holds no data.
    asked = [row for row in asked if '{' not in row[1] and row[1] != '/api/openapi.json']
    asked += [('GET', f'/api/reports/{ident}?format={kind}', None) for kind in ('json', 'csv', 'quotas', 'assignments', 'ics', 'print')]
    asked += [('POST', SCHEDULE_EXPORT_PATH, {'source': published_source(h, ident), 'format': 'csv', 'grouping': 'day', 'include_findings': True})]
    answered = dict.fromkeys(('coordinator', 'staff'), 0)
    for role in answered:
        for method, path, body in asked:
            reply = h.client(role).request(method, path, json=body)
            answered[role] += reply.status_code == 200
            assert not [sign for sign in signs if sign in reply.text] and '_current_safety_scope' not in reply.text, (role, path)
            if reply.status_code == 200 and 'json' in reply.headers.get('content-type', ''):
                # The catalogues send `_versions` for their readers.
                assert not {key for key in keys_of(reply.json()) if key.startswith('_')} - {'_versions'}, (role, path)
    assert all(count > 20 for count in answered.values()), answered


# What sizes a number in a part of its period, and whose value an open draft reads. A new field fails here first.
SIZED_BY = {'proration_basis': "department_days and rotation_weekdays: today's; the session bases count the draft's own duties",
            'proration_weekdays': "the rule's own", 'proration_bounds': "the rule's own", 'prorate_partial_windows': "the rule's own",
            'prorate_department_days': 'a target, so advice: the draft'}


def test_every_way_to_size_a_part_of_a_period_is_decided_here():
    from typing import get_args
    from packages.contracts.schemas import QuotaProrationBasis
    assert {name for name in BlockQuota.model_fields if 'prorat' in name} == SIZED_BY.keys()
    assert set(get_args(QuotaProrationBasis)) == {'department_days', 'rotation_weekdays', 'countable_session_days', 'eligible_duty_days'}


@pytest.mark.parametrize('first', ['advice', 'a mandatory number'])
def test_advice_and_a_mandatory_number_each_keep_their_own_dates(first):
    """One report reads the same date condition twice: advice with the draft's date sets, a mandatory number with today's.
    Whichever is read first must not answer for the other."""
    from datetime import date
    from packages.domain.conditions import safety_scope_inputs
    from packages.domain.quotas import _date_reader

    def dates(last):
        return {'days': {'id': 'days', 'department_id': 'ours', 'name': 'Synthetic days', 'active': True, 'entries': [
            {'id': 'entry', 'name': 'Synthetic days', 'first_day': '2026-10-05', 'last_day': last}]}}
    draft = {'organisation': {'timezone': 'Europe/Berlin'}, 'workspace': {'department_id': 'ours', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18'},
             'people': {}, 'policies': [], 'date_sets': dates('2026-10-05'), '_current_safety_scope_inputs': {'date_sets': dates('2026-10-09')}}
    read = {'advice': draft, 'a mandatory number': safety_scope_inputs(draft, {'_current_safety_scope': True})}
    condition, cache = {'match': 'all', 'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': ['days']}]}, {}
    answers = {name: _date_reader(read[name], condition, cache)(date(2026, 10, 7)) for name in sorted(read, key=lambda name: name != first)}
    assert answers == {'advice': False, 'a mandatory number': True}
