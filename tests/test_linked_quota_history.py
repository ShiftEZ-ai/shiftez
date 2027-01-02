"""Linked rota quota inputs, selection and stale evidence without a database."""
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm.evaluator import _EvaluatorCompiler

from apps.api import models as m, snapshots
from apps.api.services import jobs, schedule
from apps.api.settings import quota_policy_limit
from apps.worker import main as worker
from packages.domain.input_manifest import digest, feasibility_token, manifest, toolchain
from packages.domain.quotas import applicable_policies, project_report
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.validation import evaluate
from tests.rota_strategies import DEPARTMENT, policy, snapshot, uid

pytestmark = pytest.mark.unit
A, B, C = [uid(f'week-{day}') for day in (4, 11, 18)]
ZONE = 'Etc/UTC'


def week(day, ident, previous, revision=1):
    return SimpleNamespace(id=ident, department_id=DEPARTMENT, status='draft', archived_at=None,
                           starts_on=date(2026, 10, day), ends_on=date(2026, 10, day + 7),
                           context_draft_id=previous, content_revision=revision,
                           last_end=None, issued_zone=None, base_publication_id=None, replaces_publication_id=None)


def third(monkeypatch, *, days=21, added=(), comparison='maximum', missing=False, published=False, archived=None):
    dates = [4, 11, 18, *added]
    data = snapshot({'zone': ZONE, 'first': '2026-10-04', 'people': 1, 'duties': [[d - 4, 'day'] for d in dates],
                     'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': [[i, 0] for i in range(len(dates))]})
    data['policies'] = [policy('Shared limit', {'kind': 'block_quota', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-25', 'metric': 'duties', 'window_alignment': 'rolling', 'window_days': days,
        'comparison': comparison, 'amount': 3 if days == 21 else 2}, {'person_id': uid('p0')})]
    a, b, c = week(4, A, None, 1 + added.count(6)), week(11, B, A, 1 + added.count(16)), week(18, C, B)
    if archived:
        (a if archived == A else b).archived_at = datetime.fromisoformat('2026-10-01T00:00:00+00:00')
    data['workspace'].update(id=C, starts_on='2026-10-18', ends_on='2026-10-25', context_draft_id=B)
    for day, row in zip(dates, data['shifts'], strict=True):
        row['workspace_id'] = (A, B, C)[(day - 4) // 7]
    own = [row for row in data['shifts'] if row['workspace_id'] == C]
    data['focus_ids'] = [row['id'] for row in own]
    pubs = []
    if published:
        a.status = 'published'
        pubs.append(SimpleNamespace(id=uid('issued'), workspace_id=A, department_id=DEPARTMENT, sequence=1,
                                    starts_on=a.starts_on, ends_on=a.ends_on, effective_until=None))
    db = SimpleNamespace(execute=lambda _: [b] if missing else [b, a])
    monkeypatch.setattr(schedule, 'counted_publications', lambda *args, **kwargs: pubs)
    policies = applicable_policies(data)
    lo, hi = snapshots._quota_window(*snapshots.snapshot_window(c, ZONE), policies, ZONE)
    data['quota_context'] = {'start': lo.isoformat(), 'end': hi.isoformat(), 'complete': True,
                             'publications': [{'workspace_id': A, 'publication_id': p.id, 'sequence': 1} for p in pubs]}
    snapshots._attach_draft_context(db, c, data, policies, True)
    _, query = snapshots.external_schedule(db, c, [DEPARTMENT], lo, hi, ZONE, context_draft=data.get('context_draft'))
    # Exercise the actual query predicate, independent of the expected counts.
    selected = _EvaluatorCompiler(m.Shift).process(query.whereclause) if pubs or data.get('context_draft') else None
    data['shifts'] = own + [row for row in data['shifts'] if selected and selected(m.Shift(
        id=row['id'], workspace_id=row['workspace_id'], start=datetime.fromisoformat(row['start']),
        end=datetime.fromisoformat(row['end'])))]
    data['input_manifest'] = manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    return data, snapshots.context_draft_hint(db, c)


@pytest.mark.parametrize('comparison', ['maximum', 'minimum'])
def test_linked_third_week_counts_both_predecessors_once(monkeypatch, comparison):
    before, _ = third(monkeypatch, comparison=comparison)
    after, hint = third(monkeypatch, comparison=comparison, added=(6,))
    assert before['context_draft']['id'] == B
    assert [s['workspace_id'] for s in after['shifts']] == [C, A, B, A]
    assert before['fingerprint'] != after['fingerprint']
    assert feasibility_token(before) != feasibility_token(after)
    old = before['input_manifest']['dirty_hint']
    assert snapshots.checked_context_hint(hint, old)['context_draft'] != old['context_draft']
    for data, actual in ((before, 3), (after, 4)):
        checked = evaluate(data)
        report = checked['quota_report']
        assert report['complete'] and [r['actual'] for r in report['rows']] == [actual]
        assert report['source_drafts'] == [{'workspace_id': B, 'content_revision': 1},
                                           {'workspace_id': A, 'content_revision': actual - 2}]
        personal = project_report(report, uid('p0'))
        assert not {'source_draft', 'source_drafts', 'source_publications'} & personal.keys()
        expected = ['QUOTA_ABOVE_MAXIMUM'] if comparison == 'maximum' and actual == 4 else []
        assert [f['code'] for f in checked['findings'] if f['severity'] == 'error'] == expected
        assert checked['valid'] is (not expected)


@pytest.mark.parametrize('changed', [None, 'revision', 'history', 'incomplete'])
def test_quota_activation_compares_linked_inputs_independently_of_window(monkeypatch, changed):
    from packages.domain.feasibility import check

    proposed, hint = third(monkeypatch, days=7)
    baseline = {**proposed, 'policies': [], **snapshots._quota_context_hint(hint, None)}
    baseline.pop('quota_context')
    if changed == 'revision':
        proposed['context_draft']['content_revision'] += 1
    if changed == 'history':
        proposed['context_draft']['history'] = hint['context_draft']['history']
    if changed == 'incomplete':
        proposed['quota_context']['complete'] = False
    result = check({'baseline': baseline, 'proposed': proposed, 'bindings': [],
                    'check_seconds': 10, 'fingerprint': proposed['fingerprint']})
    assert result['comparison_complete'] is (changed is None)
    assert result['no_new_problems'] is (changed is None)


def test_short_window_keeps_one_hop_currency(monkeypatch):
    before, _ = third(monkeypatch, days=7)
    outside, hint = third(monkeypatch, days=7, added=(6,))
    inside, _ = third(monkeypatch, days=7, added=(16, 17))
    assert before['fingerprint'] == outside['fingerprint'] != inside['fingerprint']
    assert [s['workspace_id'] for s in outside['shifts']] == [C, B]
    dirty = before['input_manifest']['dirty_hint']
    assert snapshots.checked_context_hint(hint, dirty)['context_draft'] == dirty['context_draft']
    assert evaluate(outside)['valid']
    assert 'QUOTA_ABOVE_MAXIMUM' in {row['code'] for row in evaluate(inside)['findings']}


def test_missing_required_history_is_unresolved_while_issued_work_counts(monkeypatch):
    incomplete, _ = third(monkeypatch, missing=True)
    check = evaluate(incomplete)
    assert not check['valid'] and not check['quota_report']['complete']
    assert 'QUOTA_CONTEXT_MISSING' in {f['code'] for f in check['findings']}
    issued, _ = third(monkeypatch, published=True, added=(6,))
    check = evaluate(issued)
    assert check['quota_report']['complete'] and not check['valid']
    assert [r['actual'] for r in check['quota_report']['rows']] == [4]
    assert 'history' not in issued['context_draft']


@pytest.mark.parametrize('archived,expected', [(A, [C, B]), (B, [C])])
def test_archive_ends_planning_context_until_restored(monkeypatch, archived, expected):
    inactive, _ = third(monkeypatch, archived=archived, added=(6,))
    assert [row['workspace_id'] for row in inactive['shifts']] == expected
    check = evaluate(inactive)
    assert check['valid'] and check['quota_report']['complete']
    restored, _ = third(monkeypatch, added=(6,))
    assert restored['fingerprint'] != inactive['fingerprint']
    assert 'QUOTA_ABOVE_MAXIMUM' in {f['code'] for f in evaluate(restored)['findings']}


def test_pre_upgrade_frozen_proposals_cannot_be_resumed(monkeypatch):
    data, _ = third(monkeypatch)
    data.update(generation_engine='cp_sat', compiler_version=COMPILER_VERSION, quota_policy_limit=quota_policy_limit())
    old = dict(toolchain(data['quota_policy_limit']), validator='manual-core-132')
    job = SimpleNamespace(requested_by='planner', search_control={}, read_metadata={})
    db = SimpleNamespace(get=lambda *args: SimpleNamespace(disabled=False))
    monkeypatch.setattr(worker, 'may_run', lambda *args: True)
    data['input_manifest'] = manifest(data)
    assert worker.generation_refusal(db, job, snapshot=data) is None
    data['input_manifest']['components']['toolchain'] = digest(old)
    for manifest_present in (True, False):
        if not manifest_present:
            del data['input_manifest']
        assert jobs.frozen_toolchain_stale(data)
        assert worker.generation_refusal(db, job, snapshot=data) == 'STALE_SCHEDULER'
    assert not jobs.frozen_toolchain_stale({**data, '_deferred_generation': True})


def test_an_overnight_ancestor_only_supplies_work_across_the_exact_boundary(monkeypatch):
    a, b, c = week(4, A, None), week(11, B, A), week(18, C, B)
    since = '2026-10-11T00:00:00+00:00'
    db = SimpleNamespace(execute=lambda _: [b, a])
    a.last_end = datetime.fromisoformat(since)
    hint = snapshots._quota_context_hint(snapshots.context_draft_hint(db, c), since)
    assert 'history' not in hint['context_draft']
    a.last_end = datetime.fromisoformat('2026-10-11T06:00:00+00:00')
    hint = snapshots._quota_context_hint(snapshots.context_draft_hint(db, c), since)
    monkeypatch.setattr(schedule, 'counted_publications', lambda *args, **kwargs: [])
    _, query = snapshots.external_schedule(db, c, [DEPARTMENT], *snapshots.snapshot_window(c, ZONE),
                                            ZONE, **hint)
    selected = _EvaluatorCompiler(m.Shift).process(query.whereclause)
    shift = m.Shift(id=uid('night'), workspace_id=A, start=datetime.fromisoformat('2026-10-10T22:00:00+00:00'),
                    end=a.last_end)
    assert selected(shift)
    shift.end = datetime.fromisoformat(since)
    assert not selected(shift)


def test_projected_nights_use_the_quota_edge_instead_of_the_padded_read(monkeypatch):
    a, b, c = week(4, A, None), week(11, B, A), week(18, C, B)
    since = '2026-10-11T00:00:00+00:00'
    db = SimpleNamespace(execute=lambda _: [b, a], scalars=lambda _: [], info={})
    full = snapshots.context_draft_hint(db, c)
    start = '2026-10-10T22:00:00+00:00'
    edge = dict(id=uid('edge'), workspace_id=A, start=start, end=since)
    night = dict(edge, id=uid('night'), end='2026-10-11T03:00:00+00:00')
    changes = {A: {edge['id']: edge}}
    assert 'history' not in snapshots._quota_context_hint(full, since, changes)['context_draft']
    changes[A][night['id']] = night
    current = snapshots._quota_context_hint(full, since, changes)
    assert [d['id'] for d in snapshots.context_drafts(current)] == [B, A]
    monkeypatch.setattr(schedule, 'counted_publications', lambda *args, **kwargs: [])
    lo, hi = datetime.fromisoformat(start), datetime.fromisoformat(night['end'])
    _, rows = snapshots._snapshot_external_schedule(db, c, [DEPARTMENT], lo, hi, ZONE, None, None, current, None, changes)
    assert rows == [night]
    assert 'history' not in snapshots._quota_context_hint(current, None, changes)['context_draft']
    assert 'history' not in snapshots._quota_context_hint(full, night['end'], changes)['context_draft']


def test_continuity_adds_only_the_direct_draft_and_rejects_misplaced_ancestors(monkeypatch):
    from apps.api.errors import Problem
    from apps.api.services.catalogue_preview import _require_within_period

    current, _ = third(monkeypatch)
    c = week(18, C, B)
    _, early, direct = current['shifts']
    changes = {row['workspace_id']: {row['id']: row} for row in (early, direct)}
    lo = datetime.fromisoformat(direct['end'])
    supervisor = direct['participants'][0]['person_id']
    monkeypatch.setattr(snapshots, '_continuity_needs', lambda *_: {uid('trainee'): date(2026, 10, 4)})
    seats = iter([[(uid('seat'), uid('trainee'), supervisor, early['start'], direct['end'])], []])
    db = SimpleNamespace(execute=lambda _: next(seats), scalars=lambda _: [])
    rows = snapshots._continuity_history(db, c, [DEPARTMENT], lo, ZONE, current, None, changes)
    assert rows == [direct]
    misplaced = dict(early, start=direct['start'], end=direct['end'])
    data = {'organisation': {'timezone': ZONE}, 'context_draft': current['context_draft']}
    _require_within_period(data, {A: {early['id']: early}})
    for row in (misplaced, dict(early, workspace_id=B), dict(early, id=direct['id'])):
        with pytest.raises(Problem) as exc:
            _require_within_period(data, {A: {early['id']: row}})
        assert (exc.value.status, exc.value.code) == (409, 'PREVIEW_INPUTS_INCOMPLETE')


def test_issued_ends_batch_local_boundaries_across_a_clock_change():
    from sqlalchemy.dialects import postgresql, sqlite

    a, b = week(4, A, None), week(11, B, A)
    a.issued_zone = b.issued_zone = 'Australia/Sydney'
    queries = []

    def execute(query):
        queries.append(query)
        return SimpleNamespace(all=lambda: [])

    assert snapshots._issued_ends(SimpleNamespace(execute=execute), [a, b]) == {}
    [query] = queries
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        bounds = [v for v in query.compile(dialect=dialect).params.values() if isinstance(v, datetime)]
        assert [v.isoformat() for v in bounds] == ['2026-10-03T14:00:00+00:00', '2026-10-10T13:00:00+00:00',
                                                 '2026-10-10T13:00:00+00:00', '2026-10-17T13:00:00+00:00']
    selected = _EvaluatorCompiler(m.Shift).process(snapshots._starts_in_period(*bounds[:2]))
    assert selected(m.Shift(start=bounds[0]))
    assert selected(m.Shift(start=datetime.fromisoformat('2026-10-10T12:59:59.999999+00:00')))
    assert not selected(m.Shift(start=bounds[1]))


@pytest.mark.parametrize('restore', [False, True])
def test_publication_matching_never_certifies_a_truncated_prefix(monkeypatch, restore):
    from packages.domain import quotas

    data, _ = third(monkeypatch)
    monkeypatch.setattr(quotas, 'MAX_SHIFTS', 1)
    c = week(18, C, B)
    published = SimpleNamespace(id=uid('pub'), workspace_id=uid('issued'), department_id=DEPARTMENT,
                                starts_on=date(2026, 10, 4), ends_on=c.starts_on, effective_until=None)
    monkeypatch.setattr(schedule, 'counted_publications', lambda *args, **kwargs: [published])
    earlier = data['shifts'][1]
    changes = {A: {earlier['id']: earlier}} if restore else {}
    db = SimpleNamespace(scalars=lambda _: [object()] * (2 if restore else 3))
    snapshots.external_schedule(db, c, [DEPARTMENT], *snapshots.snapshot_window(c, ZONE), ZONE,
                                context_draft=data['context_draft'], quota_context=data['quota_context'],
                                projected=changes)
    assert data['quota_context']['limit_exceeded']
    check = evaluate(data)
    assert not check['quota_report']['complete'] and not check['valid']
    assert 'QUOTA_SCOPE_LIMIT' in {f['code'] for f in check['findings']}


@pytest.mark.parametrize('matched,other_night', [(True, False), (True, True), (False, False)])
def test_shortened_replacement_cannot_leave_issued_hours_in_the_minimum(monkeypatch, matched, other_night):
    from tests.rota_strategies import participant

    data, _ = third(monkeypatch)
    data['policies'] = [policy('Hours', {'kind': 'block_quota', 'starts_on': '2026-10-11',
        'ends_on': '2026-10-25', 'metric': 'scheduled_hours', 'comparison': 'minimum', 'amount': 21, 'proration_bounds': 'none'},
        {'person_id': uid('p0')})]
    own, template, middle = data['shifts']
    a, b, c = week(4, A, None), week(11, B, A), week(18, C, B)
    issued = SimpleNamespace(id=uid('published'), workspace_id=uid('official'), department_id=DEPARTMENT,
                             starts_on=a.starts_on, ends_on=a.ends_on, effective_until=None)
    start = '2026-10-10T22:00:00+00:00'

    def night(name, workspace, end):
        stop = f'2026-10-11T{end}:00:00+00:00'
        return dict(template, id=uid(name), workspace_id=workspace, start=start, end=stop,
                    participants=[participant(uid(name), uid('p0'), start, stop)])

    old = night('issued', issued.workspace_id, '06')
    replacement = night('short', A, '00')
    if matched:
        replacement['lineage_id'] = old['id']
    candidates = [old, replacement]
    if other_night:
        candidates.append(dict(night('other', A, '02'), participants=[]))
    a.last_end = max(datetime.fromisoformat(s['end']) for s in candidates[1:])
    a.issued_zone = ZONE
    ends = SimpleNamespace(all=lambda: [(A, datetime.fromisoformat(old['end']))])
    db = SimpleNamespace(execute=lambda q: [b, a] if 'ancestor' in q.selected_columns else ends, scalars=lambda _: candidates)
    monkeypatch.setattr(schedule, 'counted_publications', lambda *args, **kwargs: [issued])
    monkeypatch.setattr(snapshots, 'shift_records', lambda db, rows: rows)
    policies = applicable_policies(data)
    lo, hi = snapshots._quota_window(*snapshots.snapshot_window(c, ZONE), policies, ZONE)
    snapshots._attach_draft_context(db, c, data, policies, True)
    _, query = snapshots.external_schedule(db, c, [DEPARTMENT], lo, hi, ZONE, context_draft=data['context_draft'],
                                           quota_context=data['quota_context'])
    selected = _EvaluatorCompiler(m.Shift).process(query.whereclause)
    data['shifts'] = [own] + [s for s in [middle, *candidates] if selected(m.Shift(
        id=s['id'], workspace_id=s['workspace_id'], start=datetime.fromisoformat(s['start']),
        end=datetime.fromisoformat(s['end'])))]
    data['quota_context']['planned_publication_intervals'] = [('2026-10-11', '2026-10-18')]
    if old in data['shifts']:
        data['quota_context']['publications'] = [{'workspace_id': issued.workspace_id, 'publication_id': issued.id, 'sequence': 1}]
    data['input_manifest'] = manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    check = evaluate(data)
    assert [r['actual'] for r in check['quota_report']['rows']] == [16 if matched else 22]
    assert check['quota_report']['complete'] and check['valid'] is (not matched)
    assert ('QUOTA_BELOW_MINIMUM' in {f['code'] for f in check['findings']}) is matched
    dirty = data['input_manifest']['dirty_hint']
    a.content_revision += 1
    hint = snapshots.context_draft_hint(db, c)
    assert snapshots.checked_context_hint(hint, dirty)['context_draft'] != dirty['context_draft']
    assert 'history' not in snapshots._quota_context_hint(hint, '2026-10-12T00:00:00+00:00')['context_draft']


@pytest.mark.parametrize('link', ['context', 'workspace', None, 'deferred', 'no_quota'])
def test_frozen_legacy_quota_currency_matches_apply_for_current_and_changed_inputs(monkeypatch, link):
    from apps.api.serialization import job_read_metadata
    from apps.api.services.job_reads import generation_currency, result_stale

    data, _ = third(monkeypatch)
    data.pop('input_manifest')
    data.update(generation_engine='cp_sat', compiler_version=COMPILER_VERSION, quota_policy_limit=quota_policy_limit())
    if link in ('workspace', None):
        data.pop('context_draft')
    if link in ('context', None):
        data['workspace'].pop('context_draft_id')
    if link == 'deferred':
        data['_deferred_generation'] = True
    if link == 'no_quota':
        data.pop('quota_context')
    result = {'status': 'candidate_feasible', 'algorithm_version': COMPILER_VERSION}
    job = SimpleNamespace(input_snapshot=data, result=result)
    projection = job_read_metadata(data, result)
    inputs = projection['input_snapshot']
    assert not {'workspace', 'context_draft', 'quota_context'} & inputs.keys()
    blocked = link in ('context', 'workspace')
    assert jobs.application_toolchain_current(job) is (not blocked)
    for current in (data['fingerprint'], 'changed'):
        stale = result_stale(job, projection, current, None, input_fingerprint=data['fingerprint'])
        recheck = jobs.application_recheckable(inputs, projection['result'])
        currency = generation_currency(job, projection, stale=stale, can_recheck=recheck)
        if blocked:
            assert (stale, recheck, currency) == (True, False, 'unknown')
        elif link == 'deferred':
            assert stale is None and currency == 'preparing'
        else:
            assert recheck and currency == ('revalidation_required' if current == 'changed' else 'current')


def test_legacy_link_recovery_batches_only_missing_evidence_and_refuses_a_changed_attempt():
    from apps.api.services.job_reads import recover_quota_links

    inputs = {'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
    rows = [(name, 2, 1, 'generation', {**inputs, **fields}) for name, fields in (
        ('linked', {}), ('unlinked', {}), ('replaced', {}), ('already_known', {'_linked_quota': False}),
        ('deferred', {'_deferred_generation': True}), ('old_compiler', {'compiler_version': 'obsolete'}),
        ('prepared', {'input_manifest': {}}))]
    calls = []

    def execute(query):
        calls.append(query)
        assert len(query.selected_columns) == 2
        return SimpleNamespace(all=lambda: [('linked', True), ('unlinked', False)])

    db = SimpleNamespace(execute=execute, get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='sqlite')))
    recover_quota_links(db, rows)
    assert len(calls) == 1
    assert [snapshot.get('_linked_quota') for *_, snapshot in rows] == [True, False, True, False, None, None, None]
    recover_quota_links(db, rows)
    assert len(calls) == 1
