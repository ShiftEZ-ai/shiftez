"""A waiting version 2 rule and an approved rule of an older kind: the waiting one starts whatever state the older one is
in, the older one stays on the page, and a refused new rule is told the true reason and a way out that works."""
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.conditions import active_rules
from .governance_support import retire_rule, transition
from .test_rule_catalogue_api import approve, propose
from .test_rule_catalogue_v2_api import preview, proposed

databases = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)

REST_HOURS = 11
WEEKLY_CAP = {'kind': 'max_duties', 'maximum': 9, 'window': 'week'}
OLDER = {
    'overtime': ({'kind': 'allocation_overtime'}, 'advisory'),
    'one_rota': ({'kind': 'min_rest', 'hours': 8}, 'mandatory'),
    'preference_quota': ({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 30,
                          'starts_on': '2026-10-01', 'ends_on': '2027-10-01'}, 'advisory'),
}


def number(value, key='min'):
    return {'id': str(uuid.uuid4()), 'numbers': {key: {'value': value, 'level': 'mandatory'}}}


def waiting_rest(h):
    return propose(h, 'duty_spacing', [number(REST_HOURS)], catalogue_version=2)['record']


def version(h):
    return h.get('coordinator', '/api/me')['catalogue_version']


def activate(h, record, **more):
    return h.command('approver', 'policy.activate', {'reason': 'Independent review'}, record['id'], record['revision'], **more)


def older_policy(h, rule=WEEKLY_CAP, **dates):
    """An approved older-kind rule with its own dates or switched off, through the real commands."""
    row = h.command('coordinator', 'policy.create', {'name': 'Synthetic weekly cap', 'owner': 'Department',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'definition': {'rule': rule}, **dates})['record']
    return activate(h, row)['record']


def short_rest(h, name='Short rest'):
    """One person's two duties, eight hours apart: against the waiting rest rule only."""
    w = h.workspace(name)
    w = h.shift(w, '2026-10-04T08:00:00+02:00', '2026-10-05T00:00:00+02:00')['workspace']
    return h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']


def findings(h, workspace):
    checked = h.lifecycle(h.detail(workspace)['workspace'], 'validate')['workspace']['validation']['findings']
    return sorted((f['code'], f['severity'], f.get('rule_id') or '', tuple(sorted(f.get('shift_ids') or ()))) for f in checked)


@pytest.mark.parametrize('kind', OLDER)
@databases
def test_waiting_safety_rule_starts_beside_an_approved_older_rule(h, kind):
    waiting, rota = waiting_rest(h), short_rest(h)
    rule, severity = OLDER[kind]
    older = h.policy(rule, severity=severity, workspace_id=rota['id'] if kind == 'one_rota' else None)
    assert version(h) == 1
    before = findings(h, rota)
    # The proposer still cannot approve their own rule, and a role without approval rights is refused.
    h.command('coordinator', 'policy.activate', {'reason': 'Same proposer'}, waiting['id'], waiting['revision'], status=403)
    approved = activate(h, waiting)['record']
    assert approved['status'] == 'active' and approved['definition'] == waiting['definition']
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Policy, older['id'])
        assert (row.status, row.active, row.revision, row.definition) == ('active', True, older['revision'], older['definition'])
    # The saved check notices the rule that just started, and keeps everything it found before.
    after = findings(h, rota)
    assert set(before) <= set(after)
    assert {(code, severity) for code, severity, rule_id, _ in set(after) - set(before) if rule_id == waiting['id']} == {
        ('MIN_REST', 'error')}
    # Retiring it stops it. It can start again in the mixed department, and as a new proposal once the older rule is gone.
    retired = retire_rule(h, approved, 'Independent retirement')['record']
    assert findings(h, rota) == before
    restored = h.command('approver', 'policy.restore', {'reason': 'Independent restoration'}, retired['id'], retired['revision'])
    assert restored['record']['status'] == 'active' and findings(h, rota) == after
    retire_rule(h, restored['record'], 'Independent retirement')
    retire_rule(h, older, 'Independent retirement')
    again = activate(h, waiting_rest(h))['record']
    assert any(row[2] == again['id'] for row in findings(h, rota))


@databases
def test_the_approved_rule_binds_a_department_that_still_counts_as_version_1(h):
    """Applied, not only stored: a duty nine hours after the last one is a mandatory finding and stops Submit, until the
    rule is retired. That auto-schedule keeps it is in test_solver_and_saved_check_keep_both_versions."""
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    w = h.shift(h.workspace('Nine hours apart'), '2026-10-04T08:00:00+02:00', '2026-10-04T23:00:00+02:00')['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    assert not [row for row in findings(h, w) if row[1] == 'error']  # nothing else is wrong with this rota
    rule = activate(h, waiting)['record']
    assert version(h) == 1
    assert [row[:3] for row in findings(h, w) if row[1] == 'error'] == [('MIN_REST', 'error', rule['id'])]
    refused = h.lifecycle(h.detail(w)['workspace'], 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and rule['id'] in str(refused)
    assert h.detail(w)['workspace']['status'] == 'draft'
    retire_rule(h, rule, 'Independent retirement')
    assert h.lifecycle(h.detail(w)['workspace'], 'submit')['workspace']['status'] == 'submitted'


@databases
def test_the_order_of_the_two_approvals_does_not_matter(h):
    """Approving the older rule last was always possible. The other order leaves the same rules in force."""
    waiting, rota = waiting_rest(h), short_rest(h)

    def in_force():
        return sorted((p['kind'], p['definition']['severity'], p['definition']['rule'].get('hours') or
                       p['definition']['rule'].get('maximum') or 0) for p in active_rules(h.snapshot(h.detail(rota)['workspace']))
                      if p['kind'] in ('min_rest', 'max_duties'))

    first = activate(h, waiting)['record']
    cap = h.policy(WEEKLY_CAP)
    expected, checked = in_force(), findings(h, rota)
    retire_rule(h, first, 'Try the other order')
    retire_rule(h, cap, 'Try the other order')
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    activate(h, waiting)
    assert in_force() == expected and len(expected) == 2
    assert [row[:2] for row in findings(h, rota)] == [row[:2] for row in checked]


@databases
def test_the_conversion_stays_blocked_before_and_after_approval_until_the_rule_is_gone(h):
    """The one thing the approval settles for later: a waiting rule and a native rule both block the conversion."""
    def blocked():
        return {row['reason_code'] for row in preview(h, proof=False)['blocked']}

    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    assert blocked() == {'pending_proposals'}
    approved = activate(h, waiting)['record']
    assert blocked() == {'already_converted'}
    retire_rule(h, approved, 'Independent retirement')
    assert blocked() == set()


@databases
def test_solver_and_saved_check_keep_both_versions(h):
    """CP-SAT on one mixed department: each rule alone makes a one-person rota impossible, and the plan keeps both."""
    from apps.api.main import create_app
    from packages.domain import cp_sat

    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients.clear()
    w = h.workspace('Mixed department')
    # The duties of days 4 and 5 are eight hours apart; the other two are far from everything.
    for start, end in (('04T08:00', '05T00:00'), ('05T08:00', '05T12:00'), ('07T08:00', '07T12:00'), ('09T08:00', '09T12:00')):
        w = h.shift(w, f'2026-10-{start}:00+02:00', f'2026-10-{end}:00+02:00', people=[])['workspace']
    waiting = waiting_rest(h)
    cap = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, checked=[w])
    w = h.detail(w)['workspace']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': waiting['id'], 'expected_revision': waiting['revision']}]}, revision=w['revision'])['job']
    assert h.process_jobs()
    h.command('approver', 'policy.activate', {'reason': 'Independent review', 'check_job_ids': [job['id']]},
              waiting['id'], waiting['revision'])
    assert version(h) == 1
    data = h.snapshot(h.detail(w)['workspace'])
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}

    def solved(people, *without):
        view = deepcopy(data)
        view['people'] = {ident: view['people'][ident] for ident in h.seed['people'][:people]}
        view['policies'] = [p for p in view['policies'] if p['id'] not in without]
        return cp_sat.generate(view, 5, 1, deterministic=True)

    def keeps_both(result, shifts):
        """Read the plan itself, not through the product's own checker."""
        assert result['solver_status'] == 'OPTIMAL', result['solver_status']
        spans, duties = {s['id']: (datetime.fromisoformat(s['start']), datetime.fromisoformat(s['end'])) for s in shifts}, {}
        assert {a['shift_id'] for a in result['additions']} == set(spans)
        for addition in result['additions']:
            duties.setdefault(addition['participant']['person_id'], []).append(spans[addition['shift_id']])
        for own in map(sorted, duties.values()):
            assert len(own) <= 2
            assert all(later[0] - earlier[1] >= timedelta(hours=REST_HOURS) for earlier, later in zip(own, own[1:]))

    assert solved(1, waiting['id'], cap['id'])['solver_status'] == 'OPTIMAL'
    assert solved(1, waiting['id'])['solver_status'] == 'INFEASIBLE'  # the older rule alone binds
    assert solved(1, cap['id'])['solver_status'] == 'INFEASIBLE'      # the newly approved rule alone binds
    keeps_both(solved(2), data['shifts'])
    # The worker's own run, from its own captured inputs.
    w = h.detail(w)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation',
                                                  'generation_options': {'mode': 'fill_gaps'}}, revision=w['revision'])['job']
    assert h.process_jobs()
    keeps_both(h.get('coordinator', '/api/jobs/' + job['id'])['job']['result'], data['shifts'])
    # The saved check reads the same two rules: a rota that breaks both names both.
    rota = short_rest(h, 'Breaks both')
    rota = h.shift(h.detail(rota)['workspace'], '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')['workspace']
    assert {waiting['id'], cap['id']} <= {row[2] for row in findings(h, rota) if row[1] == 'error'}


@databases
def test_a_refused_new_rule_names_the_older_rule_and_the_next_step(h):
    older = h.policy(WEEKLY_CAP)
    denied = propose(h, 'workload_limit', [], catalogue_version=2, status=409)['error']
    assert denied['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    assert denied['message'] == (f'"{older["name"]}" is stored in the older form. Move it into the catalogue or retire it, '
                                 'then propose this rule again.')
    h.policy({'kind': 'min_rest', 'hours': 8})
    assert '" and 1 more rule are stored in the older form. ' in propose(
        h, 'workload_limit', [], catalogue_version=2, status=409)['error']['message']


@databases
def test_a_refused_new_rule_offers_no_conversion_that_would_be_blocked(h):
    waiting, rota = waiting_rest(h), short_rest(h)
    one_rota = h.policy({'kind': 'min_rest', 'hours': 8}, workspace_id=rota['id'])
    expected = f'"{one_rota["name"]}" is stored in the older form. Retire it, then propose this rule again.'
    # A one-rota rule never moves, and a department with its own version 2 rule cannot be converted.
    assert propose(h, 'workload_limit', [], catalogue_version=2, status=409)['error']['message'] == expected
    activate(h, waiting)
    retire_rule(h, one_rota, 'Independent retirement')
    cap = h.policy(WEEKLY_CAP)
    assert propose(h, 'workload_limit', [], catalogue_version=2, status=409)['error']['message'] == expected.replace(
        one_rota['name'], cap['name'])


def refused(h, entry, current=None, lines=()):
    denied = propose(h, entry, list(lines), catalogue_version=2, status=409, **(
        {'policy_id': current['id'], 'revision': current['revision']} if current else {}))['error']
    assert denied['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    return denied['message']


def refusal(*rules, move=False):
    """What a refused new rule says when exactly these older rules stand in the way."""
    first, more = min(row['name'] for row in rules), len(rules) - 1
    them = 'them' if more else 'it'
    return (f'"{first}"' + (f' and {more} more rule{"s" if more > 1 else ""} are' if more else ' is') + ' stored in the older form. '
            + (f'Move {them} into the catalogue or retire {them}' if move else f'Retire {them}') + ', then propose this rule again.')


@databases
def test_a_refusal_names_all_that_stands_in_the_way_and_its_way_out_works(h):
    current = approve(h, propose(h, 'days_in_a_row', [number(6, 'max')])['record'])
    assert not preview(h)['blocked'] and refused(h, 'days_in_a_row', current) == refusal(current, move=True)
    one_rota = h.policy({'kind': 'min_rest', 'hours': 8}, workspace_id=h.workspace()['id'])
    with transaction(h.app.state.engine, write=True) as db:  # over, but no conversion takes it along
        row = db.get(m.Policy, one_rota['id'])
        row.starts_on, row.ends_on = date(2020, 1, 1), date(2020, 2, 1)
    cap = h.policy(WEEKLY_CAP)
    assert preview(h)['blocked']
    # The entry's own older rule and the others alike: each of them would refuse it.
    assert refused(h, 'days_in_a_row', current) == refused(h, 'workload_limit') == refusal(current, one_rota, cap)
    for row in (current, one_rota, cap):
        retire_rule(h, row, 'As the refusal says')
    for entry, line in (('days_in_a_row', number(5, 'max')), ('workload_limit', None)):
        assert propose(h, entry, [line] if line else [], catalogue_version=2)['record']['status'] == 'proposed'


def person_exception(h, cap):
    h.command('coordinator', 'exception.create', {'policy_id': cap['id'], 'person_id': h.seed['people'][0], 'starts_on': '2026-10-01',
        'ends_on': '2027-10-01', 'reason': 'Synthetic dated exception'})


BLOCKERS = {
    'nothing': (WEEKLY_CAP, None), 'another_proposal_waits': (WEEKLY_CAP, lambda h, older: None),
    'overtime_without_people': ({'kind': 'allocation_overtime'}, None), 'no_entry_for_it': ({'kind': 'spread_evenly', 'maximum_gap': 1}, None),
    'an_exception': (WEEKLY_CAP, person_exception)}


@pytest.mark.parametrize('blocker', BLOCKERS)
@databases
def test_the_conversion_is_offered_exactly_where_its_own_preview_goes_through(h, blocker):
    rule, block = BLOCKERS[blocker]
    if blocker == 'another_proposal_waits':
        waiting_rest(h)
    older = h.policy(rule, severity='advisory' if rule['kind'] == 'allocation_overtime' else 'mandatory', exception=blocker == 'an_exception')
    if block:
        block(h, older)
    blocked = preview(h)['blocked']
    assert bool(blocked) == (blocker != 'nothing')
    assert refused(h, 'workload_limit') == refusal(older, move=not blocked)


@databases
def test_a_line_entry_beside_a_native_rule_waits_for_its_own_older_rule_only(h):
    line = {'id': str(uuid.uuid4()), 'numbers': {'session_priority': {'value': 10, 'level': 'medium'}}}
    activate(h, waiting_rest(h))
    older = approve(h, propose(h, 'allocation_order', [line], settings={'allocation_preference': {'priority': 0}})['record'])
    h.policy(WEEKLY_CAP)
    assert refused(h, 'allocation_order', older) == refusal(older)
    retire_rule(h, older, 'As the refusal says')
    assert propose(h, 'allocation_order', [], catalogue_version=2, on=False)['record']['status'] == 'proposed'


STATES = {'on': {}, 'off': {}, 'ended': {'starts_on': date(2020, 1, 1), 'ends_on': date(2020, 2, 1)}, 'future': {'starts_on': date(2031, 1, 1)}}


def older_catalogue_rule(h, entry, line, state, **fields):
    """An approved rule of the first catalogue: on, switched off, over or not yet begun (no command dates a whole one)."""
    row = approve(h, propose(h, entry, [line], on=state != 'off', **fields)['record'])
    with transaction(h.app.state.engine, write=True) as db:
        stored = db.get(m.Policy, row['id'])
        for field, value in STATES[state].items():
            setattr(stored, field, value)
    return row


def on_the_page(h, row):
    return row['id'] in {(entry.get('rule') or {}).get('id') for entry in h.get('coordinator', '/api/rules/catalogue')['entries']}


def listed(h, entry, role='approver'):
    return next((e for e in h.get(role, '/api/rules/catalogue')['entries'] if e['id'] == entry), None)


@pytest.mark.parametrize('entry', ['duty_spacing', 'workload_limit', 'handover_overlap', 'supervision_continuity', 'duty_alternation'])
@databases
def test_a_rule_the_first_catalogue_does_not_know_is_on_the_page_while_it_waits_and_in_force(h, entry):
    """Nobody can review, change or retire what the page does not list."""
    lines = [number(REST_HOURS)] if entry == 'duty_spacing' else []
    waiting = propose(h, entry, lines, catalogue_version=2, on=bool(lines))['record']
    h.policy(WEEKLY_CAP)
    assert version(h) == 1
    found = listed(h, entry)
    assert (found['catalogue_version'], found['proposed']['id'], found['rule']) == (2, waiting['id'], None)
    rule = activate(h, waiting)['record']
    found = listed(h, entry)
    assert (found['catalogue_version'], found['proposed'], found['rule']['id']) == (2, None, rule['id'])


@databases
def test_everything_the_page_offers_for_such_a_rule_works_and_it_leaves_the_list_when_it_is_gone(h):
    def seen():
        found = listed(h, 'duty_spacing')
        return found and (bool(found['proposed']), bool(found['rule']))

    def act(role, kind, row, **more):
        return h.command(role, kind, {'reason': 'Independent review', **more}, row['id'], row['revision'])

    waiting = waiting_rest(h)
    older = h.policy(WEEKLY_CAP)
    assert seen() == (True, False)
    # Declined it leaves the list; put back (Undo) it waits again. The planner's own Withdraw is the same command.
    for role in ('approver', 'coordinator'):
        gone = act(role, 'policy.decline', waiting)['record']
        assert seen() is None
        waiting = act(role, 'policy.restore_proposal', gone)['record']
        assert seen() == (True, False)
    rule = activate(h, waiting)['record']
    assert seen() == (False, True)
    # Changed from the page, beside the older rule.
    changed = propose(h, 'duty_spacing', [number(12)], policy_id=rule['id'], revision=rule['revision'], catalogue_version=2)['record']
    assert seen() == (True, True)
    rule = activate(h, changed)['record']
    # Retiring brings the version before back; retiring that one too takes the entry off the list, Undo brings it back.
    first = retire_rule(h, rule, 'Independent retirement')
    assert seen() == (False, True)
    last = retire_rule(h, first['restored'][0], 'Independent retirement')['record']
    assert seen() is None
    act('approver', 'policy.restore', last)
    assert seen() == (False, True) and version(h) == 1
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, older['id']).status == 'active'
    # Staff read no rules, with such a rule or without.
    h.get('staff', '/api/rules/catalogue', status=403)


@pytest.mark.parametrize('older', ['nothing', 'an_older_kind', 'an_older_kind_waiting', 'switched_off'])
@databases
def test_one_row_says_whether_rest_is_enforced(h, older):
    """Both catalogues call their entry "Rest between duties". An empty older row would read Off beside the rule in force;
    one that holds a rule of its own stays."""
    def rows():
        return {e['id']: bool(e['rule'] or e.get('also_in_force')) for e in h.get('approver', '/api/rules/catalogue')['entries']
                if e['name'] == 'Rest between duties'}

    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    own = 'rest_between_duties'
    assert set(rows()) == {'duty_spacing'}
    rule = activate(h, waiting)['record']
    assert rows() == {'duty_spacing': True}
    if older == 'an_older_kind':
        h.policy({'kind': 'min_rest', 'hours': 8})
    elif older == 'an_older_kind_waiting':
        h.command('coordinator', 'policy.create', {'name': 'Synthetic rest', 'owner': 'Department', 'source': 'Constructed fixture',
            'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': 8}}})
    elif older == 'switched_off':
        older_catalogue_rule(h, own, number(8), 'off')
    assert set(rows()) == ({'duty_spacing'} if older == 'nothing' else {'duty_spacing', own})
    retire_rule(h, rule, 'Independent retirement')
    assert set(rows()) == {own}
    # A subject with another name keeps its rows.
    ids = {e['id'] for e in h.get('approver', '/api/rules/catalogue')['entries']}
    assert {'duties_per_week', 'hours_per_week'} <= ids


@databases
def test_a_waiting_rule_of_somebodys_private_draft_is_neither_listed_nor_named_to_others(h):
    from apps.api.auth import authenticate
    from apps.api.services.workspace_access import append_access
    from .governance_support import identity

    identity(h, 'other_coordinator', ['coordinator'])
    waiting, draft = waiting_rest(h), h.workspace('Private synthetic draft')
    h.policy(WEEKLY_CAP)
    with transaction(h.app.state.engine, write=True) as db:  # no command proposes a catalogue rule for one rota
        actor = authenticate(db, h.client('coordinator').cookies.get('rota_session'), settings=h.settings)
        append_access(db, actor, db.get(m.Workspace, draft['id']), 'private', 'sandbox', 'Synthetic private draft')
        row = db.get(m.Policy, waiting['id'])
        row.name, row.definition = 'Private synthetic rest', {**row.definition, 'workspace_id': draft['id']}
    for role in ('other_coordinator', 'approver'):
        reply = h.get(role, '/api/rules/catalogue')
        ids = {e['id'] for e in reply['entries']}
        assert 'duty_spacing' not in ids and 'rest_between_duties' in ids
        assert 'Private synthetic rest' not in str(reply['entries'])


@databases
def test_a_declined_rule_leaves_the_list_and_the_older_row_comes_back(h):
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    assert listed(h, 'duty_spacing') and not listed(h, 'rest_between_duties')
    h.command('approver', 'policy.decline', {'reason': 'Not needed'}, waiting['id'], waiting['revision'])
    assert not listed(h, 'duty_spacing') and listed(h, 'rest_between_duties')


class Page:
    """An open Rules page: it sends the tag of the list it has, so a tag that misses a change keeps the old list."""

    def __init__(self, h, role):
        self.h, self.client, self.tag, self.body = h, h.client(role), None, None
        assert self.changed()

    def changed(self):
        reply = self.client.get('/api/rules/catalogue', headers={'If-None-Match': self.tag} if self.tag else {})
        assert reply.status_code in (200, 304), reply.text
        if reply.status_code == 200:
            self.tag, self.body = reply.headers['etag'], reply.json()
        return reply.status_code == 200

    def shows(self):
        """Both rest rows and the overlap at handover: missing, empty, waiting or on."""
        rows = {entry['id']: entry for entry in self.body['entries']}
        return tuple('missing' if row is None else 'on' if row['rule'] else 'waiting' if row['proposed'] else 'empty'
                     for row in map(rows.get, ('duty_spacing', 'rest_between_duties', 'handover_overlap')))


@pytest.mark.parametrize('role', ['coordinator', 'approver'])
@databases
def test_an_open_page_follows_every_approval_decline_and_retirement(h, role):
    h.workspace('The stored list belongs to a rota')
    waiting, declined = waiting_rest(h), propose(h, 'handover_overlap', [], catalogue_version=2)['record']
    h.policy(WEEKLY_CAP)
    page = Page(h, role)
    assert page.shows() == ('waiting', 'missing', 'waiting')

    def after(step, *shown):
        done = step()
        assert page.changed() and page.shows() == shown
        assert not page.changed()  # and only then
        assert Page(h, role).body == page.body
        return done

    after(lambda: h.command('approver', 'policy.decline', {'reason': 'Not needed'}, declined['id'], declined['revision']),
          'waiting', 'missing', 'missing')
    rule = after(lambda: activate(h, waiting)['record'], 'on', 'missing', 'missing')
    older = after(lambda: older_catalogue_rule(h, 'rest_between_duties', number(8), 'on'), 'on', 'on', 'missing')
    after(lambda: retire_rule(h, older, 'No longer needed'), 'on', 'missing', 'missing')
    after(lambda: retire_rule(h, rule, 'No longer needed'), 'missing', 'empty', 'missing')


@databases
def test_a_list_stored_before_this_release_is_not_used_again(h, monkeypatch):
    """Nothing in the department changes with a release, so the stored list and an open page's tag must."""
    from apps.api.services import rule_catalogue

    h.workspace('The stored list belongs to a rota')
    waiting_rest(h)
    h.policy(WEEKLY_CAP)
    stamp = rule_catalogue._catalogue_stamp
    with monkeypatch.context() as before:
        before.setattr(rule_catalogue, '_catalogue_stamp', lambda db, actor: ('rules-in-force-v12', *stamp(db, actor)[1:]))
        before.setattr(rule_catalogue, '_mixed_registry', lambda legacy, native, rows, native_ids: legacy)
        page = Page(h, 'approver')
        assert page.shows() == ('missing', 'empty', 'missing')
    assert page.changed() and page.shows() == ('waiting', 'missing', 'missing')


@databases
def test_a_rota_that_breaks_the_approved_rule_is_not_published(h):
    """Submitted and approved before the rule was: Publish is where it is met."""
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    w = h.shift(h.workspace('Nine hours apart'), '2026-10-04T08:00:00+02:00', '2026-10-04T23:00:00+02:00')['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    w = h.lifecycle(h.lifecycle(w, 'submit')['workspace'], 'approve', 'approver')['workspace']
    activate(h, waiting)
    assert version(h) == 1
    refused = h.lifecycle(h.detail(w)['workspace'], 'publish', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert [(f['code'], f['rule_id'], f['detail']['actual_hours']) for f in refused['details']['findings']] == [('MIN_REST', waiting['id'], 9.0)]
    assert h.get('coordinator', '/api/publications')['publications'] == []


@pytest.fixture
def swap_time(monkeypatch):
    from .test_staff_swaps import ordered_clock
    with ordered_clock(monkeypatch, start=10_000):  # before the duties offered
        yield


@databases
def test_a_swap_that_would_break_the_approved_rule_is_refused(swap_time, h):
    from .test_staff_swaps import _build_source_pair

    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    pid, _, _, _ = _build_source_pair(h)
    # Taking the colleague's morning would leave nine hours before this person's own evening duty.
    w = h.shift(h.workspace(base=pid), '2026-10-05T21:00:00+02:00', '2026-10-05T23:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    pid = h.publish(w)['publication_id']
    source = h.get('coordinator', '/api/publications/' + pid)['snapshot']
    offer = {'publication_id': pid, 'assignment_id': source['shifts'][0]['participants'][0]['id'], 'recipient_person_id': h.seed['people'][1],
             'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Would leave too little rest'}
    allowed = h.command('staff', 'swap.offer', offer)['swap']  # while the rule waits
    transition(h, allowed, 'withdraw')
    activate(h, waiting)
    assert version(h) == 1
    refused = h.command('staff', 'swap.offer', offer, status=422)['error']
    assert refused['code'] == 'SWAP_INELIGIBLE'
    assert {f['code'] for f in refused['details']['findings']} == {'MIN_REST'}


DAMAGED = {'no definition': None, 'empty': {}, 'no rule': {'rule': None}, 'empty rule': {'rule': {}},
           'no kind': {'rule': {'hours': 8}}, 'unknown kind': {'rule': {'kind': 'synthetic_unknown'}},
           'a kind without its fields': {'rule': {'kind': 'block_quota'}}, 'no entry named': {'rule': {'kind': 'catalogue'}},
           'a kind that is no word': {'rule': {'kind': ['min_rest']}}, 'an entry that is no word': {'rule': {'kind': 'catalogue', 'id': {}}}}


@pytest.mark.parametrize('damage', DAMAGED)
def test_a_rule_that_cannot_be_read_hides_no_row(damage):
    """It is not placed, never an error; the empty older row stays beside it, as that rule may be its own."""
    from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2
    from apps.api.services.rule_catalogue import _mixed_registry

    def ids(*rows, native=()):
        return [entry['id'] for entry in _mixed_registry(RULE_CATALOGUE, RULE_CATALOGUE_V2, rows, set(native))]

    first = [entry['id'] for entry in RULE_CATALOGUE]
    broken = {'status': 'active', 'name': 'Synthetic', 'kind': 'min_rest', 'definition': DAMAGED[damage]}
    rest = {'status': 'proposed', 'name': 'Rest', 'kind': 'catalogue',
            'definition': {'rule': {'kind': 'catalogue', 'id': 'duty_spacing', 'catalogue_version': 2}}}
    readable = {'status': 'active', 'name': 'Spread', 'kind': 'spread_evenly', 'definition': {'rule': {'kind': 'spread_evenly'}}}
    assert ids(broken) == ids({**broken, 'status': 'proposed'}) == first
    assert set(ids(rest)) == set(ids(rest, readable)) == {*first, 'duty_spacing'} - {'rest_between_duties'}
    assert set(ids(rest, broken)) == {*first, 'duty_spacing'}
    assert set(ids({**rest, 'status': 'active'}, broken, native=['duty_spacing'])) >= {*first, 'duty_spacing'}


def test_the_first_catalogue_is_unchanged_without_such_a_rule(h):
    """Compared as a whole: no entry more, none less, none exchanged."""
    from packages.contracts.rule_catalogue import RULE_CATALOGUE

    h.policy(WEEKLY_CAP)
    older_catalogue_rule(h, 'days_in_a_row', number(6, 'max'), 'on')
    entries = h.get('approver', '/api/rules/catalogue')['entries']
    assert version(h) == 1
    assert [(e['id'], e.get('catalogue_version', 1)) for e in entries] == [(e['id'], 1) for e in RULE_CATALOGUE]


@pytest.mark.parametrize('state', STATES)
@databases
def test_an_older_rule_stays_on_the_page_and_stops_no_waiting_rule_in_any_state(h, state):
    """Switched off, over or not yet begun, it can still be opened, switched on or retired: the department stays on the
    first catalogue. A new version 2 rule is refused with the true reason; a waiting one starts."""
    waiting = waiting_rest(h)
    assert version(h) == 2
    older = older_catalogue_rule(h, 'rest_between_duties', number(8), state)
    assert version(h) == 1 and on_the_page(h, older)
    assert activate(h, waiting)['record']['status'] == 'active'
    assert version(h) == 1 and on_the_page(h, older)
    assert refused(h, 'workload_limit') == refusal(older)
    if state == 'off':  # switched on again beside the newer rule: both are in force
        again = approve(h, propose(h, 'rest_between_duties', [number(8)], policy_id=older['id'], revision=older['revision'])['record'])
        with transaction(h.app.state.engine) as db:
            assert {db.get(m.Policy, ident).status for ident in (again['id'], waiting['id'])} == {'active'}


@pytest.mark.parametrize('entry,line,settings', [('days_in_a_row', number(6, 'max'), {}),
    ('allocation_order', {'id': str(uuid.uuid4()), 'numbers': {'session_priority': {'value': 10, 'level': 'medium'}}},
     {'settings': {'allocation_preference': {'priority': 0}}})], ids=['days_in_a_row', 'allocation_order'])
@pytest.mark.parametrize('state', ['off', 'ended'])
@databases
def test_the_way_out_that_is_offered_works(h, state, entry, line, settings):
    """One rule per entry: the older one holds its place. Moving it along is offered only where the conversion does it."""
    older = older_catalogue_rule(h, entry, line, state, **settings)
    assert refused(h, entry, older) == refusal(older, move=True)
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent full review'}, change['id'], change['revision'])
    assert version(h) == 2


@databases
def test_a_rule_that_is_not_active_is_not_sent_to_the_conversion(h):
    """The conversion passes over it, so the department would stay where it is: retiring it is the way out."""
    older = older_policy(h, active=False)
    assert version(h) == 1
    assert refused(h, 'workload_limit') == refusal(older)
    retire_rule(h, older, 'Independent retirement')
    assert version(h) == 2 and propose(h, 'workload_limit', [], catalogue_version=2)['record']['status'] == 'proposed'


def test_the_older_rule_is_named_only_to_rule_readers(monkeypatch):
    from types import SimpleNamespace
    from apps.api.services import rule_catalogue_v2
    from apps.api.services.catalogue_version import older_form_refusal
    from packages.contracts.schemas import PERMISSIONS

    older = [{'id': 'cap', 'name': 'Synthetic private cap'}]
    monkeypatch.setattr(rule_catalogue_v2, 'plan', lambda db, actor: {'blocked': [], 'bindings': [{'source_policy_id': 'cap'}]})
    reader = SimpleNamespace(permits=lambda *roles: bool(set(roles) & {'coordinator'}))
    other = SimpleNamespace(permits=lambda *roles: bool(set(roles) & {'staff'}))
    assert 'staff' not in PERMISSIONS['rules.read']
    assert 'Synthetic private cap' in older_form_refusal(None, reader, older)
    hidden = older_form_refusal(None, other, older)
    assert 'Synthetic private cap' not in hidden and 'older form' in hidden


@pytest.mark.parametrize('entry', ['spread_evenly', 'allocation_order', 'absence_closure'])
@databases
def test_a_waiting_line_entry_starts_beside_an_older_rule_too(h, entry):
    lines = [number(1, 'max')] if entry == 'spread_evenly' else []
    waiting = propose(h, entry, lines, catalogue_version=2, on=bool(lines))['record']
    older = h.policy(WEEKLY_CAP)
    h.command('coordinator', 'policy.activate', {'reason': 'Same proposer'}, waiting['id'], waiting['revision'], status=403)
    approved = activate(h, waiting)['record']
    assert approved['status'] == 'active' and approved['definition'] == waiting['definition']
    assert version(h) == 1
    listed = {e['id']: e for e in h.get('coordinator', '/api/rules/catalogue')['entries']}
    assert listed[entry]['rule']['id'] == approved['id'] and listed[entry]['catalogue_version'] == 2
    with transaction(h.app.state.engine) as db:
        assert (db.get(m.Policy, older['id']).status, db.get(m.Policy, older['id']).revision) == ('active', older['revision'])


def supervised_session(h, trainees=3):
    """One session with two supervisors, and `trainees` trainees who all follow the first one: a gap of `trainees`."""
    from .governance_support import add_department_people

    with transaction(h.app.state.engine, write=True) as db:
        people = [m.Person(organisation_id=h.seed['organisation_id'], display_name=f'Synthetic spread person {n}')
                  for n in range(trainees + 2)]
        add_department_people(h, db, people)
        for n, person in enumerate(people):
            db.add(m.Membership(department_id=h.seed['department_id'], person_id=person.id, starts_on=date(2020, 1, 1),
                                category_id=h.seed['category' if n < 2 else 'trainee_category']))
            db.add(m.Eligibility(department_id=h.seed['department_id'], person_id=person.id,
                                 service_id=h.seed['services'][0], starts_on=date(2020, 1, 1)))
            if n < 2:
                db.add(m.CapabilityGrant(department_id=h.seed['department_id'], person_id=person.id,
                    capability_id=h.seed['supervisor_capability'], granted_by=h.seed['identities']['admin'],
                    evidence='Synthetic competence', starts_on=date(2020, 1, 1)))
        supervisors, learners = [p.id for p in people[:2]], [p.id for p in people[2:]]
    kind = h.configure('assignment_types', {'name': 'Synthetic supervised session', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': trainees, 'require_pairing': True}}})['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    seats = [{'person_id': ident, 'start': start, 'end': end, 'participation': 'supervisor'} for ident in supervisors] + [
        {'person_id': ident, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisors[0]}
        for ident in learners]
    rota = h.shift(h.workspace('Uneven session'), start, end, seats, typ=kind['id'])['workspace']
    return rota, supervisors, learners


@databases
def test_a_waiting_spread_rule_binds_checker_saved_check_and_solver_beside_an_older_rule(h):
    from packages.domain import cp_sat

    rota, supervisors, learners = supervised_session(h)
    waiting = propose(h, 'spread_evenly', [number(1, 'max')], catalogue_version=2)['record']
    older = h.policy(WEEKLY_CAP)
    before = findings(h, rota)
    approved = activate(h, waiting)['record']
    after = findings(h, rota)
    assert set(before) <= set(after)
    assert {row[:3] for row in set(after) - set(before)} == {('SUPERVISION_LEVEL', 'error', waiting['id'])}
    retired = retire_rule(h, approved, 'Independent retirement')['record']
    assert findings(h, rota) == before
    h.command('approver', 'policy.restore', {'reason': 'Independent restoration'}, retired['id'], retired['revision'])
    assert findings(h, rota) == after

    data = h.snapshot(h.detail(rota)['workspace'])
    assert {waiting['id'], older['id']} <= {p['id'] for p in data['policies']}
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}
    [session] = data['shifts']

    def solved(first, *without):
        """`first` of the trainees are fixed to the first supervisor, the others to the second."""
        view = deepcopy(data)
        view['policies'] = [p for p in view['policies'] if p['id'] not in without]
        for seat in view['shifts'][0]['participants']:
            seat['fixed'] = True
            if seat['person_id'] in learners:
                seat['supervisor_person_id'] = supervisors[0 if learners.index(seat['person_id']) < first else 1]
        return cp_sat.generate(view, 5, 1, feasibility_only=True)['solver_status']

    assert len(session['participants']) == 5
    assert solved(3, waiting['id']) == 'FEASIBLE'
    assert solved(3) == 'INFEASIBLE'  # three against none: only the newly approved rule forbids it
    assert solved(2) == 'FEASIBLE'

    # Gone for good, it can be proposed and approved anew once the older rule has gone.
    retire_rule(h, next(p for p in h.snapshot(h.detail(rota)['workspace'])['policies'] if p['id'] == waiting['id']),
                'Independent retirement')
    retire_rule(h, older, 'Independent retirement')
    again = activate(h, propose(h, 'spread_evenly', [number(1, 'max')], catalogue_version=2)['record'])['record']
    assert ('SUPERVISION_LEVEL', 'error', again['id']) in {row[:3] for row in findings(h, rota)}


@databases
def test_two_waiting_rules_start_together_beside_an_older_rule(h):
    rest = waiting_rest(h)
    spread = propose(h, 'spread_evenly', [number(1, 'max')], catalogue_version=2)['record']
    h.policy(WEEKLY_CAP)
    h.command('approver', 'policy.activate_many', {'reason': 'Independent review of both', 'items': [
        {'policy_id': row['id'], 'expected_revision': row['revision']} for row in (rest, spread)]})
    with transaction(h.app.state.engine) as db:
        assert {db.get(m.Policy, row['id']).status for row in (rest, spread)} == {'active'}
    rota = short_rest(h)
    assert ('MIN_REST', 'error', rest['id']) in {row[:3] for row in findings(h, rota)}
    assert {rest['id'], spread['id']} <= {p['id'] for p in active_rules(h.snapshot(h.detail(rota)['workspace']))}


@databases
def test_a_changed_original_is_still_refused_beside_an_older_rule(h):
    current = activate(h, waiting_rest(h))['record']
    h.policy(WEEKLY_CAP)
    changed = propose(h, 'duty_spacing', [number(12)], policy_id=current['id'], revision=current['revision'],
                      catalogue_version=2)['record']
    retire_rule(h, current, 'Retire the reviewed original')
    assert activate(h, changed, status=409)['error']['code'] == 'STALE_REVISION'
