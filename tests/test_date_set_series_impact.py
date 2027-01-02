"""Dry-run one shared calendar change against materialised and linked recurring sessions."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_catalogue_preview import preview, state
from .test_date_set_calendars import date_set, opening
from .test_date_set_impact import linked, move, read_only_preview
from .test_requests_unified import leave
from .test_series_date_effects import days, pattern
from .test_series_reconciliation import edit, materialise, template


@pytest.fixture
def editor(h):
    identity(h, 'date-editor', ['admin', 'coordinator'])
    h.client('date-editor')
    return 'date-editor'


def quota(impact, rule, before=False):
    report = impact['before_quota_report'] if before else impact['proposed_validation']['quota_report']
    assert report['complete']
    row, = [r for r in report['rows'] if r['policy_id'] == rule['id']]
    return row['actual'], row['difference'], row['status']


@pytest.mark.parametrize('effect', ['excluded_date_set_ids', 'suspend_default_date_set_ids'])
def test_preview_projects_both_sides_of_linked_minimum_and_rechecks_approved_leave(h, editor, effect):
    dates = date_set(h, '2026-10-12', '2026-10-12')
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 4,
                     'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'proration_bounds': 'none'},
                    {'person_id': h.seed['people'][0]})
    series = template(h, definition={'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': i, 'start_time': '08:00', 'end_time': '12:00'} for i in (6, 0, 2)],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': [h.seed['people'][0]],
        'usual_assignees_fixed': False, effect: [dates['id']]})
    early = materialise(h, series)
    late = materialise(h, series, linked(h, early))
    cmd = move(dates, entries=[dict(dates['entries'][0], first_day='2026-10-04', last_day='2026-10-05')])
    original = state(h), h.detail(early), h.detail(late)

    def check():
        with read_only_preview(h):
            result = preview(h, cmd, editor)
        assert not result['committed'] and 'Family matter' not in str(result)
        impacts = {i['workspace_id']: i for i in result['impacts']}
        return result['source_fingerprint'], impacts[early['id']], impacts[late['id']]

    token, first, second = check()
    assert quota(second, rule, before=True) == (5, 1, 'met')
    assert quota(first, rule)[0] == 1
    assert quota(second, rule) == (4, 0, 'met')
    assert second['proposed_validation']['quota_report']['source_draft']['proposed']
    omit = effect == 'excluded_date_set_ids'
    assert [(r['occurrence_on'], r['action']) for r in first['date_effects']] == [
        (day, 'omit' if omit else 'suspend') for day in ('2026-10-04', '2026-10-05')]
    assert len(first['proposed_validation']['coverage']) == (1 if omit else 3)
    assert len(second['proposed_validation']['coverage']) == 3
    restored, = second['date_effects']
    assert restored['occurrence_on'] == '2026-10-12'
    assert restored['after_participants'] == [{'person_id': h.seed['people'][0], 'source': 'recurring', 'fixed': False}]
    assert h.seed['people'][0] in second['date_people']
    assert check() == (token, first, second)
    assert (state(h), h.detail(early), h.detail(late)) == original

    request = leave(h, day='2026-10-12')
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Cover arranged'},
              request['id'], request['revision'])
    with read_only_preview(h):
        stale = preview(h, {**cmd, 'expected_fingerprint': token}, editor, 409)
    assert stale['error']['code'] == 'STALE_PREVIEW'
    fresh, first, second = check()
    assert fresh != token
    assert quota(second, rule) == (3, -1, 'below_minimum')
    restored, = second['date_effects']
    assert restored['action'] == 'review' and 'REOPEN_UNSAFE' in restored['reasons']
    assert not restored['after_participants'] and restored['skipped'] == ['UNAVAILABLE']
    assert 'QUOTA_BELOW_MINIMUM' in {f['code'] for f in second['introduced']}


def test_opening_closes_only_matching_service_and_keeps_fixed_work_for_review(h, editor):
    dates = date_set(h, '2026-10-30', '2026-10-30')
    opening(h, dates)
    targeted, fixed, other = [pattern(h, usual_assignees_fixed=n == 1, default_person_ids=[h.seed['people'][n]],
        service_ids=[h.seed['services'][int(n == 2)]]) for n in range(3)]
    w = h.command('coordinator', 'workspace.create', {'name': 'Services at the same site',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-06',
        'series_ids': [s['id'] for s in (targeted, fixed, other)]})['workspace']
    before = h.detail(w)
    shifts = {r['series_id']: r for r in before['shifts'] if r['occurrence_on'] == '2026-10-04'}
    with read_only_preview(h):
        impact, = preview(h, move(dates, '2026-10-04'), editor)['impacts']
    rows = {r['series_id']: r for r in impact['date_effects']}
    assert set(rows) == {targeted['id'], fixed['id']}
    assert rows[targeted['id']]['action'] == 'close'
    held = rows[fixed['id']]
    assert held['action'] == 'review' and 'ASSIGNMENT_FIXED' in held['reasons']
    assert held['before_participants'] == held['after_participants']
    assert held['before_participants'][0]['fixed'] and not shifts[fixed['id']]['locked']
    coverage = {r['shift_id']: r for r in impact['proposed_validation']['coverage']}
    assert coverage[shifts[targeted['id']]['id']]['status'] == 'cancelled'
    assert coverage[shifts[other['id']]['id']]['available_eligible'] == 1
    assert h.detail(w) == before


def test_mixed_lineage_cannot_duplicate_a_session_or_hide_a_proven_restore(h, editor):
    dates = date_set(h)
    mixed, healthy = [pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']],
         default_person_ids=[h.seed['people'][n]], service_ids=[h.seed['services'][n]]) for n in range(2)]
    w = h.command('coordinator', 'workspace.create', {'name': 'Partial series',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-07',
        'series_ids': [mixed['id'], healthy['id']]})['workspace']
    legacy = next(r for r in h.detail(w)['shifts'] if r['series_id'] == mixed['id'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Shift, legacy['id'])
        row.occurrence_on = row.series_revision = None
    before = h.detail(w)
    with read_only_preview(h):
        result, = preview(h, move(dates, entries=[]), editor)['impacts']
    assert [(r['series_id'], r['action'], r['reasons']) for r in result['date_effects']] == [
        (mixed['id'], 'review', ['SERIES_LINEAGE_UNKNOWN']), (healthy['id'], 'restore', [])]
    assert len(result['proposed_validation']['coverage']) == 5
    assert h.detail(w) == before


def test_calendar_authority_does_not_grant_sandbox_or_group_assignment_details(h, editor):
    from .test_planning_groups_drafts import group, private

    dates = date_set(h, '2026-10-30', '2026-10-30')
    series = pattern(h, usual_assignees_fixed=False, suspend_default_date_set_ids=[dates['id']])
    w = private(h, role=editor, series_ids=[series["id"]])
    cmd = move(dates, '2026-10-04')
    assert preview(h, cmd, editor)['impacts'] == []
    assert preview(h, cmd, 'coordinator', 403)['error']['code'] == 'FORBIDDEN'
    h.command(editor, 'workspace.share', {'reason': 'Show the draft'}, w['id'], w['revision'])
    with read_only_preview(h):
        hidden, = preview(h, cmd)['impacts']
        own, = preview(h, cmd, editor)['impacts']
    assert hidden['date_effect_counts'] == {'suspend': 1} and 'date_effects' not in hidden
    assert own['date_effects'][0]['before_participants'][0]['source'] == 'recurring'
    group(h, owner=editor)
    integrated = h.command('admin', 'workspace.create', {'name': 'Integrated', 'purpose': 'integrated',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'series_ids': [series['id']]})['workspace']
    with read_only_preview(h):
        restricted = preview(h, cmd, editor)
    impact = next(i for i in restricted['impacts'] if i['workspace_id'] == integrated['id'])
    assert impact['date_effect_counts'] == {'suspend': 1} and 'date_effects' not in impact


@pytest.mark.parametrize('whole', [False, True])
def test_restoring_requires_exact_evidence_for_every_missing_session(h, editor, whole):
    dates = date_set(h, last='2026-10-05')
    series = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']])
    w = h.command('coordinator', 'workspace.create', {'name': 'Omitted sessions', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-06' if whole else '2026-10-07', 'series_ids': [series['id']]})['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        selection = workspace.series_selection[series['id']]
        assert selection['omissions']['2026-10-04'] == [dates['id'], None]
        workspace.series_selection = {series['id']: {**selection, 'omissions': {
            **selection['omissions'], '2026-10-05': None}}}
    before = h.detail(w)
    with read_only_preview(h):
        result, = preview(h, move(dates, entries=[]), editor)['impacts']
    assert [(r['occurrence_on'], r['action'], r['reasons']) for r in result['date_effects']] == [
        ('2026-10-04', 'restore', []), ('2026-10-05', 'review', ['SERIES_LINEAGE_UNKNOWN'])]
    assert len(result['proposed_validation']['coverage']) == len(before['shifts']) + 1
    assert h.detail(w) == before


def test_suspending_defaults_keeps_manual_qualified_cover_and_flags_the_edit(h, editor):
    dates = date_set(h, '2026-10-30', '2026-10-30')
    series = pattern(h, usual_assignees_fixed=False, suspend_default_date_set_ids=[dates['id']])
    w = materialise(h, series)
    row = days(h, w)['2026-10-04']
    alternate = h.seed['people'][1]
    w = edit(h, w, row, participants=[{'person_id': alternate, 'start': row['start'], 'end': row['end']}])
    before = h.detail(w)
    with read_only_preview(h):
        result, = preview(h, move(dates, '2026-10-04'), editor)['impacts']
    held, = result['date_effects']
    assert held['action'] == 'review' and held['reasons'] == ['SERIES_MODIFIED']
    assert held['after_participants'] == [{'person_id': alternate, 'source': 'manual', 'fixed': False}]
    cover = next(r for r in result['proposed_validation']['coverage'] if r['shift_id'] == row['id'])
    assert cover['available_eligible'] == cover['scheduled'] == 1
    assert h.detail(w) == before


def test_linked_later_draft_counts_previously_closed_openings_once_and_loses_its_own(h, editor):
    dates = date_set(h, '2026-10-04', '2026-10-05')
    opening(h, dates)
    series = pattern(h, usual_assignees_fixed=False)
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 13,
                     'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'proration_bounds': 'none'},
                    {'person_id': h.seed['people'][0]})
    early = materialise(h, series)
    late = materialise(h, series, linked(h, early))
    before = h.detail(early), h.detail(late)
    with read_only_preview(h):
        impacts = preview(h, move(dates, '2026-10-12'), editor)['impacts']
    first, second = [next(i for i in impacts if i['workspace_id'] == w['id']) for w in (early, late)]
    assert [(r['occurrence_on'], r['action']) for r in first['date_effects']] == [
        ('2026-10-04', 'reopen'), ('2026-10-05', 'reopen')]
    assert all(r['after_participants'][0]['source'] == 'recurring' for r in first['date_effects'])
    assert [(r['occurrence_on'], r['action']) for r in second['date_effects']] == [('2026-10-12', 'close')]
    assert quota(second, rule, before=True) == (12, -1, 'below_minimum')
    assert quota(second, rule) == (13, 0, 'met')
    assert (h.detail(early), h.detail(late)) == before


def test_superseded_series_and_unselected_series_cannot_supply_an_old_placement(h, editor):
    from .test_series_reconciliation import amend_template

    dates = date_set(h)
    series = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']])
    skipped = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']],
                      default_person_ids=[h.seed['people'][1]], service_ids=[h.seed['services'][1]])
    w = materialise(h, series)
    cmd = move(dates, entries=[])
    with read_only_preview(h):
        result = preview(h, cmd, editor)
    assert [r['series_id'] for r in result['impacts'][0]['date_effects']] == [series['id']]
    amend_template(h, series)
    before = h.detail(w)
    with read_only_preview(h):
        stale = preview(h, {**cmd, 'expected_fingerprint': result['source_fingerprint']}, editor, 409)
        impact, = preview(h, cmd, editor)['impacts']
    assert stale['error']['code'] == 'STALE_PREVIEW'
    assert skipped['id'] not in str(impact['date_effects'])
    assert {(r['action'], tuple(r['reasons'])) for r in impact['date_effects']} == {('review', ('SERIES_CHANGED',))}
    assert len(impact['proposed_validation']['coverage']) == len(before['shifts'])
    assert h.detail(w) == before


def test_department_calendar_drift_requires_baseline_refresh(h, editor):
    from .test_department_quota_calendar import settings

    dates = date_set(h, '2026-10-30', '2026-10-30')
    calendar = opening(h, dates, attach_service=False)
    w = materialise(h, pattern(h, usual_assignees_fixed=False))
    settings(h, operating_calendar_id=calendar['id'])
    before = h.detail(w)
    with read_only_preview(h):
        failure = preview(h, move(dates, '2026-10-04'), editor, 409)
    assert failure['error']['code'] == 'PREVIEW_INPUTS_INCOMPLETE'
    assert h.detail(w) == before


@pytest.mark.parametrize('guard', ['approval', 'accepted', 'exception'])
def test_initially_omitted_dates_respect_approvals_and_participant_exceptions(h, editor, guard):
    dates = date_set(h)
    if guard == 'exception':
        rule = h.policy({'kind': 'max_hours', 'hours': 24, 'window': 'day'}, exception=True)
    w = materialise(h, pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']]))
    if guard == 'exception':
        h.command('coordinator', 'exception.create', {'policy_id': rule['id'], 'person_id': h.seed['people'][0],
                  'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'reason': 'Pending review'})
    else:
        with transaction(h.app.state.engine, write=True) as db:
            workspace = db.get(m.Workspace, w['id'])
            if guard == 'accepted':
                workspace.accepted_issues = [{'key': 'reviewed', 'reason': 'Private review'}]
            else:
                db.add(m.Approval(workspace_id=w['id'], content_revision=workspace.content_revision,
                    approved_by=h.seed['identities']['approver'], fingerprint='f' * 64, reason='Private review'))
    before = h.detail(w)
    with read_only_preview(h):
        result, = preview(h, move(dates, entries=[]), editor)['impacts']
    held, = result['date_effects']
    assert held['action'] == 'review' and held['occurrence_on'] == '2026-10-04'
    assert ('EXCEPTION' if guard == 'exception' else 'APPROVAL') in held['reasons']
    assert not held['after_participants'] and len(result['proposed_validation']['coverage']) == len(before['shifts'])
    assert 'Private review' not in str(result)
    assert h.detail(w) == before


def test_optional_session_stays_omitted_when_usual_people_are_unavailable(h, editor):
    from .test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type
    from .test_closure_proposal import PRIVATE, away_all_week

    dates = date_set(h)
    person = h.seed['people'][0]
    series = _series_with_type(h, 'Optional session', 6, [person], 0, type_id=_zero_min_type(h),
                               usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']])
    away_all_week(h, person)
    w = h.command('coordinator', 'workspace.create', {'name': 'Omitted optional session',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'series_ids': [series['id']]})['workspace']
    for expected in ('REOPEN_UNSAFE', 'OTHER_CLOSURE'):
        if expected == 'OTHER_CLOSURE':
            _absence_policy(h, auto_close=True)
            w = h.refresh_draft_baseline(w)
        with read_only_preview(h):
            impact, = preview(h, move(dates, entries=[]), editor)['impacts']
        held, = impact['date_effects']
        assert held['action'] == 'review' and expected in held['reasons']
        assert held['skipped'] == ['UNAVAILABLE'] and PRIVATE not in str(impact)
        assert not impact['proposed_validation']['coverage'] and not h.detail(w)['shifts']


@pytest.mark.parametrize(('effect', 'approved'), [('excluded_date_set_ids', False), ('suspend_default_date_set_ids', True)])
def test_release_keeps_original_exception_and_linked_quota(h, editor, effect, approved):
    dates = date_set(h, '2026-10-30', '2026-10-30')
    person = h.seed['people'][0]
    policy = h.policy({'kind': 'max_hours', 'hours': 24, 'window': 'day'}, exception=True)
    quota_rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 7,
                           'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'proration_bounds': 'none'},
                          {'person_id': person})
    early = materialise(h, pattern(h, usual_assignees_fixed=False, **{effect: [dates['id']]}))
    late = linked(h, early)
    exc = h.command('coordinator', 'exception.create', {'policy_id': policy['id'], 'person_id': person,
                    'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'reason': 'One protected day'})['record']
    if approved:
        h.command('approver', 'exception.approve', {'reason': 'Independent decision'}, exc['id'], exc['revision'])
    with read_only_preview(h):
        result = preview(h, move(dates, '2026-10-04'), editor)
    impacts = {r['workspace_id']: r for r in result['impacts']}
    held, = impacts[early['id']]['date_effects']
    assert held['action'] == 'review' and ('APPROVAL' if approved else 'EXCEPTION') in held['reasons']
    assert held['before_participants'] == held['after_participants'] == [
        {'person_id': person, 'source': 'recurring', 'fixed': False}]
    assert quota(impacts[late['id']], quota_rule) == (7, 0, 'met')
    assert impacts[late['id']]['date_effects'] == [] and impacts[late['id']]['date_effect_count'] == 0


def third_week(h, middle):
    return h.command('coordinator', 'workspace.create', {'name': 'Third period',
        'starts_on': '2026-10-18', 'ends_on': '2026-10-25', 'context_draft_id': middle['id']},
        hydrate_validation=False)['workspace']


@pytest.mark.parametrize('insert', [False, True])
def test_projected_predecessor_replaces_only_still_matching_publications(h, editor, insert):
    from .unit_seed import fast_publish, fast_shift, fast_workspace

    published_person = h.seed['people'][1]
    fast_publish(h, fast_shift(h, fast_workspace(h), people=[published_person])['workspace'])
    day = '2026-10-04' if insert else '2026-10-30'
    dates = date_set(h, day, day)
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
                     'starts_on': '2026-10-04', 'ends_on': '2026-10-25', 'proration_bounds': 'none'},
                    {'person_id': published_person})
    early = materialise(h, pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']]))
    late = linked(h, early)
    third = third_week(h, late)
    with read_only_preview(h):
        result = preview(h, move(dates, '2026-10-30' if insert else '2026-10-04'), editor)
    impacts = {r['workspace_id']: r for r in result['impacts']}
    effect, = impacts[early['id']]['date_effects']
    assert effect['action'] == ('restore' if insert else 'omit')
    for w in (late, third):
        impact = impacts[w['id']]
        assert impact['date_effects'] == []
        assert quota(impact, rule, before=True)[0] == int(insert)
        assert quota(impact, rule)[0] == int(not insert)
    sources = impacts[third['id']]['proposed_validation']['quota_report']['source_drafts']
    assert [(r['workspace_id'], r.get('proposed', False)) for r in sources] == [
        (late['id'], False), (early['id'], True)]


def test_restricted_quota_and_linked_history_return_only_aggregate_changes(h, editor):
    from .test_planning_groups_drafts import private

    dates = date_set(h, '2026-10-30', '2026-10-30')
    person = h.seed['people'][0]
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 7,
                     'starts_on': '2026-10-04', 'ends_on': '2026-10-25', 'proration_bounds': 'none'},
                    {'person_id': person})
    series = pattern(h, usual_assignees_fixed=False, suspend_default_date_set_ids=[dates['id']])
    draft = private(h, role=editor, series_ids=[series['id']])
    early = h.command(editor, 'workspace.share', {'reason': 'Share'}, draft['id'], draft['revision'])['workspace']
    late = linked(h, early)
    third = third_week(h, late)
    cmd = move(dates, '2026-10-04')
    with read_only_preview(h):
        full = preview(h, cmd, editor)
        restricted = preview(h, cmd)
    detailed = next(r for r in full['impacts'] if r['workspace_id'] == late['id'])
    assert quota(detailed, rule) == (6, -1, 'below_minimum')
    assert 'contributing_assignments' in str(detailed['introduced'])
    last = next(r for r in full['impacts'] if r['workspace_id'] == third['id'])
    assert quota(last, rule, before=True) == (7, 0, 'met')
    assert quota(last, rule) == (6, -1, 'below_minimum')
    hidden = {r['workspace_id']: r for r in restricted['impacts']}
    assert hidden[early['id']]['date_effect_counts'] == {'suspend': 1}
    assert hidden[late['id']]['date_effect_counts'] == {}
    assert hidden[third['id']]['date_effect_counts'] == {}
    assert hidden[third['id']]['introduced_count'] == len(hidden[third['id']]['introduced']) == 1
    assert [hidden[w['id']]['date_effect_count'] for w in (early, late)] == [1, 0]
    assert [f['severity'] for f in hidden[late['id']]['introduced']] == [f['severity'] for f in detailed['introduced']]
    assert all(set(f) == {'severity', 'message'} for r in hidden.values() for f in r['introduced'] + r['resolved'])
    for key in ('proposed_validation', 'before_quota_report', 'saved_draft_validation', 'recited', 'date_people'):
        assert all(key not in r for r in hidden.values())
    names = next(r['date_people'] for r in full['impacts'] if r['workspace_id'] == early['id'])
    shifts = h.detail(early)['shifts']
    for value in [person, names[person], rule['id'], *[s['id'] for s in shifts],
                  *[p['id'] for s in shifts for p in s['participants']]]:
        assert value not in str(restricted)


def test_omitted_series_checks_current_department_hours_before_restoring(h, editor):
    from .test_department_quota_calendar import settings
    from .test_resources_calendars import calendar, update

    dates = date_set(h)
    hours = calendar(h)
    settings(h, operating_calendar_id=hours['id'])
    series = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[dates['id']])
    w = h.command('coordinator', 'workspace.create', {'name': 'Earlier opening', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-05', 'series_ids': [series['id']]})['workspace']
    with transaction(h.app.state.engine) as db:
        proof = db.get(m.Workspace, w['id']).series_selection[series['id']]['omissions']
        assert proof == {'2026-10-04': [dates['id'], None]}
    update(h, 'operating_calendars', hours, definition={**hours['definition'], 'week': [
        {'weekday': 6, 'windows': [{'start_time': '10:00', 'end_time': '12:00'}]}]})
    with read_only_preview(h):
        impact, = preview(h, move(dates, entries=[]), editor)['impacts']
    held, = impact['date_effects']
    assert held['action'] == 'review' and 'OTHER_CLOSURE' in held['reasons']
    assert not impact['proposed_validation']['coverage'] and not h.detail(w)['shifts']


def test_restored_overnight_duty_enters_third_week_without_saved_history(h, editor):
    from .test_department_quota_calendar import settings
    from .test_resources_calendars import calendar

    hours = calendar(h, week=[{'weekday': d, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]}
                              for d in range(7)])
    settings(h, operating_calendar_id=hours['id'])
    dates = date_set(h, '2026-10-10', '2026-10-10')
    rule = h.policy({'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'minimum', 'amount': 3,
                     'starts_on': '2026-10-11', 'ends_on': '2026-10-25', 'proration_bounds': 'none'},
                    {'person_id': h.seed['people'][0]})
    series = template(h, definition={'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': 5, 'start_time': '23:00', 'end_time': '03:00'}],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': [h.seed['people'][0]],
        'usual_assignees_fixed': False, 'excluded_date_set_ids': [dates['id']]})
    early = h.command('coordinator', 'workspace.create', {'name': 'Night before quota',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'series_ids': [series['id']]})['workspace']
    late = linked(h, early)
    third = third_week(h, late)
    assert not h.detail(early)['shifts']
    with read_only_preview(h):
        result = preview(h, move(dates, entries=[]), editor)
    impacts = {r['workspace_id']: r for r in result['impacts']}
    restored, = impacts[early['id']]['date_effects']
    assert (restored['action'], restored['reasons']) == ('restore', [])
    last = impacts[third['id']]
    assert 'source_drafts' not in last['before_quota_report']
    assert quota(last, rule, before=True) == (0, -3, 'below_minimum')
    assert quota(last, rule) == (3, 0, 'met')
    assert not h.detail(early)['shifts']


def test_past_ancestor_baseline_change_invalidates_third_week_review(h):
    from apps.api.workspace_baselines import capture_draft_baseline
    from .test_catalogue_preview import apply
    from .unit_seed import fast_shift, fast_workspace

    cmd = move(date_set(h))
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 3,
              'starts_on': '2026-09-13', 'ends_on': '2026-10-18'}, {'person_id': h.seed['people'][0]})
    early = fast_workspace(h, 'Past ancestor', '2026-09-13', '2026-09-20')
    early = fast_shift(h, early, '2026-09-14T08:00:00+02:00', '2026-09-14T12:00:00+02:00')['workspace']
    middle = h.command('coordinator', 'workspace.create', {'name': 'Past direct context',
        'starts_on': '2026-09-20', 'ends_on': '2026-09-27', 'context_draft_id': early['id']},
        hydrate_validation=False)['workspace']
    late = linked(h, middle)
    result = preview(h, cmd)
    impact, = result['impacts']
    assert impact['workspace_id'] == late['id'] and impact['date_effects'] == []
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, early['id'])
        capture_draft_baseline(db, workspace, h.seed['identities']['coordinator'])
        assert workspace.revision == early['revision']
    assert apply(h, cmd, result['source_fingerprint'], 409)['error']['code'] == 'STALE_PREVIEW'


@pytest.mark.parametrize('past', [False, True])
def test_untouched_or_past_predecessor_keeps_details_for_its_editor(h, editor, past):
    from .unit_seed import fast_shift, fast_workspace

    dates = date_set(h, '2026-10-30', '2026-10-30')
    early = (fast_shift(h, fast_workspace(h, 'Past period', '2026-09-20', '2026-09-27'),
                        '2026-09-21T08:00:00+02:00', '2026-09-21T12:00:00+02:00')['workspace'] if past else h.workspace())
    late = materialise(h, pattern(h, usual_assignees_fixed=False, suspend_default_date_set_ids=[dates['id']]),
                       linked(h, early))
    with read_only_preview(h):
        impact, = preview(h, move(dates, '2026-10-14'), editor)['impacts']
    assert impact['workspace_id'] == late['id'] and 'date_effect_counts' not in impact
    effect, = impact['date_effects']
    assert (effect['occurrence_on'], effect['action']) == ('2026-10-14', 'suspend')
    assert 'proposed_validation' in impact and h.seed['people'][0] in impact['date_people']


@pytest.mark.parametrize('limit', ['sandbox', 'person'])
def test_predecessor_outside_the_editors_reach_still_hides_details(h, editor, limit, monkeypatch):
    from apps.api import baseline_manifest
    from .test_planning_groups_drafts import private
    from .unit_seed import fast_shift, fast_workspace

    dates = date_set(h, '2026-10-30', '2026-10-30')
    if limit == 'sandbox':
        draft = private(h, starts_on='2026-09-20', ends_on='2026-09-27')
        early = h.command('coordinator', 'workspace.share', {'reason': 'Share'}, draft['id'], draft['revision'])['workspace']
    else:
        hidden, people = h.seed['people'][1], baseline_manifest._visible_people
        early = fast_shift(h, fast_workspace(h, 'Past period', '2026-09-20', '2026-09-27'),
                           '2026-09-21T08:00:00+02:00', '2026-09-21T12:00:00+02:00', people=[hidden])['workspace']
        monkeypatch.setattr(baseline_manifest, '_visible_people', lambda db, actor: people(db, actor) - {hidden})
    materialise(h, pattern(h, usual_assignees_fixed=False, suspend_default_date_set_ids=[dates['id']]), linked(h, early))
    with read_only_preview(h):
        impact, = preview(h, move(dates, '2026-10-14'), editor)['impacts']
    assert impact['date_effect_counts'] == {'suspend': 1}
    assert not impact.keys() & {'date_effects', 'date_people', 'proposed_validation',
                                'before_quota_report', 'saved_draft_validation', 'recited'}
    assert all(set(f) == {'severity', 'message'} for f in impact['introduced'] + impact['resolved'])
    if limit == 'person':
        assert hidden not in str(impact)


def test_restored_predecessor_duty_shows_a_rolling_breach_in_the_later_draft(h, editor):
    from .unit_seed import fast_shift

    dates = date_set(h, '2026-10-05', '2026-10-05')
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 7})
    early = materialise(h, template(h, definition={'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}], 'service_ids': [h.seed['services'][0]],
        'default_person_ids': [h.seed['people'][0]], 'usual_assignees_fixed': False,
        'excluded_date_set_ids': [dates['id']]}))
    late = fast_shift(h, linked(h, early), '2026-10-11T08:00:00+02:00', '2026-10-11T12:00:00+02:00')['workspace']
    with read_only_preview(h):
        result = preview(h, move(dates, entries=[]), editor)
    impacts = {i['workspace_id']: i for i in result['impacts']}
    effect, = impacts[early['id']]['date_effects']
    assert (effect['action'], effect['occurrence_on']) == ('restore', '2026-10-05')
    later = impacts[late['id']]
    assert later['date_effects'] == [] and later['before_error_count'] < later['after_error_count']
    assert 'error' in {f['severity'] for f in later['introduced']}


@pytest.mark.parametrize('source', ['series', 'opening'])
def test_omitted_series_moved_to_an_uncaptured_duty_type_asks_for_a_refresh(h, editor, source):
    from .test_absence_closure_automation import _zero_min_type
    from .test_resources_calendars import update

    dates = date_set(h)
    if source == 'opening':
        opening(h, dates)
    series = pattern(h, usual_assignees_fixed=False,
                     **({'excluded_date_set_ids': [dates['id']]} if source == 'series' else {}))
    w = h.command('coordinator', 'workspace.create', {'name': 'Fully omitted', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-05', 'series_ids': [series['id']]})['workspace']
    assert not h.detail(w)['shifts']
    update(h, 'recurring_series', series, assignment_type_id=_zero_min_type(h))
    cmd = move(dates, entries=[])
    with read_only_preview(h):
        failure = preview(h, cmd, editor, 409)
    assert failure['error']['code'] == 'STALE_PREVIEW' and 'duty types' in failure['error']['message']
    h.refresh_draft_baseline(w)
    with read_only_preview(h):
        impact, = preview(h, cmd, editor)['impacts']
    held, = impact['date_effects']
    assert (held['action'], held['reasons']) == ('review', ['SERIES_LINEAGE_UNKNOWN'])


@pytest.mark.parametrize('sid', ['session', None])
def test_every_review_reason_for_one_session_is_kept(sid):
    from apps.api.services.date_set_projection import _effects

    item = {'shift_id': sid, 'series_id': 'series', 'occurrence_on': '2026-10-04', 'action': 'review'}
    row, = _effects([], {}, {}, {}, [], [{**item, 'reasons': ['OTHER_CLOSURE']},
                                         {**item, 'reasons': ['REOPEN_UNSAFE'], 'skipped': ['UNAVAILABLE']}], False)
    assert row['reasons'] == ['OTHER_CLOSURE', 'REOPEN_UNSAFE'] and row['skipped'] == ['UNAVAILABLE']


@pytest.mark.parametrize(('start', 'refused'), [('2026-10-03T23:59:00+02:00', True), ('2026-10-04T00:00:00+02:00', False),
                                                ('2026-10-10T23:59:00+02:00', False), ('2026-10-11T00:00:00+02:00', True)])
def test_projected_duty_outside_its_own_draft_is_refused_before_a_later_draft_counts_it(start, refused):
    from apps.api.errors import Problem
    from apps.api.services.catalogue_preview import _require_within_period

    data = {'organisation': {'timezone': 'Etc/GMT-2'}, 'context_draft': {
        'id': 'middle', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18',
        'history': [{'id': 'early', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}]}}
    changes = {'early': {'moved': {'id': 'moved', 'workspace_id': 'early', 'start': start}, 'omitted': None}, 'unrelated': {'other': {'start': '2020-01-01T00:00:00Z'}}}
    if not refused:
        return _require_within_period(data, changes)
    with pytest.raises(Problem) as error:
        _require_within_period(data, changes)
    assert error.value.code == 'PREVIEW_INPUTS_INCOMPLETE'
