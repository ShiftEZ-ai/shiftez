"""A mandatory limit reads today's lists in every open draft: ranks, skills, tags, areas, date sets and the rest.

One person works two days in a row; the limit is one. The draft's Fix list says so, Submit and Publish refuse, and
Auto-schedule leaves the second day open.
"""
from functools import partial
import json

import pytest

from apps.worker.main import process_one
from packages.domain.cp_sat import generate
from .test_mandatory_rule_after_draft import FRIDAY, SATURDAY
from .test_overtime_extra_cover import extra_type
from .test_template_scheduler_audit import use_cp_sat

YEAR = {'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}
WEEK = {'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00'}
LIMITS = {'days in a row': ({'kind': 'max_consecutive_days', 'maximum': 1}, 'CONSECUTIVE_DAYS'),
          'duties a week': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'MAX_DUTIES'),
          'rest': ({'kind': 'min_rest', 'hours': 30}, 'MIN_REST')}
PERSON_LISTS = ('rank', 'skill', 'tag', 'programme', 'cohort', 'rotation type')
SESSION_LISTS = ('clinic tag', 'area around the room', 'clinic', 'room', 'duty type')


def room(h):
    return next(row for row in h.get('admin', '/api/catalogues?include=locations')['locations']
                if row['id'] == h.seed['locations'][0])


def add_entry(h, about):
    """Add one list entry, give it to the first person or their sessions, and return the scope that names it."""
    person = h.seed['people'][0]

    def named(field, value):
        return {'conditions': {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}}

    def tag(kind, ident):
        row = h.configure('tags', {'name': f'late-{kind}', 'labels': [kind]})['record']
        h.command('admin', 'tag.members', {'add': [{'kind': kind, 'id': ident}], 'reason': 'Synthetic'}, row['id'], row['revision'])
        return row

    if about == 'rank':
        row = h.configure('categories', {'name': 'Synthetic late rank', 'starts_on': '2020-01-01'})['record']
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': row['id'], 'starts_on': '2020-01-01'})
        return named('category_ids', row['id'])
    if about == 'skill':
        row = h.configure('capabilities', {'name': 'Synthetic late skill', 'starts_on': '2020-01-01'})['record']
        h.command('credentialer', 'grant.create', {'person_id': person, 'capability_id': row['id'],
                                                   'evidence': 'Synthetic evidence', 'starts_on': '2020-01-01'})
        return named('capability_ids', row['id'])
    if about == 'tag':
        return named('tags', tag('people', person)['name'])
    if about in ('programme', 'cohort', 'rotation type'):
        programme = h.configure('programmes', {'name': 'Synthetic late programme', 'starts_on': '2026-01-01'})['record']
        h.configure('programme_memberships', {'person_id': person, 'programme_id': programme['id'], **YEAR})
        if about == 'programme':
            return named('programme_ids', programme['id'])
        cohort = h.configure('cohorts', {'name': 'Synthetic late cohort', 'programme_id': programme['id'], **YEAR})['record']
        kind = h.configure('rotation_types', {'name': 'Synthetic late rotation', 'starts_on': '2026-01-01',
                                              'leave_policy': 'allowed'})['record']
        h.configure('rotations', {'person_id': person, 'cohort_id': cohort['id'], 'rotation_type_id': kind['id'],
                                  'starts_on': '2026-10-01', 'ends_on': '2026-11-01'})
        return named('cohort_ids', cohort['id']) if about == 'cohort' else named('rotation_type_ids', kind['id'])
    if about == 'clinic tag':
        return named('service_ids', tag('services', h.seed['services'][0])['id'])
    if about == 'clinic':
        row = h.configure('services', {'name': 'Synthetic late clinic', 'starts_on': '2020-01-01'})['record']
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': row['id'], 'starts_on': '2020-01-01'})
        h.seed['services'][0] = row['id']
        return named('service_ids', row['id'])
    if about == 'duty type':
        h.seed['type'] = extra_type(h)['id']
        return named('assignment_type_ids', h.seed['type'])
    old = room(h)
    row = h.configure('locations', {'name': f'Synthetic late {about}', 'location_type_id': old['location_type_id'],
                                    'starts_on': '2020-01-01', 'capacity': 50})['record']
    if about == 'room':
        h.seed['locations'][0] = row['id']
    else:
        fields = ('name', 'location_type_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
        h.configure('locations', {**{key: old[key] for key in fields if key in old}, 'parent_id': row['id']},
                    old['id'], old['revision'])
    return named('location_ids', row['id'])


HOLIDAY, ELSEWHERE = ('2026-10-09', '2026-10-10'), ('2026-11-09', '2026-11-10')
EDITS = ('date set', 'clinic tag', 'area', 'reopened rank')


def known_entry(h, about, joined=False):
    """An entry the draft knows, the scope that names it, and the everyday edits that put the duties in and out."""
    person, clinic = h.seed['people'][0], h.seed['services'][0]

    def named(field, value):
        return {'conditions': {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}}

    def tag(row, change):
        now = next(item for item in h.get('admin', '/api/catalogues?include=tags')['tags'] if item['id'] == row['id'])
        return h.command('admin', 'tag.members', {change: [{'kind': 'services', 'id': clinic}], 'reason': 'Synthetic'}, row['id'], now['revision'])

    def place(parent):
        now = room(h)
        fields = ('name', 'location_type_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
        return h.configure('locations', {**{key: now[key] for key in fields if key in now}, 'parent_id': parent}, now['id'], now['revision'])

    def dated(kind, value):
        now = next(item for item in h.get('admin', f'/api/catalogues?include={kind}')[kind] if item['id'] == row['id'])
        return h.configure(kind, value, now['id'], now['revision'])

    if about == 'clinic tag':
        row = h.configure('tags', {'name': 'known-clinics', 'labels': ['services']})['record']
        scope, enter, leave = named('service_ids', row['id']), lambda: tag(row, 'add'), lambda: tag(row, 'remove')
    elif about == 'area':
        row = h.configure('locations', {'name': 'Known area', 'location_type_id': room(h)['location_type_id'],
                                        'starts_on': '2020-01-01', 'capacity': 50})['record']
        scope, enter, leave = named('location_ids', row['id']), lambda: place(row['id']), lambda: place(None)
    elif about == 'date set':
        def value(days):
            return {'name': 'Public holidays', 'entries': [{'name': 'Synthetic holiday', 'first_day': days[0], 'last_day': days[1]}]}
        row = h.configure('date_sets', value(ELSEWHERE))['record']
        scope = named('date_set_ids', row['id'])
        enter, leave = lambda: dated('date_sets', value(HOLIDAY)), lambda: dated('date_sets', value(ELSEWHERE))
    else:
        rank = {'name': 'Known rank', 'starts_on': '2020-01-01'}
        row = h.configure('categories', {**rank, 'ends_on': '2026-10-01'})['record']
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': row['id'], 'starts_on': '2020-01-01'})
        scope = named('category_ids', row['id'])
        enter, leave = lambda: dated('categories', {**rank, 'ends_on': None}), lambda: dated('categories', {**rank, 'ends_on': '2026-10-01'})
    if joined:
        enter()
    return scope, enter, leave


def step(h, rota, action, role='coordinator'):
    reply = h.command(role, f'workspace.{action}', {'reason': 'Synthetic decision'}, rota['id'],
                      h.detail(rota)['workspace']['revision'], status=(200, 409, 422))
    if error := reply.get('error'):
        found = {row['code'] for row in (error.get('details') or {}).get('findings', []) if row.get('severity') == 'error'}
        return f"refused: {error['code']} {sorted(found)}"
    return 'accepted'


def review(h, rota, log):
    """Take the rota as far as it goes and note every answer."""
    causes = h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes']
    log['Fix list'] = sorted({key.split('|')[0] for cause in causes if cause['level'] == 'must' for key in cause['finding_keys']})
    preview = h.command('coordinator', 'workspace.baseline.refresh.preview', {}, rota['id'],
                        h.detail(rota)['workspace']['revision'], status=(200, 409, 422))
    log['Changes offered'] = [(row['source'], row['status'], row['mandatory']) for row in preview.get('changes', ())]
    for action, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
        log[action] = step(h, rota, action, role)
        if log[action] != 'accepted':
            break
    log['status'] = h.detail(rota)['workspace']['status']


def worked(h, days=(FRIDAY, SATURDAY), rota=None, people=None):
    rota = rota or h.workspace()
    for day in days:
        rota = h.shift(rota, *day, people=people)['workspace']
    return rota


def assert_held(log, code):
    assert log['status'] == 'draft' and code in log['Fix list'] and code in log['submit'], json.dumps(log, indent=1)


@pytest.mark.parametrize('about,limit', [*(('rank', limit) for limit in LIMITS), *((about, 'days in a row') for about in PERSON_LISTS[1:]),
                                         ('clinic tag', 'days in a row'), ('area around the room', 'days in a row')])
def test_the_draft_and_submit_hold_a_limit_on_a_later_entry(h, about, limit):
    rule, code = LIMITS[limit]
    rota, log = worked(h), {}
    h.policy(rule, add_entry(h, about))
    review(h, rota, log)
    assert_held(log, code)


def test_the_same_limit_holds_for_a_rank_the_draft_knows(h):
    rule, code = LIMITS['days in a row']
    h.policy(rule, add_entry(h, 'rank'))
    log = {}
    review(h, worked(h), log)
    assert_held(log, code)


@pytest.mark.parametrize('about', SESSION_LISTS[2:])
def test_a_limit_holds_on_sessions_at_a_later_entry(h, about):
    rule, code = LIMITS['days in a row']
    rota, log = h.workspace(), {}
    scope = add_entry(h, about)
    for day in (FRIDAY, SATURDAY):
        reply = h.shift(h.detail(rota)['workspace'], *day, status=(200, 409, 422))
        if 'error' in reply:
            pytest.fail(f"the draft refuses a session at a later {about}: {reply['error']}")
    h.policy(rule, scope)
    review(h, rota, log)
    assert_held(log, code)


@pytest.mark.parametrize('about', ('rank', 'skill', 'tag', 'programme'))
def test_publish_refuses_an_approved_rota_that_breaks_a_limit_on_a_later_entry(h, about):
    rule, code = LIMITS['days in a row']
    rota = worked(h)
    assert [step(h, rota, 'submit'), step(h, rota, 'approve', 'approver')] == ['accepted'] * 2
    h.policy(rule, add_entry(h, about))
    published = step(h, rota, 'publish')
    assert code in published and h.detail(rota)['workspace']['status'] == 'approved', published


def test_a_refreshed_draft_holds_a_limit_on_a_later_rank(h):
    rule, code = LIMITS['days in a row']
    rota, log = worked(h), {}
    h.policy(rule, add_entry(h, 'rank'))
    review(h, h.refresh_draft_baseline(h.detail(rota)['workspace']), log)
    assert_held(log, code)


@pytest.mark.parametrize('about,first', [('rank', True), *((about, False) for about in PERSON_LISTS)])
def test_auto_schedule_holds_a_limit_on_a_later_entry(h, about, first):
    """Only this person is free for the second day, so the place stays open. `first`: the draft knows the entry."""
    use_cp_sat(h)
    person, *others = h.seed['people']
    rule = LIMITS['days in a row'][0]
    if first:
        h.policy(rule, add_entry(h, about))
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', **WEEK,
                                                         'private_reason': 'Synthetic leave'})
    rota = h.shift(h.shift(h.workspace(), *FRIDAY, people=[person])['workspace'], *SATURDAY, people=[])['workspace']
    if not first:
        h.policy(rule, add_entry(h, about))
    rota = h.detail(rota)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings, scheduler=partial(generate, time_budget_seconds=5))
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded', job.get('error_code')
    assert not job['result'].get('additions'), 'Auto-schedule placed the person on the second day in a row'


@pytest.mark.parametrize('about', EDITS)
def test_a_limit_older_than_the_draft_holds_after_an_everyday_edit(h, about):
    rule, code = LIMITS['days in a row']
    scope, enter, _ = known_entry(h, about)
    h.policy(rule, scope)
    rota, log = worked(h), {}
    enter()
    review(h, rota, log)
    assert_held(log, code)


@pytest.mark.parametrize('about', EDITS)
def test_a_limit_lets_go_of_what_left_its_list_as_in_a_new_draft(h, about):
    """The draft was made while the limit reached these duties; today it does not, and no new draft would hold them."""
    rule, code = LIMITS['days in a row']
    scope, _, leave = known_entry(h, about, joined=True)
    h.policy(rule, scope)
    rota = worked(h)
    assert code in h.lifecycle(rota, 'submit', status=422)['error']['details']['findings'][0]['code']
    leave()
    assert step(h, rota, 'submit') == 'accepted'


PERIOD = {'metric': 'duties', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
WORKLOAD = {
    'duties in a period': ({'kind': 'block_quota', **PERIOD, 'comparison': 'maximum', 'amount': 1}, 'QUOTA_ABOVE_MAXIMUM'),
    'no duties in a period': ({'kind': 'block_quota', **PERIOD, 'comparison': 'maximum', 'amount': 0}, 'QUOTA_ABOVE_MAXIMUM'),
    'no duties a week': ({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, 'MAX_DUTIES'),
    'hours a week': ({'kind': 'max_hours', 'hours': 5, 'window': 'week'}, 'MAX_HOURS')}


@pytest.mark.parametrize('limit', WORKLOAD)
def test_auto_schedule_and_submit_agree_on_every_kind_of_workload_limit(h, limit):
    use_cp_sat(h)
    rule, code = WORKLOAD[limit]
    person, *others = h.seed['people']
    scope, enter, _ = known_entry(h, 'date set')
    h.policy(rule, scope)
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', **WEEK,
                                                         'private_reason': 'Synthetic leave'})
    first = [] if limit.startswith('no ') else [person]
    rota = h.shift(h.shift(h.workspace(), *FRIDAY, people=first)['workspace'], *SATURDAY, people=[])['workspace']
    enter()
    rota = h.detail(rota)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings, scheduler=partial(generate, time_budget_seconds=5))
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded' and not job['result'].get('additions'), job.get('error_code')
    h.command('coordinator', 'workspace.archive', {'reason': 'Synthetic'}, rota['id'], h.detail(rota)['workspace']['revision'])
    assert code in step(h, worked(h, rota=h.workspace('By hand')), 'submit')


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
def test_both_schedulers_keep_a_holiday_added_after_the_draft(h, engine):
    if engine == 'cp_sat':
        use_cp_sat(h)
    person, *others = h.seed['people']
    scope, enter, _ = known_entry(h, 'date set')
    h.policy(LIMITS['days in a row'][0], scope)
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', **WEEK,
                                                         'private_reason': 'Synthetic leave'})
    rota = h.shift(h.shift(h.workspace(), *FRIDAY, people=[person])['workspace'], *SATURDAY, people=[])['workspace']
    enter()
    rota = h.detail(rota)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
    options = {'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}
    assert process_one(h.app.state.engine, settings=h.settings, **options)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded' and not job['result'].get('additions'), job.get('error_code')


def test_an_approved_and_then_reopened_rota_holds_the_limit(h):
    rule, code = LIMITS['days in a row']
    scope, enter, _ = known_entry(h, 'date set')
    h.policy(rule, scope)
    waiting = worked(h)
    assert [step(h, waiting, 'submit'), step(h, waiting, 'approve', 'approver')] == ['accepted'] * 2
    enter()
    assert code in step(h, waiting, 'publish')
    assert step(h, waiting, 'reopen') == 'accepted'
    assert code in step(h, waiting, 'submit')


def test_a_change_of_a_published_rota_holds_the_limit_and_the_publication_stays(h):
    rule, code = LIMITS['days in a row']
    scope, enter, _ = known_entry(h, 'date set')
    h.policy(rule, scope)
    published = h.publish(worked(h, days=(FRIDAY,)))['publication_id']
    evidence = h.get('coordinator', '/api/publications/' + published)
    change = h.workspace('Synthetic change', base=published)
    enter()
    refused = h.shift(h.detail(change)['workspace'], *SATURDAY, status=(200, 422))
    assert code in (str(refused['error']) if 'error' in refused else step(h, change, 'submit'))
    assert h.get('coordinator', '/api/publications/' + published)['snapshot'] == evidence['snapshot']


def test_a_waiting_rota_that_no_moved_entry_concerns_keeps_its_approval(h):
    scope, enter, _ = known_entry(h, 'date set')
    h.policy(LIMITS['days in a row'][0], {'person_id': h.seed['people'][1]})
    h.policy({'kind': 'days_off_run', 'minimum': 2}, scope, severity='advisory')
    rota = worked(h)
    assert [step(h, rota, 'submit'), step(h, rota, 'approve', 'approver')] == ['accepted'] * 2
    enter()
    assert step(h, rota, 'publish') == 'accepted'


def test_advice_keeps_the_lists_the_draft_was_made_with(h):
    """One rule, a mandatory and an advisory line on the same date set: only the mandatory line reads the new days."""
    from .test_rule_catalogue_api import approve, line, propose
    scope, enter, _ = known_entry(h, 'date set')
    where = {'conditions': scope['conditions']['conditions']}
    lines = [line(where=where, numbers={'max': {'value': 1, 'level': level}}) for level in ('mandatory', 'high')]
    lines[1]['weekdays'] = [4, 5]
    record = approve(h, propose(h, 'days_in_a_row', lines, catalogue_version=2)['record'])
    rota = worked(h)
    enter()
    found = [row for row in h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']['findings'] if row['rule_id'] == record['id']]
    assert [row['severity'] for row in found] == ['error']


def test_every_list_a_condition_can_name_is_read_from_today_or_named_here():
    from packages.contracts.schemas import CONDITION_FIELD_DEFINITIONS
    from packages.domain.conditions import SAFETY_SCOPE_DEFINITIONS, TAG_FIELDS
    exceptions = {
        'person_ids': 'people are never captured', 'usual_assignee_ids': 'belongs to the session, whose series the draft keeps',
        'service_ids': 'compares ids; a tag in its place is read from today', 'assignment_type_ids': 'compares ids',
        'eligible_service_ids': 'a person\'s clinic access is never captured', 'department_ids': 'compares ids',
        'rota_ids': 'compares ids', 'workspace_id': 'compares ids', 'roles': 'announcement audiences only'}
    listed = {field['key'] for field in CONDITION_FIELD_DEFINITIONS if field.get('kind')} | {'rota_ids', 'workspace_id', 'department_ids'}
    assert listed == SAFETY_SCOPE_DEFINITIONS.keys() | exceptions.keys()
    assert not SAFETY_SCOPE_DEFINITIONS.keys() & exceptions.keys() and TAG_FIELDS.keys() <= listed


ORDINARY = [*(rule for rule, _ in list(LIMITS.values())[:2]), *(rule for rule, _ in WORKLOAD.values()),
            {'kind': 'block_quota', **PERIOD, 'comparison': 'minimum', 'amount': 3},
            {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 2}]


@pytest.mark.parametrize('about,change', [*((about, 'new entry') for about in (*PERSON_LISTS, *SESSION_LISTS[:2])),
                                          *((about, change) for about in EDITS for change in ('joins', 'leaves'))])
def test_an_old_draft_and_a_new_one_of_the_same_days_say_the_same(h, about, change):
    """The general proof: for every ordinary mandatory limit, what the draft was made with makes no difference."""
    def found(rota):
        rows = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']['findings']
        return sorted((row['code'], row['rule_id'], str(row.get('person_id')), row['severity']) for row in rows)

    if change == 'new entry':
        old = worked(h, rota=h.workspace('Old'))
        scope = add_entry(h, about)
        rules = [h.policy(rule, scope)['id'] for rule in ORDINARY]
    else:
        scope, enter, leave = known_entry(h, about, joined=change == 'leaves')
        rules = [h.policy(rule, scope)['id'] for rule in ORDINARY]
        old = worked(h, rota=h.workspace('Old'))
        (leave if change == 'leaves' else enter)()
    after = found(old)
    assert after == found(worked(h, rota=h.workspace('New')))
    named = {rule for _, rule, _, _ in after}
    assert len(named & set(rules)) >= 6 if change != 'leaves' else not {
        rule for code, rule, _, _ in after if rule in rules and code != 'QUOTA_BELOW_MINIMUM'}, after


def test_a_blank_strength_reads_today_in_the_week_in_which_it_is_a_must(h):
    """The person's line leaves its strength blank: a must in the first week, advice in the second."""
    from .test_rule_catalogue_api import approve, line, person, propose
    scope, enter, _ = known_entry(h, 'date set')
    week = {'max_duties': {'window': 'week'}}
    lines = [line(numbers={'max': {'value': 6, 'level': 'mandatory'}}, settings=week, ends_on='2026-10-11'),
             line(numbers={'max': {'value': 6, 'level': 'high'}}, settings=week, starts_on='2026-10-11'),
             line(who=person(h.seed['people'][0]), where={'conditions': scope['conditions']['conditions']},
                  numbers={'max': {'value': 1, 'level': None}}, settings=week)]
    reply = propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])
    record = approve(h, reply['record'])
    duties = [tuple(f'2026-10-{day}T{hour}:00+02:00' for hour in ('08:00', '12:00')) for day in ('09', '10', '16', '17')]

    def found(rota):
        rows = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']['findings']
        return sorted((row['severity'], row['start'][:10]) for row in rows if row['rule_id'] == record['id'])

    old = worked(h, days=duties, rota=h.workspace('Old', '2026-10-04', '2026-10-18'))
    assert found(old) == []
    now = next(row for row in h.get('admin', '/api/catalogues?include=date_sets')['date_sets'])
    h.configure('date_sets', {'name': now['name'], 'entries': [{'name': 'Synthetic holidays', 'first_day': '2026-10-09',
                                                                'last_day': '2026-10-17'}]}, now['id'], now['revision'])
    after = found(old)
    assert after == found(worked(h, days=duties, rota=h.workspace('New', '2026-10-04', '2026-10-18')))
    assert [day for severity, day in after if severity == 'error'] and all(
        day < '2026-10-11' for severity, day in after if severity == 'error'), after


def test_no_result_made_before_the_repair_is_read_as_valid(h, monkeypatch):
    """An approval and a finished Auto-schedule run made on the draft's own lists; engine numbers stay the same."""
    from apps.api import snapshots, workspace_baselines
    use_cp_sat(h)
    rule, code = LIMITS['days in a row']
    person, *others = h.seed['people']
    scope, enter, _ = known_entry(h, 'date set')
    h.policy(rule, scope)
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', **WEEK,
                                                         'private_reason': 'Synthetic leave'})
    with monkeypatch.context() as earlier:
        earlier.setattr(workspace_baselines, 'bind_todays_lists', lambda data, lists: None)
        earlier.setattr(snapshots, 'DRAFT_POLICY_BASIS', 'an earlier basis')
        earlier.setattr(snapshots, 'REVIEW_POLICY_BASIS', 'an earlier review basis')
        planned = h.shift(h.shift(h.workspace('Planned'), *FRIDAY, people=[person])['workspace'], *SATURDAY, people=[])['workspace']
        waiting = worked(h, rota=h.workspace('Waiting'))
        enter()
        planned = h.detail(planned)['workspace']
        job = h.command('coordinator', 'job.create', {'workspace_id': planned['id'], 'kind': 'generation',
                        'generation_options': {'mode': 'fill_gaps'}}, revision=planned['revision'])['job']
        assert process_one(h.app.state.engine, settings=h.settings, scheduler=partial(generate, time_budget_seconds=5))
        job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
        assert job['result']['additions'], 'the earlier basis places the person'
        assert [step(h, waiting, 'submit'), step(h, waiting, 'approve', 'approver')] == ['accepted'] * 2
    assert code in step(h, waiting, 'publish')
    refused = h.command('coordinator', 'generation.apply', {'workspace_id': planned['id'], 'job_id': job['id'],
                        'reason': 'Synthetic'}, revision=h.detail(planned)['workspace']['revision'], status=(200, 409, 422))
    assert refused['error']['code'].startswith('STALE') or code in str(refused['error']), refused


CHANGED = ('rank', 'skill', 'programme', 'tag', 'clinic tag', 'area')


def dated_blank(h, about):
    """At most one duty a week on a line that leaves its strength blank: a must until 11 October, advice from then on."""
    from .test_rule_catalogue_api import approve, line, person, propose
    week = {'max_duties': {'window': 'week'}}
    if about in ('clinic tag', 'area'):
        scope, enter, _ = known_entry(h, about)
        where = {'where': {'conditions': scope['conditions']['conditions']}}
        who = person(h.seed['people'][0])
    else:
        scope, enter, where = add_entry(h, about), lambda: None, {}
        who = {'conditions': scope['conditions']['conditions']}
    lines = [line(numbers={'max': {'value': 6, 'level': 'mandatory'}}, settings=week, ends_on='2026-10-11', **where),
             line(numbers={'max': {'value': 6, 'level': 'high'}}, settings=week, starts_on='2026-10-11', **where),
             line(who=who, numbers={'max': {'value': 1, 'level': None}}, settings=week, **where)]
    approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    enter()


@pytest.mark.parametrize('about', CHANGED)
def test_a_blank_dated_line_holds_from_check_to_publish_after_a_list_changed(h, about):
    rota = worked(h)
    assert [step(h, rota, 'submit'), step(h, rota, 'approve', 'approver')] == ['accepted'] * 2
    dated_blank(h, about)
    assert 'MAX_DUTIES' in step(h, rota, 'publish')
    assert step(h, rota, 'reopen') == 'accepted'
    log = {}
    review(h, rota, log)
    assert_held(log, 'MAX_DUTIES')


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
@pytest.mark.parametrize('about', CHANGED)
def test_both_schedulers_keep_a_blank_dated_line_after_a_list_changed(h, about, engine):
    if engine == 'cp_sat':
        use_cp_sat(h)
    person, *others = h.seed['people']
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', **WEEK,
                                                         'private_reason': 'Synthetic leave'})
    rota = h.shift(h.shift(h.workspace(), *FRIDAY, people=[person])['workspace'], *SATURDAY, people=[])['workspace']
    dated_blank(h, about)
    rota = h.detail(rota)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
    options = {'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}
    assert process_one(h.app.state.engine, settings=h.settings, **options)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded' and not job['result'].get('additions'), job.get('error_code')
