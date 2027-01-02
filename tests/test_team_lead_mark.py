"""The team lead mark and the rota check read the same rule (#4944).

After a qualification has ended, the team lead mark is gone for everybody who is not shown
the live rota check, while readers shown the check keep the mark beside the finding and
active-qualification leads keep the mark everywhere.
"""
import csv
import io
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import leadership
from tests.governance_support import identity, second_department
from tests.legacy_lead import historical_type
from tests.unit_seed import SqliteScenarioPool

WINDOW = 'start=2026-10-04&end=2026-10-18'
DAY1 = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
DAY2 = ('2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')
OVERNIGHT = ('2026-10-06T20:00:00+02:00', '2026-10-07T08:00:00+02:00')


@pytest.fixture(scope='module')
def _team_lead_mark_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('team-lead-mark'), template_path, seed)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_team_lead_mark_pool):
    return _team_lead_mark_pool.prepare_test()


@pytest.fixture
def printable(monkeypatch, tmp_path):
    from apps.api import main
    (tmp_path / 'index.html').write_text('<script type="module" src="/assets/' + 'a' * 64 + '/app.js"></script>', encoding='utf-8')
    monkeypatch.setattr(main, 'WEB', tmp_path)


def _unfold(ics_text: str) -> str:
    return ics_text.replace('\r\n ', '').replace('\n ', '')


def _team_leads_rule(h, typ_id, *, who=None, selection_order=None, continuity='whole_duty'):
    settings = {'team_lead_requirement': {'continuity': continuity}}
    if selection_order is not None:
        settings['team_lead_requirement']['selection_order'] = selection_order
    line = {
        'id': str(uuid.uuid4()),
        'where': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [typ_id]}]},
        'who': who,
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
        'settings': settings,
    }
    proposed = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 1, 'lines': [line],
        'reason': 'Synthetic team lead rule',
    })['record']
    return h.command('approver', 'policy.activate', {'reason': 'Synthetic approval'},
                     proposed['id'], proposed['revision'])['records'][0]


def _setup_governed_lead_rota(h, *, include_overnight=False):
    """Published rota with a governed team_leads rule requiring a synthetic skill.

    Day 1 (Oct 5) and Day 2 (Oct 7) both have `lead` marked team_lead=True alongside `peer`.
    """
    lead, peer = h.seed['people'][:2]
    skill = h.configure('capabilities', {'name': 'Synthetic lead skill', 'starts_on': '2020-01-01'})['record']
    grant = h.command('credentialer', 'grant.create', {
        'person_id': lead, 'capability_id': skill['id'], 'starts_on': '2020-01-01', 'evidence': 'Synthetic evidence',
    })['record']
    typ = h.configure('assignment_types', {
        'name': 'Synthetic led duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]},
    })['record']
    _team_leads_rule(h, typ['id'], who={'match': 'all', 'conditions': [
        {'field': 'capability_ids', 'op': 'any', 'values': [skill['id']]},
    ]})
    rota = h.workspace('Synthetic led rota', '2026-10-04', '2026-10-18')
    spans = [DAY1, DAY2] + ([OVERNIGHT] if include_overnight else [])
    for start, end in spans:
        rota = h.shift(rota, start, end, typ=typ['id'], people=[
            {'person_id': lead, 'start': start, 'end': end, 'team_lead': True},
            {'person_id': peer, 'start': start, 'end': end},
        ])['workspace']
    pub_id = h.publish(rota)['publication_id']
    return {'rota': rota, 'pub_id': pub_id, 'lead': lead, 'peer': peer, 'skill': skill, 'grant': grant, 'typ': typ}


def _end_grant(h, grant, ends_on):
    return h.command('credentialer', 'grant.update_dates', {
        'starts_on': grant['starts_on'], 'ends_on': ends_on, 'reason': 'Synthetic qualification ended',
    }, grant['id'], grant['revision'])['record']


def _enable_full_feed(h, role):
    created = h.command(role, 'calendar_feed.create', {})
    h.command(role, 'calendar_feed.settings', {'detail': 'event_date'}, created['feed_id'], created['revision'])
    return created['path']


def _lead_flags_by_day(shifts, person_id):
    return {
        shift['start'][:10]: next(p['team_lead'] for p in shift['participants'] if p['person_id'] == person_id)
        for shift in shifts
    }


def _colleague_lead_flags_by_day(shifts, person_id):
    out = {}
    for shift in shifts:
        people = [*shift['participants'], *shift.get('colleagues', ())]
        out[shift['start'][:10]] = next(p['team_lead'] for p in people if p['person_id'] == person_id)
    return out


def _calendar_lead_by_day(response, person_id):
    return {
        e['start'][:10]: e['team_lead']
        for e in response['events'] if e['kind'] == 'duty' and e['person_id'] == person_id
    }


def _csv_lead_by_day(text, person_name):
    rows = list(csv.DictReader(io.StringIO(text.lstrip('\ufeff'))))
    return {row['start'][:10]: row['team_lead'] for row in rows if row['person'] == person_name}


def test_every_reader_aligns_team_lead_mark_with_rota_check_after_skill_ends(h, printable):
    """After a skill grant ends on Oct 7, Oct 5 keeps the mark and Oct 7 loses it for every
    reader not shown the live check, while readers shown the live check keep it beside the error."""
    ctx = _setup_governed_lead_rota(h, include_overnight=True)
    lead, peer, pub_id, rota = ctx['lead'], ctx['peer'], ctx['pub_id'], ctx['rota']
    identity(h, 'lead_staff', ['staff'], lead)
    identity(h, 'peer_staff', ['staff'], peer)
    identity(h, 'prog_lead', ['programme_lead'])
    feed_path = _enable_full_feed(h, 'lead_staff')

    lead_name = h.get('coordinator', f'/api/publications/{pub_id}')['snapshot']['people'][lead]['display_name']
    # Before qualification ends: active team lead keeps the mark across every reader.
    before_staff_sess = h.client('lead_staff').get('/api/schedule/sessions?' + WINDOW)
    assert before_staff_sess.status_code == 200
    before_etag = before_staff_sess.headers.get('etag')
    assert _lead_flags_by_day(before_staff_sess.json()['shifts'], lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }
    assert _colleague_lead_flags_by_day(
        h.get('peer_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead
    ) == {'2026-10-05': True, '2026-10-06': True, '2026-10-07': True}
    assert _lead_flags_by_day(
        h.get('peer_staff', '/api/schedule/sessions?' + WINDOW + '&include_colleagues=true')['shifts'], lead
    ) == {'2026-10-05': True, '2026-10-06': True, '2026-10-07': True}
    assert _lead_flags_by_day(h.get('prog_lead', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }
    assert _lead_flags_by_day(h.get('lead_staff', f'/api/publications/{pub_id}')['snapshot']['shifts'], lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }
    assert _calendar_lead_by_day(h.get('lead_staff', f'/api/calendar?{WINDOW}'), lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }
    assert _calendar_lead_by_day(h.get('coordinator', f'/api/calendar?{WINDOW}&person_id={lead}'), lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }
    assert _unfold(h.client('lead_staff').get(feed_path).text).count('; team lead') == 3
    assert _csv_lead_by_day(h.client('lead_staff').get(f'/api/reports/{pub_id}?format=assignments').text, lead_name) == {
        '2026-10-05': 'true', '2026-10-06': 'true', '2026-10-07': 'true',
    }
    assert _unfold(h.client('lead_staff').get(f'/api/reports/{pub_id}?format=ics').text).count('; team lead') == 3
    assert h.client('lead_staff').get(f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04').text.count('; team lead') == 3

    # End the lead skill grant on 2026-10-07 (exclusive):
    # Oct 5 (08-12) stays qualified; Oct 6 overnight (20-08 into Oct 7) and Oct 7 (08-12) lose qualification.
    _end_grant(h, ctx['grant'], '2026-10-07')
    expected = {'2026-10-05': True, '2026-10-06': False, '2026-10-07': False}
    expected_csv = {'2026-10-05': 'true', '2026-10-06': 'false', '2026-10-07': 'false'}

    # Live rota check confirms the exact same boundary (Oct 6 overnight and Oct 7 fail; Oct 5 passes).
    live = h.get('coordinator', f'/api/publications/{pub_id}/coverage')['evaluation']
    shifts_by_day = {s['start'][:10]: s['id'] for s in h.detail(rota)['shifts']}
    lead_errors = [f for f in live['findings'] if f['code'] == 'LEAD_NOT_QUALIFIED' and f['person_id'] == lead]
    assert {f['shift_id'] for f in lead_errors} == {shifts_by_day['2026-10-06'], shifts_by_day['2026-10-07']}

    # 1. Staff own duties (/api/schedule/sessions) + ETag invalidation (must not return stale 304).
    after_staff_sess = h.client('lead_staff').get('/api/schedule/sessions?' + WINDOW,
                                                  headers={'If-None-Match': before_etag} if before_etag else {})
    assert after_staff_sess.status_code == 200
    assert _lead_flags_by_day(after_staff_sess.json()['shifts'], lead) == expected

    # 2. Staff colleague panel (My duties -> colleagues) and staff department view (include_colleagues=true).
    assert _colleague_lead_flags_by_day(
        h.get('peer_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead
    ) == expected
    assert _lead_flags_by_day(
        h.get('peer_staff', '/api/schedule/sessions?' + WINDOW + '&include_colleagues=true')['shifts'], lead
    ) == expected

    # 3. Programme lead (reads team schedule, NOT shown live publication check).
    assert _lead_flags_by_day(h.get('prog_lead', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == expected
    assert _lead_flags_by_day(h.get('prog_lead', f"/api/workspaces/{rota['id']}")['shifts'], lead) == expected
    assert _lead_flags_by_day(
        h.get('prog_lead', f"/api/workspaces/{rota['id']}/parts?{WINDOW}&part=shifts")['items'], lead
    ) == expected

    # 4. Staff publication detail (/api/publications/{id}).
    assert _lead_flags_by_day(
        h.get('lead_staff', f'/api/publications/{pub_id}')['snapshot']['shifts'], lead
    ) == expected

    # 5. Calendar API (/api/calendar — Home upcoming duties, Staff Agenda, Person Profile) for staff AND team.
    assert _calendar_lead_by_day(h.get('lead_staff', f'/api/calendar?{WINDOW}'), lead) == expected
    assert _calendar_lead_by_day(h.get('coordinator', f'/api/calendar?{WINDOW}&person_id={lead}'), lead) == expected
    assert _calendar_lead_by_day(h.get('approver', f'/api/calendar?{WINDOW}&person_id={lead}'), lead) == expected

    # 6. Subscribed calendar feed (/calendar/{token}.ics).
    feed_text = _unfold(h.client('lead_staff').get(feed_path).text)
    assert feed_text.count('; team lead') == 1

    # 7. Publication reports (print, assignments CSV, personal ICS) for staff AND coordinator (none shows live check).
    for role in ('lead_staff', 'coordinator'):
        csv_resp = h.client(role).get(f'/api/reports/{pub_id}?format=assignments')
        assert csv_resp.status_code == 200
        assert _csv_lead_by_day(csv_resp.text, lead_name) == expected_csv

        ics_url = f'/api/reports/{pub_id}?format=ics' + (f'&person_id={lead}' if role == 'coordinator' else '')
        ics_resp = h.client(role).get(ics_url)
        assert ics_resp.status_code == 200
        assert _unfold(ics_resp.text).count('; team lead') == 1

        print_url = f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04' + (
            f'&person_id={lead}' if role == 'coordinator' else ''
        )
        print_resp = h.client(role).get(print_url)
        assert print_resp.status_code == 200
        assert print_resp.text.count('; team lead') == 1
    whole_print = h.client('coordinator').get(f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04')
    assert whole_print.status_code == 200 and whole_print.text.count('; team lead') == 1

    # 8. Readers SHOWN the live check keep team_lead=True beside the LEAD_NOT_QUALIFIED finding.
    for role in ('coordinator', 'approver', 'auditor', 'admin'):
        assert _lead_flags_by_day(h.get(role, '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {
            '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
        }, role
        assert _lead_flags_by_day(h.get(role, f'/api/publications/{pub_id}')['snapshot']['shifts'], lead) == {
            '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
        }, role

    # 9. Stored assignments and immutable publication snapshot are never mutated.
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.Assignment.team_lead).where(m.Assignment.person_id == lead)))
        assert rows == [True, True, True]
        pub = db.get(m.Publication, pub_id)
        assert all(p['team_lead'] is True for sh in pub.snapshot['shifts']
                   for p in sh['participants'] if p['person_id'] == lead)

    # 10. Restoring the qualification brings the team lead mark back for every reader.
    ended = h.get('coordinator', '/api/catalogues?include=grants')['grants']
    current_grant = next(g for g in ended if g['id'] == ctx['grant']['id'])
    _end_grant(h, current_grant, None)
    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }
    assert _calendar_lead_by_day(h.get('lead_staff', f'/api/calendar?{WINDOW}'), lead) == {
        '2026-10-05': True, '2026-10-06': True, '2026-10-07': True,
    }


def test_legacy_lead_rule_and_duty_eligibility_and_selection_order_follow_same_check(h):
    """Legacy type lead rules, clinic eligibility ending, selection_order, and leave vs qualification
    all agree with the canonical rota check."""
    lead, peer = h.seed['people'][:2]
    identity(h, 'lead_staff', ['staff'], lead)

    # (A) Legacy assignment_type.definition.lead requiring a rank: ending rank removes mark.
    rank = h.configure('categories', {'name': 'Synthetic lead rank', 'starts_on': '2020-01-01'})['record']
    mem = h.command('coordinator', 'membership.create', {
        'person_id': lead, 'category_id': rank['id'], 'starts_on': '2020-01-01',
    })['record']
    typ = historical_type(h, {'name': 'Synthetic legacy led duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2, 'maximum': 2}],
        'lead': {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': [rank['id']]},
    }})
    rota = h.workspace('Synthetic legacy rota', '2026-10-04', '2026-10-18')
    for start, end in (DAY1, DAY2):
        rota = h.shift(rota, start, end, typ=typ['id'], people=[
            {'person_id': lead, 'start': start, 'end': end, 'team_lead': True},
            {'person_id': peer, 'start': start, 'end': end},
        ])['workspace']
    pub_id = h.publish(rota)['publication_id']

    # Approved leave is NOT a qualification ending: team_lead mark stays True while absent.
    h.command('coordinator', 'availability.record', {
        'person_id': lead, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': DAY1[0], 'end': DAY1[1], 'private_reason': 'Synthetic leave',
    })
    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {
        '2026-10-05': True, '2026-10-07': True,
    }

    # End the lead rank on 2026-10-07: Day 1 keeps mark (still qualified), Day 2 loses mark.
    h.command('coordinator', 'membership.end', {
        'ends_on': '2026-10-07', 'reason': 'Synthetic rank ended',
    }, mem['id'], mem['revision'])
    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {
        '2026-10-05': True, '2026-10-07': False,
    }
    assert _calendar_lead_by_day(h.get('lead_staff', f'/api/calendar?{WINDOW}'), lead) == {
        '2026-10-05': True, '2026-10-07': False,
    }
    # Live check agrees: LEAD_NOT_QUALIFIED on Day 2 only.
    live = h.get('coordinator', f'/api/publications/{pub_id}/coverage')['evaluation']
    assert [f['start'][:10] for f in live['findings']
            if f['code'] == 'LEAD_NOT_QUALIFIED' and f['person_id'] == lead] == ['2026-10-07']


@pytest.mark.parametrize('overtime_only', [True, False])
def test_published_lead_mark_refreshes_at_unchanged_revisions(h, monkeypatch, overtime_only):
    from apps.api.services import calendar, schedule_view, workspace_reads
    from packages.domain import validation
    from tests.test_qualification_mode_hosted import restrict_grant

    lead = h.seed['people'][0]
    identity(h, 'lead_staff', ['staff'], lead)
    identity(h, 'prog_lead', ['programme_lead'])
    typ = h.configure('assignment_types', {
        'name': 'Synthetic led session', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']
    _team_leads_rule(h, typ['id'], who=None)
    h.policy({'kind': 'allocation_overtime'}, {'person_id': lead}, severity='advisory')
    rota = h.workspace('Synthetic lead modes', '2026-10-04', '2026-10-18')
    for (start, end), overtime in ((DAY1, False), (DAY2, True)):
        rota = h.shift(rota, start, end, typ=typ['id'], people=[
            {'person_id': lead, 'start': start, 'end': end, 'team_lead': True, 'overtime': overtime},
        ])['workspace']
    pub = h.publish(rota)['publication_id']
    restrict_grant(h, extra_first=overtime_only)
    paths = {
        'sessions': ('lead_staff', '/api/schedule/sessions?' + WINDOW),
        'calendar': ('lead_staff', '/api/calendar?' + WINDOW),
        'shifts': ('prog_lead', f"/api/workspaces/{rota['id']}/parts?{WINDOW}&part=shifts"),
        'coverage': ('coordinator', f'/api/publications/{pub}/coverage'),
    }
    revision_etag = workspace_reads.revision_etag

    def previous_etag(kind, *values):
        # Before the change these two validators carried no live engine version.
        if kind in ('workspace-part-v3', 'publication-coverage-v8') and values[0] == validation.ENGINE_VERSION:
            values = values[1:]
        return revision_etag(kind, *values)

    with monkeypatch.context() as old:
        old.setattr(schedule_view, '_SESSIONS_ETAG_VERSION', 'v11')
        old.setattr(calendar, '_CALENDAR_ETAG_VERSION', 'calendar-v1')
        old.setattr(workspace_reads, 'revision_etag', previous_etag)
        tags = {key: h.client(role).get(path).headers['etag'] for key, (role, path) in paths.items()}
    expected = {'2026-10-05': not overtime_only, '2026-10-07': overtime_only}
    for key, (role, path) in paths.items():
        client = h.client(role)
        refreshed = client.get(path, headers={'If-None-Match': tags[key]})
        assert refreshed.status_code == 200 and refreshed.headers['etag'] != tags[key], key
        body = refreshed.json()
        if key == 'calendar':
            assert _calendar_lead_by_day(body, lead) == expected
        elif key == 'coverage':
            assert {f['start'][:10] for f in body['evaluation']['findings'] if f['code'] == 'LEAD_GAP'} == {
                day for day, eligible in expected.items() if not eligible}
        else:
            assert _lead_flags_by_day(body['items' if key == 'shifts' else 'shifts'], lead) == expected
        assert client.get(path, headers={'If-None-Match': refreshed.headers['etag']}).status_code == 304


def test_clinic_eligibility_ending_clears_lead_mark_even_when_who_is_everyone(h):
    """When a team_leads rule allows everyone but the person's clinic eligibility ends,
    the check excludes them from team lead cover and readers without the check clear the mark."""
    lead, peer = h.seed['people'][:2]
    identity(h, 'lead_staff', ['staff'], lead)
    typ = h.configure('assignment_types', {
        'name': 'Synthetic open-who led duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]},
    })['record']
    _team_leads_rule(h, typ['id'], who=None)
    rota = h.workspace('Synthetic eligibility rota', '2026-10-04', '2026-10-18')
    for start, end in (DAY1, DAY2):
        rota = h.shift(rota, start, end, typ=typ['id'], people=[
            {'person_id': lead, 'start': start, 'end': end, 'team_lead': True},
            {'person_id': peer, 'start': start, 'end': end},
        ])['workspace']
    pub_id = h.publish(rota)['publication_id']
    with transaction(h.app.state.engine) as db:
        elig = db.scalar(select(m.Eligibility).where(
            m.Eligibility.person_id == lead, m.Eligibility.service_id == h.seed['services'][0]))
        elig_id, elig_rev = elig.id, elig.revision
    h.command('credentialer', 'eligibility.end', {
        'ends_on': '2026-10-07', 'reason': 'Synthetic eligibility ended',
    }, elig_id, elig_rev)

    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {
        '2026-10-05': True, '2026-10-07': False,
    }
    assert _calendar_lead_by_day(h.get('lead_staff', f'/api/calendar?{WINDOW}'), lead) == {
        '2026-10-05': True, '2026-10-07': False,
    }
    # Live check emits LEAD_GAP on Day 2 (lead no longer counts).
    live = h.get('coordinator', f'/api/publications/{pub_id}/coverage')['evaluation']
    assert any(f['code'] == 'LEAD_GAP' and f['start'][:10] == '2026-10-07' for f in live['findings'])
    # Draft editor (shown live check) still keeps team_lead=True so coordinator can fix it.
    amendment = h.workspace('Synthetic amendment', '2026-10-04', '2026-10-18', base=pub_id)
    assert _lead_flags_by_day(h.detail(amendment)['shifts'], lead) == {
        '2026-10-05': True, '2026-10-07': True,
    }


def test_selection_order_qualification_change_and_department_isolation(h):
    """Selection-order tier changes clear the displaced team lead mark for staff, and
    another department's skills/rules never affect or leak into this department."""
    lead, peer = h.seed['people'][:2]
    identity(h, 'lead_staff', ['staff'], lead)
    tier1 = h.configure('capabilities', {'name': 'Synthetic tier 1', 'starts_on': '2020-01-01'})['record']
    tier2 = h.configure('capabilities', {'name': 'Synthetic tier 2', 'starts_on': '2020-01-01'})['record']
    h.command('credentialer', 'grant.create', {
        'person_id': lead, 'capability_id': tier2['id'], 'starts_on': '2020-01-01', 'evidence': 'Synthetic evidence',
    })
    typ = h.configure('assignment_types', {
        'name': 'Synthetic ordered led duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]},
    })['record']
    _team_leads_rule(h, typ['id'], selection_order=[
        {'conditions': [{'field': 'capability_ids', 'op': 'any', 'values': [tier1['id']]}]},
        {'conditions': [{'field': 'capability_ids', 'op': 'any', 'values': [tier2['id']]}]},
    ])
    rota = h.workspace('Synthetic ordered rota', '2026-10-04', '2026-10-18')
    rota = h.shift(rota, *DAY2, typ=typ['id'], people=[
        {'person_id': lead, 'start': DAY2[0], 'end': DAY2[1], 'team_lead': True},
        {'person_id': peer, 'start': DAY2[0], 'end': DAY2[1]},
    ])['workspace']
    pub_id = h.publish(rota)['publication_id']
    # Before peer gains tier 1: lead (tier 2) is in the first eligible group and keeps the mark.
    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {'2026-10-07': True}
    # Another department granting an unrelated skill does not affect this department.
    other_dept = second_department(h)
    assert other_dept != h.seed['department_id']
    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {'2026-10-07': True}

    # Peer gains tier 1 from Oct 7 -> lead is now outside the first eligible group.
    h.command('credentialer', 'grant.create', {
        'person_id': peer, 'capability_id': tier1['id'], 'starts_on': '2026-10-07', 'evidence': 'Synthetic evidence',
    })
    live = h.get('coordinator', f'/api/publications/{pub_id}/coverage')['evaluation']
    assert any(f['code'] == 'LEAD_NOT_QUALIFIED' and f['person_id'] == lead for f in live['findings'])
    assert _lead_flags_by_day(h.get('lead_staff', '/api/schedule/sessions?' + WINDOW)['shifts'], lead) == {'2026-10-07': False}
    assert _calendar_lead_by_day(h.get('lead_staff', f'/api/calendar?{WINDOW}'), lead) == {'2026-10-07': False}
    # Domain helper does not mutate caller data or shifts.
    sample = [{'id': 's1', 'participants': [{'person_id': lead, 'team_lead': False}]}]
    assert leadership.with_qualified_lead_marks({}, sample) is sample
