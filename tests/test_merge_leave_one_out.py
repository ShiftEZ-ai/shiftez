"""One change that does not work never stops the rest of a merge (issue 4873): it is marked, can be left out, and the preview
checks exactly what is then merged."""
from datetime import datetime

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_client_merge_panel import bundle
from .test_client_rota_lifecycle import _run_node
from .test_p2_groups import _p2_groups_pg_pool, _p2_groups_sqlite_pool, apply, fork, h, pg  # noqa: F401
from .test_planning_groups_drafts import REASON, edit, integrated, tree

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def preview(h, source, target, **choices):  # noqa: F811
    return h.command('coordinator', 'workspace.merge.preview', {'source_workspace_id': source['id'], 'reason': REASON,
                     'background': False, **({'choices': choices} if choices else {})}, target['id'], target['revision'])


def draft_with_one_on_leave(h):  # noqa: F811
    """Two people of the planner's group on one session in the draft; the second has recorded leave that day."""
    good, away = h.seed['people'][:2]
    typ = h.configure('assignment_types', {'name': 'Two places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']
    workspace, _, _ = integrated(h, typ=typ, membership=tree(good, away))
    source = fork(h, workspace)
    local = h.detail(source)['shifts'][0]
    source = edit(h, source, local, [{'person_id': p, 'start': local['start'], 'end': local['end']} for p in (good, away)])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=away, start=datetime.fromisoformat(local['start']),
            end=datetime.fromisoformat(local['end']), kind='recorded_leave', counts_as_unavailable=True,
            private_reason='Synthetic absence', recorded_by=h.seed['identities']['coordinator']))
    return workspace, source, good, away


@BOTH
def test_the_change_that_does_not_work_is_left_out_and_the_rest_is_merged(h):  # noqa: F811
    workspace, source, good, away = draft_with_one_on_leave(h)
    first = preview(h, source, workspace)['merge']
    ids = {b['person_id']: b['id'] for b in first['bundles']}
    assert first['can_apply'] is False and set(first['choices'].values()) == {'yours'}
    assert away in {f.get('person_id') for f in first['new_or_worse_findings']}
    second = preview(h, source, workspace, **{ids[away]: 'not_merged'})
    assert second['merge']['can_apply'] and second['merge']['selected_bundle_ids'] == [ids[good]]
    assert second['merge']['choices'] == {ids[good]: 'yours', ids[away]: 'not_merged'}
    result = apply(h, workspace, second, bundle_ids=[ids[good]], choices=second['merge']['choices'])['workspace']
    assert [p['person_id'] for p in h.detail(result)['shifts'][0]['participants']] == [good]


@BOTH
def test_leave_without_a_reason_is_still_refused_when_it_is_not_left_out(h):  # noqa: F811
    workspace, source, _, _ = draft_with_one_on_leave(h)
    assert apply(h, workspace, preview(h, source, workspace), status=409)['error']['code'] == 'MERGE_CONFLICT'
    assert h.detail(workspace)['shifts'][0]['participants'] == []


@BOTH
def test_a_preview_checks_the_side_that_was_chosen_and_ignores_choices_that_no_longer_exist(h):  # noqa: F811
    person = h.seed['people'][0]
    workspace, shift, _ = integrated(h)
    source = fork(h, workspace)
    local = h.detail(source)['shifts'][0]
    row = {'person_id': person, 'start': local['start'], 'end': local['end']}
    source = edit(h, source, local, [row])['workspace']
    workspace = edit(h, workspace, shift, [{**row, 'team_lead': True}], role='admin')['workspace']
    [contested] = preview(h, source, workspace)['merge']['bundles']
    chosen = preview(h, source, workspace, **{contested['id']: 'yours', 'gone since': 'yours'})['merge']
    assert chosen['selected_bundle_ids'] == [contested['id']] and chosen['choices'] == {contested['id']: 'yours'}
    # A choice this bundle does not allow falls back to the careful one.
    assert preview(h, source, workspace, **{contested['id']: 'not_merged'})['merge']['choices'] == {contested['id']: 'rota'}


PANEL = r"""
const {bundles, findings, url} = JSON.parse(process.argv[1]);
const {mergePanel} = await import(url), sent = [];
let last;
globalThis.fetch = async (path, init) => {
  const body = init?.body ? JSON.parse(init.body) : null;
  if (body) { last = body; sent.push([body.kind, body.payload.choices || null, body.payload.bundle_ids || null]); return json({job: {id: 'j', status: 'queued'}}); }
  if (String(path).endsWith('/summary')) return json({revision: 1});
  if (String(path).startsWith('/api/jobs/j/status')) return json({job: {id: 'j', status: 'succeeded'}});
  const choices = Object.fromEntries(bundles.map(b => [b.id, last.payload.choices?.[b.id] || b.allowed_choices[0]]));
  const bad = findings.length && choices.bad === 'yours';
  return json({job: {result: {merge: {id: 'm', target_revision: 1, bundles, choices, can_apply: !bad, after: {must: 0}, new_or_worse_findings: bad ? findings : []}}}}); };
await mergePanel({id: 'd', name: 'Mine', visibility: 'private', revision: 1}, {rota: {id: 'r', name: 'Rota', revision: 1}, time: x => x.slice(11, 16),
  day: x => x.slice(0, 10), ring() {}, done() {}, person: id => ({a: 'Alex', b: 'Blair'})[id] || id});
const panel = () => document.querySelector('.merge-panel'), go = () => panel()?.querySelector('footer')?.querySelectorAll('button')[0];
const until = async test => { for (let i = 0; i < 80 && !test(); i++) { await settle(); await new Promise(r => setTimeout(r, 50)); } };
const look = () => ({go: go().textContent, off: Boolean(go().disabled), rows: panel().querySelector('.merge-fits').querySelectorAll('li').map(n => n.textContent)});
await until(go); const first = look();
panel().querySelectorAll('button').find(b => b.getAttribute('aria-label')?.startsWith('Leave out: Blair')).click();
const left = look(); go().click(); await until(() => sent.length === 2 && go()); const second = look();
go().click(); await until(() => sent.length === 3);
console.log(JSON.stringify({first, left, second, sent, failures}));
process.exit(0);
"""


def test_the_panel_marks_the_cause_and_merges_exactly_what_was_checked_again(client_modules):
    good, bad = bundle('good', person='a', days=[3]), bundle('bad', person='b', days=[4])
    for row in (good, bad):
        row['allowed_choices'] = ['yours', 'not_merged']
    got = _run_node(client_modules, PANEL, {'bundles': [good, bad], 'url': (client_modules / 'drafts.js').as_uri(),
                                            'findings': [{'message': 'Blair is away', 'shift_id': 's4', 'person_id': 'b'}]})
    assert got['failures'] == [], got
    first, left, second = got['first'], got['left'], got['second']
    assert first['off'] and first['go'] == 'Merge 2 changes'
    assert 'Causes a must-fix' in first['rows'][0] and 'Blair' in first['rows'][0]  # the cause stands first
    assert left['go'] == 'Check again' and not left['off']
    assert second['go'] == 'Merge 1 change' and not second['off'] and 'Put back' in ''.join(second['rows'])
    # Only the decision travels to the next preview; the merge gets exactly what that one checked.
    assert got['sent'] == [['workspace.merge.preview', None, None], ['workspace.merge.preview', {'bad': 'not_merged'}, None],
                           ['workspace.merge.apply', {'good': 'yours', 'bad': 'not_merged'}, ['good']]]
