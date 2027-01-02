"""Who leads a published duty, or who supervises whom there, changed: who is told, and what. Taken from #4833 (f6ed09505), where swaps use it."""
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import email_delivery, push_delivery
from packages.contracts import schemas as s
from packages.domain.supervision_teams import shown_role
from .clock_support import freeze_clock
from .governance_support import identity
from .test_governed_leadership import activate, line, proposal
from .test_own_role_after_swap_and_move import LATER, Department
from .test_published_replace_hands_over import booked, colleague, listed, publish, replace, told
from .test_reason_stays_with_its_person import FIRST, SECOND, issued, rota, send, undo  # noqa: F401
from .test_archived_rota_counts import archive, archived_at, day, rotas  # noqa: F401
from .test_archived_rota_withdrawn import deliver, inbox
from .test_planning_groups_drafts import edit
from .test_pwa_push import ready, subscribe  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace


def test_supervision_changes_are_collected_for_each_person_and_not_told_for_a_duty_that_is_over(monkeypatch):
    """One entry for each person with all their duties in it; a duty that has ended, or did not change for them, is not."""
    from datetime import datetime, timezone
    from apps.api.services import published_changes
    from apps.worker.main import roles_text
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc))
    places = {"locations": {"room": {"name": "Room"}}, "services": {}}

    def rota(*sessions):
        def session(day, *people):
            at = {"start": f"2026-10-{day:02}T08:00:00+00:00", "end": f"2026-10-{day:02}T12:00:00+00:00"}
            return {**at, "id": f"d{day}", "lineage_id": f"d{day}", "assignment_type_id": "t", "type_revision": 1,
                    "type_snapshot": {"name": "Clinic"}, "location_id": "room", "cancelled": False, "locked": False,
                    "attributes": {}, "series_id": None, "service_ids": [], "participants": [
                        {**at, "id": f"d{day}-{person}", "person_id": person, "participation": "staff", "overtime": False,
                         "supervisor_person_id": supervisor} for person, supervisor in people]}
        return [session(*row) for row in sessions]

    pair = lambda supervisor: (("A", None), ("B", None), ("T", supervisor))
    before = rota((4, *pair("A")), (5, *pair("A")), (6, *pair("A")), (7, *pair("A"), ("X", None)))
    after = rota((4, *pair("B")), (5, *pair("B")), (6, *pair("B")), (7, *pair("A"), ("Y", None)))
    changes = published_changes.personal_shift_changes(before, after, places, places)
    assert set(changes) == {"A", "B", "T", "X", "Y"}
    for person in "ABT":
        assert [d["start"][:10] for d in changes[person]["added"]] == ["2026-10-05", "2026-10-06"]
    said = {person: roles_text(changes[person]["added"][0], changes[person]["removed"][0]) for person in "ABT"}
    assert said == {"A": " · you no longer supervise a trainee", "B": " · you supervise 1 trainee", "T": " · new supervisor"}
    # The duty of the 7th ends while the two versions are compared: still only X and Y changed on it.
    ticks = iter(datetime(2026, 10, 7, hour, tzinfo=timezone.utc) for hour in range(10, 24))
    freeze_clock(monkeypatch, lambda: next(ticks))  # reads it once itself
    assert set(published_changes.personal_shift_changes(before[3:], after[3:], places, places)) == {"X", "Y"}


@pytest.mark.parametrize('way', ['in_the_list', 'between_colleagues'])
def test_a_trainee_hears_once_that_their_supervisor_was_swapped(rota, way):  # noqa: F811
    """They took no part in the swap and their own duty stays as it is; at the publication they get one notice with the name."""
    department = Department(rota, further=LATER, there=('R', 'P')).publish()
    identity(rota, 'staff_T', ['staff'], department.ids['T'])
    reply = getattr(department, way)('S', 'R')
    sent = send(rota, department.publication, reply) if way == 'in_the_list' else rota.lifecycle(reply['workspace'], 'submit')
    approved = rota.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    notices = told(rota, rota.lifecycle(approved, 'publish')['publication_id'], 'staff_T')
    assert ['new supervisor' in notice['message'] for notice in notices] == [True]
    assert [duty['supervisor'] for duty in notices[0]['duty_changes']['added']] == ['Fictional further supervisor']
    assert rota.get('staff_T', '/api/notifications')['notifications'] == notices


@pytest.mark.parametrize('way,words,now', [
    ('replaced by one who may', 'new supervisor', 'Fictional newcomer'),
    ('handed over to a colleague there', 'new supervisor', 'Fictional colleague'),
    ('replaced, nobody named', 'no supervisor yet', None),
    ('absent', 'no supervisor yet', None),
    ('moved away', 'no supervisor yet', None),
    ('only a colleague is replaced', None, None)])
def test_a_trainee_hears_once_of_each_way_their_supervisor_changes(rota, way, words, now):  # noqa: F811
    """A planner changes the published duty; the trainee's own part of it stays. Without a change for them there is no notice."""
    h = rota
    old, ordinary, trainee = h.seed['people']
    identity(h, 'trainee_login', ['staff'], trainee)
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    here, new = colleague(h, 'Fictional colleague'), colleague(h, 'Fictional newcomer', supervises=way == 'replaced by one who may')
    identity(h, 'colleague_login', ['staff'], here)
    typ = h.configure('assignment_types', {'name': 'Duty with a trainee', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2, 'require_pairing': False}}})['record']['id']
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ, people=[old, here, booked(trainee, supervisor_person_id=old)])['workspace']
    if way == 'moved away':
        w = fast_shift(h, w, *SECOND, people=[ordinary])['workspace']
    publication_id, duty, *other = issued(h, fast_publish(h, w)['publication_id'])

    def again(revision=None):
        if way in {'absent', 'moved away'}:
            place = next(p['id'] for p in duty['participants'] if p['person_id'] == old)
            return h.command('coordinator', 'publication.change', {'shift_id': duty['id'], 'assignment_id': place, 'reason': 'Arrange cover',
                **({'kind': 'move', 'target_shift_id': other[0]['id']} if other else {'kind': 'absence', 'absence_reason': 'sick'})},
                target=publication_id, revision=revision)
        leaving = here if words is None else old
        _, workspace = listed(h, publication_id, leaving, revision)
        pairs = {'replaced by one who may': {trainee: new}, 'handed over to a colleague there': {trainee: here},
                 'replaced, nobody named': {trainee: None}}.get(way)
        return replace(h, publication_id, duty, leaving, new, workspace, pairs=pairs)
    changed = again()
    taken_back = undo(h, publication_id, changed, changed)
    seats = next(shift for shift in h.detail(taken_back['workspace'])['shifts'] if len(shift['participants']) == 3)['participants']
    assert {p['person_id']: p['supervisor_person_id'] for p in seats} == {old: None, here: None, trainee: old}
    changed = again(taken_back['workspace']['revision'])
    publication_id = publish(h, publication_id, changed)[0]
    notices = told(h, publication_id, 'trainee_login')
    assert [words in notice['message'] for notice in notices] == ([True] if words else [])
    assert [duty.get('supervisor') for notice in notices for duty in notice['duty_changes']['added']] == ([now] if words else [])
    assert h.get('trainee_login', '/api/notifications')['notifications'] == notices
    if words:  # the colleague's own duty stays too: they hear only of a trainee who is given to them
        given = told(h, publication_id, 'colleague_login')
        assert ['you supervise 1 trainee' in notice['message'] for notice in given] == ([True] if now == 'Fictional colleague' else [])
        assert [duty['trainees'] for notice in given for duty in notice['duty_changes']['added']] == (
            [[name_of(h, trainee)]] if now == 'Fictional colleague' else [])


def name_of(h, person):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Person, person).display_name


def in_a_draft(h, publication_id, *people):
    """A new draft of the published rota with these people on its one duty, published: (person, role, supervisor)."""
    draft = h.workspace(base=publication_id)
    [duty] = h.detail(draft)['shifts']
    draft = h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'],
        **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}, 'participants': [
            {'person_id': person, 'participation': role, 'supervisor_person_id': supervisor, 'start': duty['start'], 'end': duty['end']}
            for person, role, supervisor in people]}, revision=draft['revision'])['workspace']
    return h.publish(draft)['publication_id']


def with_a_trainee(h, *, needed):
    """A supervisor, their trainee and a colleague who may supervise too; `needed`: the duty requires a named supervisor."""
    supervisor, _, trainee = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    here = colleague(h, 'Fictional colleague')
    typ = h.configure('assignment_types', {'name': 'Duty with a trainee', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2, 'require_pairing': needed}}})['record']['id']
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ, people=[
        booked(supervisor, participation='supervisor'), booked(here, participation='supervisor'),
        booked(trainee, participation='trainee', supervisor_person_id=supervisor)])['workspace']
    return supervisor, trainee, here, *issued(h, fast_publish(h, w)['publication_id'])


def absent(h, publication_id, duty, person):
    return h.command('coordinator', 'publication.change', {'kind': 'absence', 'absence_reason': 'sick', 'reason': 'Reported sick',
        'shift_id': duty['id'], 'assignment_id': next(p['id'] for p in duty['participants'] if p['person_id'] == person)}, target=publication_id)


def test_an_absent_supervisor_leaves_a_must_open_where_a_named_one_is_needed(rota):  # noqa: F811
    """With Setting 2 off (cover first), red in the check and refused; naming a colleague makes it right."""
    h = rota
    from .test_older_problems_stop import switch_older_problems
    switch_older_problems(h, False, absence_can_publish_uncovered=False)
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=True)
    changed = absent(h, publication_id, duty, supervisor)

    def pairing(findings):
        return [(f['person_id'], f['severity']) for f in findings if f['code'] == 'SUPERVISION_PAIRING']
    assert changed['change']['must_fix']
    assert pairing(changed['validation']['findings']) == [(trainee, 'error')]
    refused = send(h, publication_id, changed, status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and pairing(refused['details']['findings']) == [(trainee, 'error')]
    taken_back = undo(h, publication_id, changed, changed)
    comes = colleague(h, 'Fictional newcomer', supervises=False)
    named = replace(h, publication_id, duty, supervisor, comes,
                    listed(h, publication_id, supervisor, taken_back['workspace']['revision'])[1], pairs={trainee: here}, absence_reason='sick')
    _, after = publish(h, publication_id, named)
    assert {p['person_id']: p['supervisor_person_id'] for p in after['participants']} == {comes: None, here: None, trainee: here}


def test_an_absence_withdrawn_after_the_publication_gives_the_trainee_to_nobody(rota):  # noqa: F811
    """The person is free again but not on the duty: the trainee stays without a named supervisor, also when they come back."""
    h = rota
    supervisor, trainee, here, publication_id, duty = with_a_trainee(h, needed=False)
    publication_id, duty = publish(h, publication_id, absent(h, publication_id, duty, supervisor))

    def pairs(participants):
        return {p['person_id']: p['supervisor_person_id'] for p in participants}
    alone = {here: None, trainee: None}
    assert pairs(duty['participants']) == alone
    with transaction(h.app.state.engine) as db:
        absence = db.scalar(select(m.Availability).where(m.Availability.person_id == supervisor))
        ident, revision = absence.id, absence.revision
    h.command('coordinator', 'availability.retract', {'reason': 'Was not absent'}, ident, revision)
    assert pairs(issued(h, publication_id)[1]['participants']) == alone
    back = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': duty['id'], 'person_id': supervisor,
        'reason': 'They come after all'}, target=publication_id)
    assert pairs(h.detail(back['workspace'])['shifts'][0]['participants']) == {**alone, supervisor: None}
    _, duty = publish(h, publication_id, back)
    assert pairs(duty['participants']) == {**alone, supervisor: None}
    # What the page calls "Unpaired" for the coordinator (test_client_team_view.py): a trainee who names nobody beside a supervisor.
    assert {p['person_id']: shown_role(p) for p in duty['participants']} == {
        supervisor: 'supervisor', here: 'supervisor', trainee: 'trainee'}
    # Nobody chose a role for who came back, so none is stored.
    assert {p['person_id']: p['participation'] for p in duty['participants']}[supervisor] == 'staff'


def test_a_trainee_hears_it_once_from_a_draft_of_the_published_rota_too(rota):  # noqa: F811
    h = rota
    supervisor, trainee, here, publication_id, _ = with_a_trainee(h, needed=True)
    logins = {'trainee_login': trainee, 'comes_login': (comes := colleague(h, 'Fictional newcomer')), 'here_login': here}
    for login, person in logins.items():
        identity(h, login, ['staff'], person)
    published = in_a_draft(h, publication_id, (comes, 'supervisor', None), (here, 'supervisor', None), (trainee, 'trainee', comes))
    heard = {login: told(h, published, login) for login in logins}
    assert {login: len(rows) for login, rows in heard.items()} == {'trainee_login': 1, 'comes_login': 1, 'here_login': 0}
    assert 'new supervisor' in heard['trainee_login'][0]['message'] and 'you supervise 1 trainee' in heard['comes_login'][0]['message']
    assert [duty['supervisor'] for duty in heard['trainee_login'][0]['duty_changes']['added']] == ['Fictional newcomer']


def test_a_trainee_given_from_one_to_another_is_told_once_to_all_three(rota):  # noqa: F811
    """Everybody's own duty stays. Whoever has the trainee now and whoever had them hear it, with the name; nobody hears it twice."""
    h = rota
    supervisor, trainee, here, publication_id, _ = with_a_trainee(h, needed=True)
    logins = {'trainee_login': trainee, 'had_login': supervisor, 'has_login': here}
    for login, person in logins.items():
        identity(h, login, ['staff'], person)
    published = in_a_draft(h, publication_id, (supervisor, 'supervisor', None), (here, 'supervisor', None), (trainee, 'trainee', here))
    heard = {login: told(h, published, login) for login in logins}
    assert {login: len(rows) for login, rows in heard.items()} == dict.fromkeys(logins, 1)
    for login, words in {'trainee_login': 'new supervisor', 'had_login': 'you no longer supervise a trainee', 'has_login': 'you supervise 1 trainee'}.items():
        assert words in heard[login][0]['message']
    name = name_of(h, trainee)
    assert heard['has_login'][0]['duty_changes']['added'][0]['trainees'] == heard['had_login'][0]['duty_changes']['removed'][0]['trainees'] == [name]


@pytest.mark.parametrize('who', ['a colleague there', 'whoever comes'])
def test_whoever_leads_from_now_on_hears_it_once(rota, who):  # noqa: F811
    """The colleague's own duty stays as it is; they hear only that they lead it now. Nobody else there hears anything."""
    h = rota
    old, here, other = h.seed['people']
    new = colleague(h, 'Fictional newcomer')
    logins = {'here_login': here, 'other_login': other, 'new_login': new}
    for login, person in logins.items():
        identity(h, login, ['staff'], person)
    activate(h, proposal(h, [line(h.seed['type'], [old, here, new])]))
    w = fast_shift(h, fast_workspace(h), *FIRST, people=[booked(old, team_lead=True), here, other])['workspace']
    publication_id, duty = issued(h, fast_publish(h, w)['publication_id'])
    lead = here if who == 'a colleague there' else new
    published, _ = publish(h, publication_id, replace(h, publication_id, duty, old, new, listed(h, publication_id, old)[1], lead=lead))
    heard = {login: told(h, published, login) for login in logins}
    assert {login: len(rows) for login, rows in heard.items()} == {'here_login': int(lead == here), 'other_login': 0, 'new_login': 1}
    for login, person in logins.items():
        assert ['you lead this duty' in notice['message'] for notice in heard[login]] == [person == lead] * len(heard[login])
        assert [bool(row.get('team_lead')) for notice in heard[login] for row in notice['duty_changes']['added']] == [person == lead] * len(heard[login])
        assert h.get(login, '/api/notifications')['notifications'] == heard[login]


def test_the_lead_given_from_one_to_another_is_told_once_to_both(rota):  # noqa: F811
    """Both stay on the duty, and a draft of the published rota makes the other one its lead."""
    h = rota
    had, has, other = h.seed['people']
    logins = {'had_login': had, 'has_login': has, 'other_login': other}
    for login, person in logins.items():
        identity(h, login, ['staff'], person)
    activate(h, proposal(h, [line(h.seed['type'], [had, has])]))
    w = fast_shift(h, fast_workspace(h), *FIRST, people=[booked(had, team_lead=True), has, other])['workspace']
    draft = h.workspace(base=fast_publish(h, w)['publication_id'])
    [duty] = h.detail(draft)['shifts']
    draft = h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'],
        **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
        'participants': [{**booked(person), 'team_lead': person == has} for person in logins.values()]}, revision=draft['revision'])['workspace']
    published = h.publish(draft)['publication_id']
    heard = {login: told(h, published, login) for login in logins}
    assert {login: len(rows) for login, rows in heard.items()} == {'had_login': 1, 'has_login': 1, 'other_login': 0}
    assert 'you no longer lead this duty' in heard['had_login'][0]['message']
    assert ' · you lead this duty' in heard['has_login'][0]['message']


def test_the_words_name_the_role_only_where_it_changed():
    """A duty that reads the same on both sides: its role or overtime changed, or only who leads or supervises."""
    from apps.worker.main import duty_changes_text
    duty = {"type": "Clinic", "location": "Room", "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00",
            "participation": "trainee", "overtime": False, "segments": []}
    at = "Clinic · Room · Mon 05 Oct 2026 08:00–12:00"
    say = lambda was, now: duty_changes_text({"removed": [{**duty, **was}], "added": [{**duty, **now}]}, "UTC")
    assert say({"supervisor_person_id": "a"}, {"supervisor_person_id": "b"}) == (at, at + " · new supervisor")
    assert say({"participation": "staff"}, {}) == (at + " · as staff", at + " · as trainee")
    assert say({}, {"team_lead": True}) == (at, at + " · you lead this duty")
    assert duty_changes_text({"removed": [], "added": [duty]}, "UTC") == ("No duty", at)


LED, STAFF = {"participation": "staff", "team_lead": True}, {"participation": "staff"}
TEACHES = {"participation": "supervisor", "trainee_person_ids": ["t"]}


@pytest.mark.parametrize("was,now,said", [
    ({"supervisor_person_id": "a"}, {"supervisor_person_id": "b", "overtime": True}, " · as trainee, overtime · new supervisor"),
    ({"supervisor_person_id": "a"}, {"overtime": True}, " · as trainee, overtime · no supervisor yet"),
    (LED, {**STAFF, "overtime": True}, " · as staff, overtime · you no longer lead this duty"),
    (TEACHES, {"participation": "supervisor", "overtime": True}, " · as supervisor, overtime · you no longer supervise a trainee"),
    (LED, {**LED, "overtime": True}, " · as staff, overtime"),
    (TEACHES, {**TEACHES, "overtime": True}, " · as supervisor, overtime"),
    (STAFF, {"supervisor_person_id": "a"}, " · as trainee · new supervisor"),
    ({"supervisor_person_id": "a"}, TEACHES, " · as supervisor · you supervise 1 trainee"),
    ({**LED, "overtime": True, "service_ids": ["x"]}, {**LED, "overtime": True, "service_ids": ["y"]}, ""),
    ({**LED, "segments": [{"start": "a"}]}, LED, ""),
], ids=["another supervisor", "supervisor gone", "no longer lead", "no trainee left", "still lead", "same trainee", "becomes a trainee",
        "becomes a supervisor", "only the clinic", "only a part"])
def test_the_words_say_who_leads_and_supervises_also_where_more_of_the_duty_changed(was, now, said):
    """The duty before is found by its own words, so what stays the same is never told as new and what changed is never left out."""
    from apps.worker.main import duty_changes_text
    duty = {"type": "Clinic", "location": "Room", "location_id": "r", "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00",
            "participation": "trainee", "overtime": False, "segments": []}
    assert duty_changes_text({"removed": [{**duty, **was}], "added": [{**duty, **now}]}, "UTC")[1] == "Clinic · Room · Mon 05 Oct 2026 08:00–12:00" + said


def test_a_duty_before_is_compared_with_one_duty_only():
    """Two duties in the same words: each is compared with its own, and one that nothing was there for is new."""
    from apps.worker.main import duty_changes_text
    duty = {"type": "Clinic", "location": "Room", "location_id": "r", "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00",
            "participation": "staff", "overtime": False, "segments": []}
    now = lambda removed, added: duty_changes_text({"removed": removed, "added": added}, "UTC")[1].replace("Clinic · Room · Mon 05 Oct 2026 08:00–12:00", "duty")
    led, more = {**duty, "team_lead": True}, {"overtime": True}
    for added in ([{**led, **more}, {**duty, **more}], [{**duty, **more}, {**led, **more}]):
        assert now([led, duty], added) == "duty · as staff, overtime; duty · as staff, overtime"
    assert now([led], [{**led, **more}, led]) == "duty · you lead this duty; duty"  # the second is the very same one
    assert now([led], [{**led, **more}, {**led, "service_ids": ["y"]}]) == "duty · as staff, overtime; duty · you lead this duty"
    assert now([{**led, "location_id": "other"}], [led]) == "duty · you lead this duty"


def test_equal_duties_cancel_one_occurrence_in_place_even_when_the_label_changed():
    from apps.api.services.published_changes import only_changed
    duty = dict(start="2026-10-05T08:00Z", role_on_duty="staff", segments=[{"start": "08:00"}])
    first = {**duty, "role_on_duty": "supervisor"}
    other = {**duty, "start": "2026-10-06T08:00Z"}
    changed = {**duty, "segments": [{"start": "09:00"}]}
    extra = {**other, "overtime": True}
    change = {"removed": [changed, duty, duty, other, other], "added": [first, other, duty, extra, duty]}
    result = only_changed(change)
    assert result == {"removed": [changed, other], "added": [extra, duty]}
    assert result["added"][1] is duty
    assert result["removed"][1] is other


def test_earlier_duties_reserve_closer_matches_first_and_consume_by_identity():
    from apps.worker.main import earlier_duties
    duty = dict(start="2026-10-25T00:30Z", end="2026-10-26T07:30Z", type="Night", location_id="a")
    led = {**duty, "team_lead": True}
    twin = led.copy()
    taught = {**duty, "trainee_person_ids": ["t"], "segments": [{"start": duty["start"]}]}
    # The two instants both read 01:30 when the clocks go back. Only the first pass requires equal starts.
    later = {**duty, "start": "2026-10-25T01:30Z", "overtime": True}
    change = {"removed": [taught, led, led, twin], "added": [
        later, {**later, "trainee_person_ids": ["t"]}, {**duty, "role_on_duty": "staff"}, later,
    ]}
    first, second, third, last = earlier_duties(change, "Europe/London")
    assert first is twin and second is taught and third is led and last is None


def test_moved_duties_skip_unrelated_starts_and_render_each_side_once_per_stage(monkeypatch):
    from apps.api.services.published_changes import only_changed
    from apps.worker import main
    scans = renders = 0
    render = main.duty_text

    class Duty(dict):
        def items(self):
            nonlocal scans
            scans += 1
            return super().items()

    def counted(row, zone):
        nonlocal renders
        renders += 1
        return render(row, zone)

    monkeypatch.setattr(main, "duty_text", counted)
    change = {side: [Duty(type="Clinic", start=f"2026-10-{day:02}T{hour}:00Z", end=f"2026-10-{day:02}T12:00Z")
                     for day in range(1, 21)] for side, hour in (("removed", "08"), ("added", "09"))}
    assert only_changed(change) == change
    api_scans = scans
    was, now = main.duty_changes_text(change, "UTC")
    assert was.count("08:00–12:00") == now.count("09:00–12:00") == 20
    assert (api_scans, scans - api_scans) == (0, 0)
    assert renders <= 80


def beside_a_trainee(h):
    """The staff member is a trainee on 5 October, with two who may supervise them and a colleague. Returns the published rota,
    who the two are and what gives the people of the duty with one of the two as the supervisor."""
    trainee = h.get('staff', '/api/me')['person_id']
    old, new = [pid for pid in h.seed['people'] if pid != trainee][:2]
    beside = colleague(h, 'Fictional colleague', supervises=False)
    identity(h, 'beside', ['staff'], beside)
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Duty with a trainee', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2, 'require_pairing': False}}})['record']['id']
    start, end = day(5, '08:00', '12:00')
    seat = lambda pid, **more: {'person_id': pid, 'start': start, 'end': end, **more}
    team = lambda supervisor: [seat(old), seat(new), seat(beside), seat(trainee, participation='trainee', supervisor_person_id=supervisor)]
    rota_with = lambda name, supervisor, first='2026-09-28': h.shift(h.workspace(name, first, '2026-10-14'), start, end, typ=typ, people=team(supervisor))['workspace']
    published = h.publish(rota_with('Running rota', old))
    deliver(h)
    return published, old, new, team, rota_with


def heard(h, before):
    return {role: [message for _, message in inbox(h, role)[:len(inbox(h, role)) - count]] for role, count in before.items()}


@pytest.mark.parametrize('changed', [True, False], ids=['another supervisor', 'the same supervisor'])
@pytest.mark.parametrize('sent', [True, False], ids=['the withdrawal was sent', 'the worker stood still'])
def test_a_supervisor_changed_while_the_rota_was_archived_is_told_once_when_it_comes_back(rotas, sent, changed):  # noqa: F811
    """The trainee's own part of the duty stays as it was. Whoever is beside them on it hears nothing of the change, and where
    nothing changed nobody hears anything."""
    h = rotas
    published, old, new, team, _ = beside_a_trainee(h)
    archive(h, published['workspace'])
    if sent:
        deliver(h)
    before = {role: len(inbox(h, role)) for role in ('staff', 'beside')}
    draft = h.command('coordinator', 'workspace.create', {'name': 'Running rota', 'starts_on': '2026-09-28', 'ends_on': '2026-10-14',
                      'replaces_publication_id': published['publication_id']})['workspace']
    [duty] = h.detail(draft)['shifts']
    h.publish(edit(h, draft, duty, team(new))['workspace'] if changed else draft)
    deliver(h)
    deliver(h)
    fresh = heard(h, before)
    assert len(fresh['beside']) == int(sent)  # their duty is back, or never was gone for them
    assert len(fresh['staff']) == int(sent or changed)
    if changed:
        assert '05 Oct' in fresh['staff'][0] and 'as trainee' not in fresh['staff'][0]
        assert sent or 'new supervisor' in fresh['staff'][0]
        shown = h.get('staff', '/api/notifications')['notifications'][0]['duty_changes']['added']
        assert [d['supervisor'] for d in shown] == [name_of(h, new)]


@pytest.mark.parametrize('changed', [True, False], ids=['another supervisor', 'the same supervisor'])
def test_the_same_duty_in_a_new_rota_with_another_supervisor_is_told_as_changed(rotas, changed):  # noqa: F811
    """A rota on the days of an archived one: the very same duty is not gone, but one under somebody else is another one."""
    h = rotas
    published, old, new, _, rota_with = beside_a_trainee(h)
    archive(h, published['workspace'])  # first: until then everybody is on their duty there, and it keeps the days worked
    draft = rota_with('New rota', new if changed else old, '2026-10-04')
    before = {'staff': len(inbox(h))}
    h.publish(draft)
    deliver(h)
    deliver(h)
    assert len([message for message in heard(h, before)['staff'] if 'new supervisor' in message]) == int(changed)


def test_overtime_and_another_supervisor_are_told_together_and_push_and_email_only_point_there(ready):  # noqa: F811
    """One publication changes both. The Inbox has the words and the duty; a push and an e-mail say only that something changed."""
    h = ready
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(
            smtp_enabled=True, sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')
        db.get(m.Person, db.get(m.Identity, h.seed['identities']['staff']).person_id).work_email = 'staff@example.org'
    h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
              'event_defaults': {'duty_changed': {'email': 'on'}}, 'reason': 'All channels'}, revision=2)
    subscribe(h, 'staff')
    published, _, new, team, _ = beside_a_trainee(h)
    before = len(inbox(h))
    draft = h.workspace('Running rota', '2026-09-28', '2026-10-14', base=published['publication_id'])
    [duty] = h.detail(draft)['shifts']
    h.publish(edit(h, draft, duty, [{**p, 'overtime': p.get('participation') == 'trainee'} for p in team(new)])['workspace'])
    deliver(h)
    deliver(h)
    [(_, message)] = inbox(h)[:len(inbox(h)) - before]
    assert '08:00–12:00 · as trainee, overtime · new supervisor' in message.split('Now: ')[1]
    note = h.get('staff', '/api/notifications')['notifications'][0]
    [was], [now] = note['duty_changes']['removed'], note['duty_changes']['added']
    assert (was['overtime'], now['overtime'], now['supervisor']) == (False, True, name_of(h, new))
    with transaction(h.app.state.engine) as db:
        [push] = db.scalars(select(m.PushDelivery).where(m.PushDelivery.notification_id == note['id']))
        [mail] = db.scalars(select(m.EmailDelivery).where(m.EmailDelivery.source_outbox_id == note['outbox_id'],
                                                          m.EmailDelivery.identity_id == h.seed['identities']['staff']))
        config = s.EmailSettings.model_validate(db.get(m.Department, h.seed['department_id']).email_settings)
        words = json.loads(push_delivery.payload(db, push))
        letter = email_delivery._notification_message(db, db.get(m.Outbox, mail.outbox_id), db.get(m.Identity, mail.identity_id), config, h.settings)
        for text in (words['title'] + words['body'], str(letter.get_body(('plain',)).get_content())):
            assert 'supervis' not in text and 'overtime' not in text and 'lead' not in text
        assert words['url'] == '/n/' + note['id'] and '/n/' + note['id'] in str(letter.get_body(('plain',)).get_content())
