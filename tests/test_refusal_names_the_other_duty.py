"""#4891: a refused rota names the duty of the other rota that stands in the way, also when an amendment is refused.

Rota A is 4 to 10 Oct 2026, rota B the week after. An amendment's check reads the person's duties of both rotas, so its
finding has to stand on the amendment's own duty: only then is "the other duty" the one of the other rota."""
import json
from contextlib import contextmanager

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from tests.test_client_refusal_next_step import said
from tests.test_cross_rota_scoped_rest_safety import A, B, LATE, LIMITS, MORNING, REASON, breaches, limited, published_elsewhere, replan, rota, scope_and_rule
from tests.test_older_problems_stop import switch_older_problems

pytestmark = pytest.mark.invariant(guards=(
    'tests/conftest.py', 'tests/test_cross_rota_scoped_rest_safety.py', 'packages/domain/', 'apps/api/services/series_conflicts.py',
    'apps/api/services/acknowledged_gaps.py', 'apps/api/services/published_changes.py', 'apps/api/services/planning.py'))


def names(finding, other):
    named = finding['detail']['other_duty']
    assert (named['rota'], named['starts_on'], named['ends_on']) == (other[0], *other[1])
    assert (aware(named['start']), aware(named['end'])) == tuple(map(aware, other[2]))
    return named


def refusal(reply, code):
    assert reply['error']['code'] == 'VALIDATION_FAILED'
    [found] = [f for f in reply['error']['details']['findings'] if f['code'] == code and f['severity'] == 'error']
    return found


def nothing_named_is_stored(h, w):
    with transaction(h.app.state.engine) as db:
        assert 'other_duty' not in json.dumps(db.get(m.Workspace, w['id']).validation)


@pytest.mark.parametrize('first', ['the evening', 'the morning'])
@pytest.mark.parametrize('limit', ['rest for every duty', 'no day duty after a late'])
def test_a_refused_draft_names_the_duty_of_the_other_rota(h, limit, first):
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    other, this = rows if first == 'the evening' else rows[::-1]
    h.publish(rota(h, *other, [own]))
    w = rota(h, *this, [own])
    reply = h.lifecycle(w, 'submit', status=422)
    assert names(refusal(reply, code), other)['duty'] == ('Late' if first == 'the evening' else 'Day')
    # A refused swap keeps the message and its staff read it: the other rota is named in the details only.
    assert other[0] not in reply['error']['message']
    nothing_named_is_stored(h, w)


@pytest.mark.parametrize('ours', ['the morning', 'the evening'])
@pytest.mark.parametrize('limit', [LIMITS[0], LIMITS[1], LIMITS[2], LIMITS[4]])
def test_a_refused_amendment_names_the_duty_of_the_other_rota(h, limit, ours):
    switch_older_problems(h, True)
    own, _, spare = h.seed['people']
    late, day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Late', 'Day'))
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    other, mine = rows if ours == 'the morning' else rows[::-1]
    on = '14' if ours == 'the morning' else '05'
    elsewhere = (f'2026-10-{on}T08:00:00+02:00', f'2026-10-{on}T12:00:00+02:00')
    h.publish(rota(h, *other, [own]))
    issued = h.publish(h.shift(rota(h, *mine, [own]), *elsewhere, people=[own], typ=day)['workspace'])['publication_id']
    scope, rule = scope_and_rule(limit, late, day)
    h.policy(rule, scope)
    code = 'MIN_REST' if limit.startswith('rest') else 'FORBIDDEN_TRANSITION'
    w = h.workspace('Amendment', *mine[1], base=issued)
    replan(h, w, next(row for row in h.detail(w)['shifts'] if aware(row['start']) == aware(elsewhere[0])), spare)
    shown = h.detail(w)
    [stands] = [row['id'] for row in shown['shifts'] if aware(row['start']) == aware(mine[2][0])]
    [read] = breaches(h, w, code)
    refused = refusal(h.lifecycle(shown['workspace'], 'submit', status=422), code)
    for found in (read, refused):
        assert found['shift_id'] == stands  # The amendment's own duty, which its planner can open.
        names(found, other)
    nothing_named_is_stored(h, w)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('limit', ['rest for every duty', 'two duties at once'])
def test_a_refused_change_to_a_published_rota_names_the_duty_of_the_other_rota(h, limit):
    """The change list and its refusal both name it; the rota before has the earlier duty, where the finding used to stand."""
    own, other, _ = h.seed['people']
    late, day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Late', 'Day'))
    night = ('2026-10-10T21:00:00+02:00', '2026-10-11T09:00:00+02:00')
    # The night runs into the rota that replaces its own from the morning on.
    before = ('Rota A', A, LATE, late) if limit == 'rest for every duty' else ('Rota A', (A[0], B[1]), night, late)
    code = 'MIN_REST' if limit == 'rest for every duty' else 'TIME_OVERLAP'
    if code == 'MIN_REST':
        h.policy({'kind': 'min_rest', 'hours': 11})
    first = h.publish(rota(h, *before, [own]))['publication_id']
    replaced = {} if code == 'MIN_REST' else {'replaces_publication_id': first}
    issued = h.publish(rota(h, 'Rota B', B, MORNING, day, [other], **replaced))['publication_id']
    [shift] = h.get('coordinator', '/api/publications/' + issued)['snapshot']['shifts']
    made = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': shift['id'],
        'assignment_id': shift['participants'][0]['id'], 'person_id': own, 'reason': REASON}, target=issued)
    pending = h.get('coordinator', f'/api/publications/{issued}/pending-changes')['workspace']
    [listed] = [f for f in pending['validation']['findings'] if f['code'] == code]
    refused = refusal(h.command('coordinator', 'publication.changes.submit', {'reason': REASON}, target=issued,
                                revision=made['workspace']['revision'], status=422), code)
    with transaction(h.app.state.engine) as db:
        def duties(rota):
            return set(db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == rota)))
        # The refused copy of the changes is rolled back, and its duty with it.
        assert listed['shift_id'] in duties(pending['id'])
        assert refused['shift_id'] not in duties(names(refused, before)['workspace_id'])
    names(listed, before)
    nothing_named_is_stored(h, pending)


@pytest.mark.parametrize('limit', ['rest for every duty', 'no day duty after a late'])
def test_a_refusal_says_nothing_about_another_departments_rota(h, limit):
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    published_elsewhere(h, ('Foreign evening rota', A, LATE, late), own)
    w = rota(h, 'This rota', B, MORNING, day, [own])
    reply = h.lifecycle(w, 'submit', status=422)
    assert 'other_duty' not in refusal(reply, code)['detail'] and 'Foreign evening rota' not in json.dumps(reply)


def test_a_finding_about_two_duties_stands_on_the_checked_rotas_own():
    from packages.domain.overlap import stands_on as placed

    def duty(name, rota):
        return {'id': name, 'workspace_id': rota}
    def stands_on(*args, **named):
        return placed(*args, **named)[0]
    data, own, theirs, second = {'workspace': {'id': 'this'}}, duty('own', 'this'), duty('theirs', 'other'), duty('second', 'this')
    for pair in ((own, theirs), (theirs, own)):
        assert stands_on(data, {'own', 'theirs'}, *pair) is own            # An amendment reads both.
        assert stands_on(data, {'own', 'theirs'}, *pair, named={'theirs'}) is own
        assert stands_on(data, {'own'}, *pair) is own                      # A draft reads its own.
    # Two duties of this rota: the one the limit names, else the first given.
    assert stands_on(data, {'own', 'second'}, own, second) is own
    assert stands_on(data, {'own', 'second'}, own, second, named={'second'}) is second
    # Without a rota on the duties, the one being checked.
    assert stands_on({}, {'b'}, {'id': 'a'}, {'id': 'b'})['id'] == 'b'


BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


@contextmanager
def before_the_update(monkeypatch):
    """Checks as engine 111 made them: a finding stood on the duty the limit names, else on the first that was read."""
    def placed(data, focus, *duties, named=()):
        return max(duties, key=lambda row: (row['id'] in named, row['id'] in focus)), {}
    with monkeypatch.context() as patch:
        patch.setattr('packages.domain.validation.stands_on', placed)
        patch.setattr('packages.domain.validation.ENGINE_VERSION', 'manual-core-111')
        patch.setattr('apps.api.snapshots.ENGINE_VERSION', 'manual-core-111')
        yield


def travel_amendment(h, severity='mandatory'):
    """Rota A's evening is 10 hours before rota B's morning in another place, and 11 are asked for. Both are published;
    this amendment of rota A changes another duty of the same person."""
    switch_older_problems(h, True)
    own, _, spare = h.seed['people']
    here, there = h.seed['locations'][:2]
    later = h.command('coordinator', 'workspace.create', {'name': 'Rota B', 'starts_on': B[0], 'ends_on': B[1]})['workspace']
    h.publish(h.shift(later, *MORNING, people=[own], location=1)['workspace'])
    w = h.shift(h.workspace('Rota A', *A), *LATE, people=[own])['workspace']
    elsewhere = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    issued = h.publish(h.shift(w, *elsewhere, people=[own])['workspace'])['publication_id']
    h.policy({'kind': 'travel_buffer', 'from_location_id': here, 'to_location_id': there, 'minutes': 660}, severity=severity)
    w = h.workspace('Amendment', *A, base=issued)
    replan(h, w, next(row for row in h.detail(w)['shifts'] if aware(row['start']) == aware(elsewhere[0])), spare)
    return h.detail(w)['workspace']


def travel_gap(h, w):
    [cause] = [c for c in h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes']
               if any(row['code'] == 'TRAVEL_BUFFER' for row in c['evidence'])]
    return cause


def submitted(h, w, *causes, status=200):
    return h.command('coordinator', 'workspace.submit', {'reason': REASON, 'acknowledgements': [
        {'cause_id': c['id'], 'reason': 'Colleagues share a car'} for c in causes]}, w['id'], w['revision'], status=status)


def accepted_rows(h, w):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Workspace, w['id']).accepted_issues


@BOTH
def test_a_gap_accepted_before_the_update_is_reviewed_and_published_after_it(h, monkeypatch):
    with before_the_update(monkeypatch):
        w = travel_amendment(h)
        assert submitted(h, w, status=422)['error']['code'] == 'VALIDATION_FAILED'
        gap = travel_gap(h, w)
        w = submitted(h, w, gap)['workspace']
        w = h.lifecycle(w, 'reopen')['workspace']
        [stored] = accepted_rows(h, w)
    ours = {row['id'] for row in h.detail(w)['shifts']}
    assert stored['key'].split('|')[2] not in ours  # It was stored under the other rota's duty.
    # Nothing is acknowledged again: the acceptance of before is found, shown for review and decided.
    reply = submitted(h, w)
    w = reply['workspace']
    [found] = [f for f in w['validation']['findings'] if f['code'] == 'TRAVEL_BUFFER']
    assert found['shift_id'] in ours and found['detail']['stood_on'] == stored['key'].split('|')[2]
    assert accepted_rows(h, w) == [stored]
    [item] = reply['review_items']
    assert (item['kind'], item['id'], item['reason']) == ('acknowledged_gap', gap['id'], 'Colleagues share a car')
    w = h.command('approver', 'workspace.approve', {'reason': REASON, 'decisions': [
        {'item_id': item['id'], 'kind': 'gap', 'accept': True, 'reason': 'Reviewed'}]}, w['id'], w['revision'])['workspace']
    assert h.lifecycle(w, 'publish')['publication_id']


def test_a_gap_accepted_after_the_update_is_stored_on_our_own_duty(h):
    w = travel_amendment(h)
    submitted(h, w, status=422)
    w = submitted(h, w, travel_gap(h, w))['workspace']
    [stored] = accepted_rows(h, w)
    assert stored['key'].split('|')[2] in {row['id'] for row in h.detail(w)['shifts']}
    w = h.lifecycle(w, 'reopen')['workspace']
    submitted(h, w)
    assert accepted_rows(h, w) == [stored]


def near_misses(finding):
    """The same finding but for one fact each."""
    detail = finding['detail']
    return {'another person': {**finding, 'person_id': 'somebody-else'},
            'another other duty': {**finding, 'detail': {**detail, 'stood_on': 'another-duty', 'next_shift_id': 'another-duty'}},
            'another limit': {**finding, 'code': 'EXTERNAL_LOCATION_UNKNOWN'},
            'other times': {**finding, 'start': '2026-10-10T19:00:00+00:00'},
            'a finding that did not turn': {**finding, 'detail': {k: v for k, v in detail.items() if k != 'stood_on'}}}


def test_an_acceptance_of_before_accepts_nothing_else(h, monkeypatch):
    from packages.domain.rota_summary import rota_summary
    with before_the_update(monkeypatch):
        w = travel_amendment(h)
        submitted(h, w, status=422)
        w = h.lifecycle(submitted(h, w, travel_gap(h, w))['workspace'], 'reopen')['workspace']
        rows = accepted_rows(h, w)
    submitted(h, w)
    with transaction(h.app.state.engine) as db:
        check = db.get(m.Workspace, w['id']).validation
    [found] = [f for f in check['change_findings'] if f['code'] == 'TRAVEL_BUFFER']

    def gap(finding):
        value = rota_summary({**check, 'change_findings': [finding if f is found else f for f in check['change_findings']]},
                             accepted_issues=rows)['fix_list']
        [cause] = [c for c in value['causes'] if any(e['code'] == finding['code'] for e in c['evidence'])]
        return cause['acknowledgement'], value['summary']['submit_blocked']
    assert gap(found) == (rows[0], False)
    worse = {**found, 'detail': {**found['detail'], 'actual_hours': 9}}
    for name, finding in {**near_misses(found), 'a worse amount': worse}.items():
        assert gap(finding) == (None, True), name
    # The reason is for this gap only: a second one beside it stays open, and so does the pair as one decision.
    both = [*check['change_findings'], near_misses(found)['another person']]
    assert rota_summary({**check, 'change_findings': both}, accepted_issues=rows)['fix_list']['summary']['submit_blocked']


@BOTH
def test_an_advice_accepted_before_the_update_stays_accepted(h, monkeypatch):
    from packages.domain.rota_summary import acceptance, accepted_by_key, cause_summary, issue_key

    def accept(w, finding):
        return h.command('coordinator', 'issues.resolve', {'workspace_id': w['id'], 'action': 'accept', 'keys': [issue_key(finding)],
                                                           'reason': REASON}, revision=w['revision'])['workspace']

    def advice(w):
        [found] = [f for f in h.detail(w)['workspace']['validation']['findings'] if f['code'] == 'TRAVEL_BUFFER']
        return found
    with before_the_update(monkeypatch):
        w = travel_amendment(h, 'advisory')
        w = accept(w, advice(w))
        [stored] = accepted_rows(h, w)
    w = h.command('coordinator', 'workspace.validate', {'reason': REASON}, w['id'], w['revision'])['workspace']
    found = advice(w)
    assert found['detail']['stood_on'] == stored['key'].split('|')[2] != found['shift_id']
    [task] = [row for row in cause_summary({'findings': [found]}, [stored])['observations'] if row['code'] == 'TRAVEL_BUFFER']
    assert task['issue_key'] == issue_key(found)
    rows = accepted_by_key([stored])
    assert acceptance(rows, found) == stored
    for name, finding in near_misses(found).items():
        assert acceptance(rows, finding) is None, name
    w = accept(w, found)
    assert accepted_rows(h, w) == [stored]  # It is accepted already, so nothing is stored twice.


def test_the_page_finds_an_acceptance_of_before(client_modules):
    from tests.test_client_read_recovery import run
    run(client_modules, r"""
const {acceptedIn,issueKey}=await mod('findings.js');
const now={code:'TRAVEL_BUFFER',rule_id:'r',shift_id:'ours',person_id:'p',start:'s',detail:{previous_shift_id:'ours',next_shift_id:'theirs',stood_on:'theirs'}};
const before={...now,shift_id:'theirs',detail:{}},w={accepted_issues:[{key:issueKey(before)}]};
assert.equal(acceptedIn(w)(now),true);
assert.equal(acceptedIn({accepted_issues:[{key:issueKey(now)}]})(now),true);
for(const other of [{person_id:'q'},{code:'MIN_REST'},{start:'t'},{rule_id:'x'},{detail:{stood_on:'third'}},{detail:{}},{detail:null}])
  assert.equal(acceptedIn(w)({...now,...other}),false,JSON.stringify(other));
assert.equal(acceptedIn(null)(now),false);
""")


def test_the_page_says_the_other_duty_after_the_refusal(client_modules):
    message = 'Fix safety findings and acknowledge each remaining mandatory cause with a reason'

    def finding(hour, severity='error', **more):
        return {'code': 'MIN_REST', 'severity': severity, 'message': 'Rest', 'detail': {'required_hours': 11, 'actual_hours': hour, 'other_duty': {
            'rota': 'Rota A', 'workspace_id': 'w', 'duty': 'Late', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
            'start': '2026-10-10T12:00:00+00:00', 'end': '2026-10-10T20:00:00+00:00'}, **more}}
    words = said(client_modules, message, {'findings': [finding(10), finding(10), finding(3, 'warning')]})
    assert words.startswith(message + '. ') and words.count('with Late, ') == 1
    assert '10 h rest (needs 11 h) · with Late, ' in words and words.endswith(', in Rota A (4–10 Oct 2026).')
    assert said(client_modules, message, {'findings': [finding(hour) for hour in range(5)]}).endswith(' And 2 more.')
    assert said(client_modules, message, {'findings': [{'code': 'MIN_REST', 'severity': 'error', 'detail': {}}]}) == message
