"""What an earlier build stored while a person's ended line hid everyone's maximum: a published rota keeps it, an open draft says the breach and can be solved."""
import json
from contextlib import contextmanager

from packages.domain import rule_lines
from tests.test_be18_command_latency import edit
from tests.test_blank_strength_stored import breaches, finished_run, numbered, refused_at_apply, rota, stored
from tests.test_generation_superseded_apply import _superseded_apply_sqlite_pool, h  # noqa: F401
from tests.test_rule_catalogue_api import line, person
from tests.test_rule_catalogue_in_force import add_policy

RULE = 'Synthetic weekly duties'


@contextmanager
def earlier_build(patch):
    """The numbers before #4887 and its reading: one own line, whatever its dates, removed the person from the broader line."""
    def lost(direct, lines, *_):
        return direct, sorted({person for w in direct for person in rule_lines.named_people(lines[w])})
    with numbered(patch, 'manual-core-90', 'cp-sat-90', 'bounded-greedy-70') as past:
        past.setattr(rule_lines, '_replaced_throughout', lost)
        past.setattr(rule_lines, '_expanded', lambda text, *more: tuple(rule_lines._expand(json.loads(text), *more)))  # this reading is never kept
        yield


def limits(h):  # noqa: F811
    """Everyone at most two duties a week beside a minimum of none; one person had five until the week before."""
    week = {'block_quota': {'metric': 'duties', 'starts_on': '2026-08-31', 'ends_on': '2026-12-07', 'window_alignment': 'calendar_week'}}
    must = lambda value: {'value': value, 'level': 'mandatory'}  # noqa: E731
    lines = [line(settings=week, numbers={'max': must(2), 'min': must(0)}),
             line(who=person(h.seed['people'][0]), settings=week, numbers={'max': must(5), 'min': must(0)}, ends_on='2026-10-01')]
    return add_policy(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': lines}, name=RULE,
                      approved_by=h.seed['identities']['approver'])


def steps(h, draft):  # noqa: F811
    for step, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
        draft = h.lifecycle(draft, step, role)['workspace']
    return draft


def last_duty_to_someone_else(h, draft):  # noqa: F811
    last = max(h.detail(draft)['shifts'], key=lambda shift: shift['start'])
    return edit(h, draft, last, [{'person_id': h.seed['people'][1], 'start': last['start'], 'end': last['end']}])['workspace']


def test_a_published_rota_keeps_its_answer_and_a_follow_up_is_solved_by_a_change(h, monkeypatch):  # noqa: F811
    rule = limits(h)
    with earlier_build(monkeypatch):
        first = steps(h, rota(h, [h.seed['people'][0]]))
    [publication] = h.get('coordinator', '/api/publications')['publications']
    before = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert before['original_validation']['valid'] and stored(h, first)[1]['valid']
    follow_up = h.workspace('Synthetic follow-up', base=publication['id'])
    follow_up = last_duty_to_someone_else(h, follow_up)
    checked = h.lifecycle(follow_up, 'validate')['validation']
    assert breaches(checked['findings'], rule) == set()
    assert steps(h, h.detail(follow_up)['workspace'])['status'] == 'published'
    assert h.get('coordinator', f"/api/publications/{publication['id']}")['original_validation'] == before['original_validation']


def test_an_open_draft_says_the_breach_and_a_change_solves_it(h, monkeypatch):  # noqa: F811
    rule = limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]])
        assert h.lifecycle(draft, 'validate')['validation']['valid']
        draft = h.detail(draft)['workspace']
    assert draft['validation_current'] is True and h.detail(draft)['workspace']['validation_current'] is False
    fresh = h.lifecycle(draft, 'validate')['validation']
    assert not fresh['valid'] and breaches(fresh['findings'], rule) == {'QUOTA_ABOVE_MAXIMUM'}
    draft = h.detail(draft)['workspace']
    assert steps(h, last_duty_to_someone_else(h, draft))['status'] == 'published'


def test_an_open_draft_goes_out_with_a_reason_and_a_second_person(h, monkeypatch):  # noqa: F811
    limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]])
        h.lifecycle(draft, 'validate')
        draft = h.detail(draft)['workspace']
    h.lifecycle(draft, 'validate')
    draft = h.detail(draft)['workspace']
    [cause] = [c for c in h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")['causes'] if c['level'] == 'must']
    assert cause['acknowledgeable'], cause['sentence']
    sent = h.command('coordinator', 'workspace.submit', {'reason': 'Submit for review', 'acknowledgements': [
        {'cause_id': cause['id'], 'reason': 'The third duty is agreed'}]}, draft['id'], draft['revision'])
    [item] = sent['review_items']
    approved = h.command('approver', 'workspace.approve', {'reason': 'Reviewed', 'decisions': [
        {'item_id': item['id'], 'kind': 'gap', 'accept': True, 'reason': 'Agreed for this week'}]},
        draft['id'], sent['workspace']['revision'])['workspace']
    assert h.lifecycle(approved, 'publish')['workspace']['status'] == 'published'


def test_a_finished_result_of_the_earlier_build_is_never_applied(h, monkeypatch):  # noqa: F811
    limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [])
        job = finished_run(h, draft)
    refused_at_apply(h, draft, job)
