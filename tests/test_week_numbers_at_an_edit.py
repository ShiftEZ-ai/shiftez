"""An edit that breaks the higher number of a week, where the lower one is already accepted with a reason (#5044): it is refused on a draft,
and on a published rota it is listed and cannot be sent."""
import pytest

from packages.domain.validation import finding_observations
from .test_reason_stays_with_its_person import change, place, rota, send  # noqa: F401
from .test_rule_catalogue_api import line, person
from .test_rule_catalogue_in_force import add_policy
from .unit_seed import fast_publish, fast_shift, fast_workspace

WEEKS = {'metric': 'scheduled_hours', 'starts_on': '2026-08-31', 'ends_on': '2026-12-07', 'window_alignment': 'calendar_week'}
LOWER, HIGHER = 10, 12  # the person's number from Friday, everyone's before it
FRIDAY = '2026-10-09'
DUTIES = [('2026-10-07', '08:00', '21:00'), (FRIDAY, '08:00', '12:00'), ('2026-10-10', '08:00', '16:00')]


def accepted(h, level):
    """Four hours on Friday, eight on Saturday: over the lower number, and Saturday has a reason. Wednesday's 13 hours are still free."""
    week, who = {'block_quota': WEEKS}, h.seed['people'][0]
    rows = [line(settings=week, numbers={'max': {'value': HIGHER, 'level': 'mandatory'}}),
            line(who=person(who), settings=week, numbers={'max': {'value': LOWER, 'level': level}}, starts_on=FRIDAY)]
    add_policy(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': rows}, name='Synthetic weekly hours',
               approved_by=h.seed['identities']['approver'], definition={'exception_allowed': True})
    typ = h.configure('assignment_types', {'name': 'Synthetic long duty', 'starts_on': '2026-10-01',
                                           'definition': {'maximum_duration_minutes': 900, 'requirements': []}})['record']['id']
    draft = fast_workspace(h)
    for day, start, end in DUTIES:
        draft = fast_shift(h, draft, f'{day}T{start}:00+02:00', f'{day}T{end}:00+02:00', people=[], typ=typ)['workspace']
    wednesday, friday, saturday = sorted(h.detail(draft)['shifts'], key=lambda row: row['start'])
    draft = place(h, draft, friday, who, None)
    return who, wednesday, place(h, draft, saturday, who, 'Agreed with them' if level == 'mandatory' else None)


def over(findings, *severities):
    """The numbers these findings name, also the ones beneath the visible line."""
    return {row['detail']['amount'] for row in finding_observations({'findings': findings})
            if row['code'] == 'QUOTA_ABOVE_MAXIMUM' and row['severity'] in severities}


@pytest.mark.parametrize('level', ['mandatory', 'medium'])
def test_a_draft_refuses_the_edit_and_names_the_higher_number(rota, level):  # noqa: F811
    h = rota
    who, wednesday, draft = accepted(h, level)
    before = h.detail(draft)['workspace']['validation']['findings']
    assert (over(before, 'error'), over(before, 'warning')) == (set(), {LOWER})
    refused = place(h, draft, wednesday, who, None, status=422)
    assert over(refused['error']['details']['findings'], 'error') == {HIGHER} | ({LOWER} if level == 'mandatory' else set())
    assert h.detail(draft)['workspace']['revision'] == draft['revision']
    # A reason of its own for this duty admits it, as the rule allows; both numbers stay on the list.
    saved = place(h, draft, wednesday, who, 'Agreed with them too')
    after = h.detail(saved)['workspace']['validation']['findings']
    assert (over(after, 'error'), over(after, 'warning')) == (set(), {LOWER, HIGHER})


@pytest.mark.parametrize('level', ['mandatory', 'medium'])
def test_a_published_rota_lists_it_and_does_not_send_it(rota, level):  # noqa: F811
    h = rota
    _, wednesday, draft = accepted(h, level)
    publication_id = fast_publish(h, draft)['publication_id']
    changed = change(h, publication_id, wednesday, 'add', person=0)
    named = {HIGHER} | ({LOWER} if level == 'mandatory' else set())
    assert over(changed['validation']['findings'], 'error') == named
    assert over(send(h, publication_id, changed, status=422)['error']['details']['findings'], 'error') == named
