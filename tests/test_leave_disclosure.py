"""How leave shows on planning findings (Configuration › Department settings › Leave on planning issues): none, its type
and dates (the default), or also its note. The server adds `leave` in one place (services/leave_disclosure.py); the
stored check, scores and fingerprints never carry it, and staff never get it."""
import copy
import json
import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from sqlalchemy import text
from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.services.leave_disclosure import disclose_leave, leave_display_mode, leave_wording, overlap_labels
from packages.contracts.schemas import ABSENCE_CATEGORIES, ABSENCE_CATEGORY_LABELS, ABSENCE_REPORT_LABEL, ROLE_NAMES, TEAM_READER_ROLES
from packages.domain.time import aware, now as clock_now
from .governance_support import identity
from .test_planner_why import why

NOTE = 'Synthetic conference leave'


def rota(h, day=None, approved=False):
    """Person 0 on a 4 Oct session while on annual leave 3–5 Oct (with a note); the check is stored on the rota."""
    day = day or clock_now().astimezone(ZoneInfo('Etc/GMT-2')).date().replace(year=2026, month=10, day=4)
    away = h.seed['people'][0]
    w = h.workspace('Leave shown', start=(day - timedelta(days=1)).isoformat(), end=(day + timedelta(days=3)).isoformat())
    w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00')['workspace']
    span = {'start': f'{day - timedelta(days=1)}T00:00:00+02:00', 'end': f'{day + timedelta(days=2)}T00:00:00+02:00', 'private_reason': NOTE}
    if approved:
        from .test_leave_types import request_leave
        request = request_leave(h, **span)['record']
        h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Synthetic decision'}, request['id'], request['revision'])
    else:
        h.command('coordinator', 'availability.record', {'person_id': away, 'kind': 'recorded_leave', 'leave_type': 'Annual leave', **span})
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    return w, away


def setting(h, value, status=200, role='admin'):
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    return h.command(role, 'department.settings', {'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': org['timezone'], 'week_start': org['week_start'],
        'leave_reason_display': value, 'reason': 'How leave shows on planning issues'}, dept['id'], org['revision'], status=status)


def leave_of(h, w, role='coordinator'):
    found = [f for f in h.get(role, '/api/workspaces/' + w['id'])['workspace']['validation']['findings'] if f['code'] == 'UNAVAILABLE']
    assert found
    return [f.get('leave') for f in found]


def test_leave_shows_as_the_department_setting_allows_for_every_planning_role(h):
    day = clock_now().date() + timedelta(days=3)  # the one clock (tests/test_clock_guard.py)
    w, away = rota(h, day)
    assert h.get('admin', '/api/me')['department']['leave_reason_display'] == 'type'
    typed = {'type': 'Annual', 'starts_on': (day - timedelta(days=1)).isoformat(), 'ends_on': (day + timedelta(days=1)).isoformat()}
    for role in ('coordinator', 'approver', 'auditor'):
        assert leave_of(h, w, role) == [typed]
    # The stored check is the validator's own: no leave, no note (the domain is unchanged).
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, w['id']).validation
    assert not any('leave' in f for f in stored['findings']) and NOTE not in json.dumps(stored)
    night = h.detail(w)['shifts'][0]
    rows = why(h, w, [night['id']])['sessions'][0]['rows']
    reasons = [f for r in rows if r['person_id'] == away for f in r['findings'] if f['code'] == 'UNAVAILABLE']
    assert all(f['leave'] == typed for f in reasons)

    saved = setting(h, 'details')
    assert saved['department']['leave_reason_display'] == 'details' and saved['previous']['leave_reason_display'] == 'type'
    assert leave_of(h, w) == [{**typed, 'note': NOTE}]
    assert leave_of(h, w, 'auditor') == [{**typed, 'note': NOTE}]

    setting(h, 'none')
    assert leave_of(h, w) == [None]
    assert NOTE not in json.dumps(h.get('approver', '/api/workspaces/' + w['id']))

    # Staff read no planning findings, and the one disclosure point gives them nothing even if asked.
    h.get('staff', '/api/workspaces/' + w['id'], status=403)
    setting(h, 'details')
    finding = {'code': 'UNAVAILABLE', 'person_id': away, 'start': f'{day}T05:00:00+00:00', 'end': f'{day}T09:00:00+00:00'}
    with transaction(h.app.state.engine) as db:
        dept = h.get('admin', '/api/me')['department']
        staff = SimpleNamespace(department_id=dept['id'], organisation_id=dept['organisation_id'], support_grant_id=None, permits=lambda *r: 'staff' in r)
        assert 'leave' not in disclose_leave(db, staff, [dict(finding)])[0]
        coordinator = SimpleNamespace(**{**vars(staff), 'permits': lambda *r: 'coordinator' in r})
        assert disclose_leave(db, coordinator, [dict(finding)])[0]['leave']['note'] == NOTE


def test_leave_setting_is_admin_only_validated_and_audited(h):
    setting(h, 'secret', status=422)
    setting(h, 'details', status=403, role='coordinator')
    saved = setting(h, 'details')
    assert h.get('coordinator', '/api/me')['department']['leave_reason_display'] == 'details'
    with transaction(h.app.state.engine) as db:
        assert db.query(m.DefinitionHistory).filter(m.DefinitionHistory.kind == 'department_settings').count() >= 1
    # Unset keeps it (the Auto-schedule page saves without it).
    me = h.get('admin', '/api/me')
    payload = {k: v for k, v in saved['previous'].items() if k not in ('leave_reason_display', 'department_revision')}
    kept = h.command('admin', 'department.settings', {**payload, 'department_revision': me['department']['revision'],
                     'reason': 'Unrelated save'}, me['department']['id'], me['organisation']['revision'])
    assert kept['department']['leave_reason_display'] == 'details'


def test_approved_absence_findings_and_flags_read_the_request_text_once(h):
    person = h.seed['people'][0]
    reason, note = 'sick', 'Report note stays behind the setting'
    with transaction(h.app.state.engine, write=True) as db:
        report = m.RequestRecord(department_id=h.seed['department_id'], person_id=person, kind='absence_report',
            start=aware('2026-10-04T08:00:00+02:00'), end=aware('2026-10-04T12:00:00+02:00'),
            private_reason='Legacy free reason', status='approved', created_by=h.seed['identities']['staff'],
            details={'reporter_category': reason, 'note': note, 'document_reference': 'DOC-1'})
        db.add(report); db.flush()
        absence = m.Availability(department_id=h.seed['department_id'], person_id=person, kind='approved_leave',
            start=report.start, end=report.end, leave_type='', private_reason='', recorded_by=h.seed['identities']['coordinator'],
            request_id=report.id)
        db.add(absence); db.flush()
        absence_id = absence.id
    finding = {'code': 'UNAVAILABLE', 'person_id': person, 'start': '2026-10-04T06:00:00+00:00',
               'end': '2026-10-04T10:00:00+00:00', 'availability_id': absence_id,
               'detail': {'leave': {'type': 'Annual leave', 'starts_on': '2026-10-04',
                                    'ends_on': '2026-10-04', 'note': note}},
               'summary': {'leave': 3}}
    nested = {'type': 'Annual leave', 'starts_on': '2026-10-04', 'ends_on': '2026-10-04'}
    for mode, expected in [('none', None), ('type', {'type': ABSENCE_CATEGORY_LABELS[reason], 'starts_on': '2026-10-04', 'ends_on': '2026-10-04'}),
                           ('details', {'type': ABSENCE_CATEGORY_LABELS[reason], 'starts_on': '2026-10-04', 'ends_on': '2026-10-04', 'note': note})]:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).leave_reason_display = mode
            for role in ('approver', 'auditor'):
                actor = SimpleNamespace(department_id=h.seed['department_id'], organisation_id=h.seed['organisation_id'],
                    person_id=h.seed['people'][1], support_grant_id=None, permits=lambda *allowed, role=role: role in allowed)
                body = disclose_leave(db, actor, [copy.deepcopy(finding)])[0]
                flag = overlap_labels(db, actor, [copy.deepcopy(finding)])[0]
                nested_expected = None if expected is None else {**nested, **({'note': note} if mode == 'details' else {})}
                if mode == 'none':
                    assert 'leave' not in body and 'leave' not in body.get('detail', {})
                else:
                    assert body['leave'] == expected and body['detail']['leave'] == nested_expected
                assert body['summary']['leave'] == 3
                assert flag['label'] == ('Unavailable' if expected is None else ABSENCE_CATEGORY_LABELS[reason] +
                                        ((': ' + note) if mode == 'details' else ''))
                if mode == 'none':
                    assert 'leave' not in flag and 'leave' not in flag.get('detail', {})
                else:
                    assert flag['detail']['leave'] == nested_expected
                assert flag['summary']['leave'] == 3
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Availability, absence_id).private_reason == ''


def test_absence_category_read_normalizes_case_without_rewriting(h):
    row = SimpleNamespace(kind='absence_report', person_id='other', private_reason='Legacy free reason',
        details={'reporter_category': 'Sick', 'note': 'Private note'})
    department = SimpleNamespace(leave_reason_display='details')
    actor = SimpleNamespace(person_id='another', support_grant_id=None, permits=lambda *roles: 'coordinator' in roles)
    assert leave_wording(department, actor, row) == {'absence_reason': 'sick', 'note': 'Private note'}


@pytest.mark.parametrize('mode', ['none', 'type', 'details'])
def test_absence_report_privacy_matrix_runs_on_sqlite(h, mode):
    row = SimpleNamespace(kind='absence_report', person_id='owner', private_reason='Private health explanation',
        details={'reporter_category': 'sick', 'note': 'Private report note', 'document_reference': 'Private document'})
    department = SimpleNamespace(leave_reason_display=mode)
    reporter = SimpleNamespace(person_id='owner', support_grant_id=None, permits=lambda *roles: False)
    for role in ('approver', 'auditor'):
        reader = SimpleNamespace(person_id='other', support_grant_id=None, permits=lambda *allowed, role=role: role in allowed)
        own = leave_wording(department, reporter, row)
        shown = leave_wording(department, reader, row)
        assert own == {'absence_reason': 'sick', 'note': 'Private report note', 'document_reference': 'Private document'}
        assert shown == ({'absence_reason': 'sick'} if mode == 'type' else
                         {'absence_reason': 'sick', 'note': 'Private report note', 'document_reference': 'Private document'}
                         if mode == 'details' else {})
        linked = SimpleNamespace(kind='recorded_leave', person_id='owner', private_reason='Legacy report reason',
            absence_report=True, absence_report_category='sick', absence_report_note='Private report note',
            absence_report_reason='Legacy report reason')
        linked_shown = leave_wording(department, reader, linked)
        assert linked_shown.get('label') == (ABSENCE_REPORT_LABEL if mode == 'none' else ABSENCE_CATEGORY_LABELS['sick'])


def test_migration_adds_the_setting_defaulting_to_type(tmp_path):
    """Data safety: 0057 adds one column in place; existing departments show the leave type."""
    from .migration_support import add_historical_admin

    from alembic import command
    from scripts.manage import alembic_config, migrate
    url = 'sqlite:///' + str(tmp_path / 'before.db')
    command.upgrade(alembic_config(url), '0056_department_weekend')
    engine = make_engine(url)
    org, dept = str(uuid.uuid4()), str(uuid.uuid4())
    with engine.begin() as c:
        c.execute(text("INSERT INTO organisations (id, revision, created_at, name, timezone, week_start, input_revision, availability_revision) "
                       "VALUES (:id, 1, '2026-01-01', 'Org', 'Etc/GMT-2', 6, 1, 1)"), {'id': org})
        c.execute(text("INSERT INTO departments (id, revision, created_at, organisation_id, name, generation_defaults) "
                       "VALUES (:id, 1, '2026-01-01', :o, 'Dept', '{}')"), {'id': dept, 'o': org})
        add_historical_admin(c, dept)
    engine.dispose()
    migrate(url)
    engine = make_engine(url)
    try:
        with engine.begin() as c:
            assert c.execute(text('SELECT name, leave_reason_display FROM departments')).fetchall() == [('Dept', 'type')]
    finally:
        engine.dispose()


def test_calendar_absence_wording_follows_the_setting_and_never_hides_a_persons_own(h):
    """A person's Work tab and the calendar read absences from /api/calendar: others' types and notes show only as the
    department setting allows; the person always sees their own record's type."""
    rota(h)
    away = h.seed['people'][0]

    def absence(role):
        events = h.get(role, f'/api/calendar?start=2026-10-03&end=2026-10-06&person_id={away}')['events']
        found = [e for e in events if e['kind'] == 'availability']
        assert len(found) == 1, found
        if role == 'staff':
            assert found[0]['leave'] == {'type': 'Annual', 'starts_on': '2026-10-03', 'ends_on': '2026-10-05'}
        elif value == 'none':
            assert 'leave' not in found[0]
        else:
            expected_leave = {'type': 'Annual', 'starts_on': '2026-10-03', 'ends_on': '2026-10-05'}
            if value == 'details':
                expected_leave['note'] = NOTE
            assert found[0]['leave'] == expected_leave
        return {k: v for k, v in found[0].items() if k in ('label', 'note')}

    assert h.get('staff', '/api/me')['person_id'] == away
    for value, seen in [('type', {'label': 'Annual'}), ('details', {'label': 'Annual', 'note': NOTE}),
                        ('none', {'label': 'On leave or away'})]:
        if value != 'type':
            setting(h, value)
        for role in ('coordinator', 'approver', 'auditor', 'admin'):
            assert absence(role) == seen, (value, role)
        assert absence('staff') == {'label': 'Annual'}  # their own record, whatever the setting


def test_coordinator_absence_choices_are_contract_categories():
    """The coordinator's "Mark absent" words and the reporter's categories are one list (no "other" for "Leave")."""
    from apps.api.services.leave_disclosure import canonical_absence_category
    assert [canonical_absence_category(word.capitalize()) for word in ABSENCE_CATEGORIES] == list(ABSENCE_CATEGORIES)
    assert tuple(ABSENCE_CATEGORY_LABELS) == ABSENCE_CATEGORIES
    assert canonical_absence_category('Leave') == 'leave'
    assert canonical_absence_category('Annual leave, private') is None


def test_a_reporter_cannot_choose_leave_but_every_category_still_reads():
    """DL-035: one reading vocabulary; a staff "Can’t make it" never offers or accepts "leave" (planned leave is a
    Leave request with its approval, balance and overlap checks)."""
    import pydantic
    from packages.contracts import schemas as s
    base = {'kind': 'absence_report', 'publication_id': s.uid() if hasattr(s, 'uid') else '00000000-0000-4000-8000-000000000001',
            'assignment_id': '00000000-0000-4000-8000-000000000002', 'reason': 'Unwell today'}
    for category in s.ABSENCE_REPORTER_CATEGORIES:
        assert s.AbsenceReportInput.model_validate({**base, 'category': category}).category == category
    with pytest.raises(pydantic.ValidationError, match='category'):
        s.AbsenceReportInput.model_validate({**base, 'category': 'leave'})
    assert 'leave' in s.ABSENCE_CATEGORIES and 'leave' not in s.ABSENCE_REPORTER_CATEGORIES
    assert s.ABSENCE_REPORT_LABEL == "Can’t make it"


BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
PERIOD = 'start=2026-10-03&end=2026-10-08'
# (linked to a person, has a programme): a linked account has it by membership, an unlinked one owns it.
ACCOUNTS = {'linked-one-programme': (True, True), 'linked-no-programme': (True, False),
            'unlinked-no-programme': (False, False), 'unlinked-programme-owner': (False, True)}


def lead(h, linked=False, programme=True, roles=()):
    """A programme lead's account, signed in as "lead"; the person who is away is in their programme."""
    away, person = h.seed['people'][:2]
    account = identity(h, 'lead', ['programme_lead', *roles], person=person if linked else None)
    if programme:
        with transaction(h.app.state.engine, write=True) as db:
            row = m.Programme(department_id=h.seed['department_id'], name='Synthetic programme', starts_on=date(2020, 1, 1),
                              owner_identity_id=None if linked else account)
            db.add(row)
            db.flush()
            db.add_all(m.ProgrammeMembership(department_id=row.department_id, programme_id=row.id, person_id=member,
                starts_on=date(2020, 1, 1), ends_on=date(2030, 1, 1)) for member in ([away, person] if linked else [away]))
    return person


def planning_answers(h, w, role):
    """The answers about a rota or a period that word absences, by name."""
    rota_path = f"/api/workspaces/{w['id']}"
    paths = {'rota': rota_path, 'review': rota_path + '/review', 'fix list': rota_path + '/fix-list',
             'short fix list': rota_path + '/fix-list?view=lean', 'summary': rota_path + '/summary',
             'parts': rota_path + f'/parts?{PERIOD}&part=validation',
             'calendar': f'/api/calendar?{PERIOD}', 'timeline': f'/api/timeline?{PERIOD}',
             'board': f'/api/rotation-board?{PERIOD}'}
    return {name: h.get(role, path) for name, path in paths.items()}


def names_the_kind(answer):
    text = json.dumps(answer)
    return any(word in text for word in ('"Annual', NOTE, 'duties_during_approved_leave', 'uring approved leave', 'approved_leave'))


@BOTH
@pytest.mark.parametrize('account', ACCOUNTS)
def test_planning_answers_take_one_wording_for_each_programme_lead_account(h, account):
    linked, programme = ACCOUNTS[account]
    w, away = rota(h, approved=True)
    person = lead(h, linked, programme)
    own_why_shift_id = None
    if linked:
        h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'leave_type': 'Sick leave',
            'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Synthetic own note'})
        w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[person])['workspace']
        w = h.shift(w, start='2026-10-06T13:00:00+02:00', end='2026-10-06T17:00:00+02:00', people=[])['workspace']
        own_why_shift_id = next(shift['id'] for shift in h.detail(w)['shifts'] if not shift['participants'])
        w = h.detail(w)['workspace']
        w = h.lifecycle(w, 'validate')['workspace']
    setting(h, 'details')
    # The control: a coordinator reads the kind in the same answers.
    shown = planning_answers(h, w, 'coordinator')
    assert {name for name, answer in shown.items() if not names_the_kind(answer)} == (set() if programme else {'board'})
    for mode in ('details', 'type', 'none'):
        setting(h, mode)
        answers = planning_answers(h, w, 'lead')
        assert not [name for name, answer in answers.items() if names_the_kind(answer)], mode
        # The rota still says who is unavailable, as strictly as it does for the coordinator, and how to fix it.
        facts = [[(f['code'], f['severity'], f['person_id'], f['shift_id'], f['message']) for f in
                  h.get(role, f"/api/workspaces/{w['id']}")['workspace']['validation']['findings'] if f['code'] == 'UNAVAILABLE']
                 for role in ('lead', 'coordinator')]
        assert facts[0] == facts[1] != []
        if linked:
            lead_findings = h.get('lead', f"/api/workspaces/{w['id']}")['workspace']['validation']['findings']
            own_findings = [f for f in lead_findings if f['code'] == 'UNAVAILABLE' and f['person_id'] == person]
            colleague_findings = [f for f in lead_findings if f['code'] == 'UNAVAILABLE' and f['person_id'] == away]
            assert own_findings and all(f['leave']['type'] == 'Sick' for f in own_findings)
            assert all('leave' not in f for f in colleague_findings)
            own_why_rows = why(h, w, [own_why_shift_id], role='lead', person_id=person)['sessions'][0]['rows']
            colleague_shift_id = next(shift['id'] for shift in h.detail(w)['shifts']
                                     if any(participant['person_id'] == away for participant in shift['participants']))
            colleague_why_rows = why(h, w, [colleague_shift_id], role='lead', person_id=away)['sessions'][0]['rows']
            own_why = [f for row in own_why_rows if row['person_id'] == person for f in row['findings'] if f['code'] == 'UNAVAILABLE']
            colleague_why = [f for row in colleague_why_rows if row['person_id'] == away for f in row['findings'] if f['code'] == 'UNAVAILABLE']
            assert own_why and all(f['leave']['type'] == 'Sick' for f in own_why)
            assert all('leave' not in f for f in colleague_why)
        assert answers['rota']['workspace']['validation']['valid'] is shown['rota']['workspace']['validation']['valid'] is False
        cause, = (row for row in answers['fix list']['causes'] if away in row['person_ids'])
        assert (cause['sentence'], cause['action']['kind'], cause['action']['available']) == (
            'Duties while on leave or away', 'choose_cover', True)
        absences = [row for row in answers['calendar']['events'] if row['kind'] == 'availability']
        assert [row['label'] for row in absences if row['person_id'] == away] == ['On leave or away'] * programme
        assert [row['label'] for row in answers['board']['leave'] if row['person_id'] == away] == ['Leave'] * programme
        # Their own absence keeps its kind in every setting; the calendar lists absences of a lead's programmes only.
        if linked:
            own = [row for row in h.get('lead', f'/api/calendar?{PERIOD}&person_id={person}')['events'] if row['kind'] == 'availability']
            assert [(row['label'], row['leave']['type']) for row in own] == [('Sick', 'Sick')] * programme


@BOTH
@pytest.mark.parametrize('mode', ['type', 'details'])
def test_weekly_unavailability_follows_display_wording(h, mode):
    colleague, own = h.seed['people'][:2]
    lead(h, linked=True, programme=False)
    w = h.workspace('Own weekly availability', start='2026-10-03', end='2026-10-06')
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[own])['workspace']
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[colleague])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.AvailabilityPattern(
            department_id=h.seed['department_id'], person_id=person, weekdays=[6], start_time='07:00', end_time='13:00',
            starts_on=date(2026, 1, 1), ends_on=date(2026, 12, 31), note='Synthetic weekly note', status='active',
            created_by=h.seed['identities']['coordinator'], decided_by=h.seed['identities']['coordinator'], decided_at=clock_now())
            for person in (own, colleague))
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        organisation.input_revision += 1
        organisation.availability_revision += 1
    setting(h, mode)
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    findings = [finding for finding in h.get('lead', f"/api/workspaces/{w['id']}")['workspace']['validation']['findings']
                if finding['code'] == 'UNAVAILABLE']
    own_findings = [finding for finding in findings if finding['person_id'] == own]
    colleague_findings = [finding for finding in findings if finding['person_id'] == colleague]
    assert own_findings and all(finding['leave'] == {
        'type': 'Weekly unavailability', 'starts_on': '2026-10-04', 'ends_on': '2026-10-04'} for finding in own_findings)
    assert colleague_findings and all('leave' not in finding for finding in colleague_findings)


@BOTH
def test_lead_with_audit_reads_notes_only_inside_their_programme(h):
    from .test_leave_types import request_leave

    lead(h, roles=['auditor'])
    trainee = request_leave(h, private_reason=NOTE)['record']
    other = request_leave(h, role='coordinator', person_id=h.seed['people'][2])['record']
    for rows in (h.get('lead', '/api/requests')['requests'], h.get('lead', '/api/requests/all')['items'],
                 [h.get('lead', '/api/requests/all?id=' + r['id'])['item'] for r in (trainee, other)]):
        assert {r['id']: r.get('private_reason') for r in rows} == {trainee['id']: NOTE, other['id']: None}


@BOTH
def test_a_programme_lead_decides_leave_requests_with_the_kind_and_the_note(h):
    from .test_leave_balances import configure
    from .test_leave_types import request_leave
    lead(h)
    configure(h, 20)
    row = request_leave(h, private_reason=NOTE)['record']
    for mode, kind in (('none', 'Leave'), ('type', 'Annual'), ('details', 'Annual')):
        setting(h, mode)
        listed, = h.get('lead', '/api/requests')['requests']
        opened = h.get('lead', '/api/requests/all?id=' + row['id'])['item']
        for item in (listed, opened):
            assert (item['id'], item['leave_type_name'], item['private_reason']) == (row['id'], 'Annual', NOTE)
        assert [line['leave_type_name'] for line in h.get('lead', f"/api/requests/{row['id']}/leave-balances")] == [kind]
    decided = h.command('lead', 'request.decide', {'decision': 'approve', 'reason': 'Synthetic decision'}, row['id'], row['revision'])
    assert decided['record']['status'] == 'approved' and decided['record']['leave_type_name'] == 'Annual'


@BOTH
@pytest.mark.parametrize('role', ['admin', 'coordinator', 'approver', 'auditor'])
def test_a_second_planning_role_reads_what_that_role_reads(h, role):
    w, away = rota(h, approved=True)
    lead(h, roles=[role])
    for mode in ('details', 'type', 'none'):
        setting(h, mode)
        assert leave_of(h, w, 'lead') == leave_of(h, w, role) == leave_of(h, w)
        both, alone = (planning_answers(h, w, reader) for reader in ('lead', role))
        assert {name: names_the_kind(answer) for name, answer in both.items()} == {
            name: names_the_kind(answer) for name, answer in alone.items()}, mode


@pytest.mark.parametrize('mode', ['none', 'type', 'details'])
def test_one_place_chooses_the_level_for_every_role(mode):
    department = SimpleNamespace(leave_reason_display=mode)
    def level(*roles, **options):
        actor = SimpleNamespace(person_id='reader', support_grant_id=None, permits=lambda *asked: bool(set(asked) & set(roles)))
        return leave_display_mode(department, actor, options.pop('person', 'other'), **options)
    for role in ROLE_NAMES:
        expected = mode if role in TEAM_READER_ROLES and role != 'programme_lead' else 'none'
        assert level(role) == level(role, 'programme_lead') == expected
        assert level(role, deciding=True) == (mode if role in TEAM_READER_ROLES else 'none')
    assert level('programme_lead', 'staff') == 'none'
    assert level('programme_lead', deciding=True) == mode and level('staff', deciding=True) == 'none'
    for role in ('programme_lead', 'staff', 'coordinator'):
        assert level(role, person='reader') == 'type' and level(role, person='reader', absence_report=True) == 'details'
