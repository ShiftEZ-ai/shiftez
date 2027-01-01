"""Different-duty Why reads on an unchecked draft, using the real validator and scorer."""
from collections import Counter, OrderedDict
from copy import deepcopy
from types import SimpleNamespace

import pytest

from apps.api.services import events, staffing
from packages.contracts.schemas import WhyInput
from packages.domain import input_manifest, score
from tests.test_validation_score_wave2_equivalence import _rich_department


@pytest.fixture
def draft(monkeypatch):
    data = _rich_department(n_people=8, n_days=3, shifts_per_day=2)
    data['workspace']['revision'] = 1
    workspace = SimpleNamespace(**data['workspace'], validation=None, base_publication_id=None)
    org = SimpleNamespace(**data['organisation'], revision=1, input_revision=1, availability_revision=1)
    dept = SimpleNamespace(**data['department'], organisation_id=org.id, revision=1, catalogue_revision=1)
    actor = SimpleNamespace(organisation_id=org.id, department_id=dept.id, permits=lambda *roles: True)
    now = staffing.m.now()
    monkeypatch.setattr(staffing.m, 'now', lambda: now)
    state = SimpleNamespace(data=data, workspace=workspace, actor=actor, pending=False, expiry=None, sql_null=False)
    monkeypatch.setattr(staffing, '_WHY_SOURCE_CACHE', OrderedDict())
    monkeypatch.setattr(staffing, '_WHY_RESULT_CACHE', OrderedDict())
    monkeypatch.setattr(staffing, 'context_draft_hint', lambda *args: {})
    monkeypatch.setattr(staffing, 'hint_with_event_local_date', lambda *args: {})
    monkeypatch.setattr(events, 'projection_expiry', lambda *args: state.expiry)
    monkeypatch.setattr(staffing, 'domain_snapshot', lambda *args, **kwargs: deepcopy(data))
    refs = (lambda: org, lambda: dept)
    monkeypatch.setattr(staffing, '_engine_refs', lambda db: refs)

    # Simulate only the transaction's reads, including SQL NULL vs a JSON null after review withdrawal.
    def meta():
        length = None if workspace.validation is None else len(str(workspace.validation))
        return (dept, org, state.sql_null, *([None] * 9), length, state.pending)

    db = SimpleNamespace(info={}, new=set(), dirty=set(), deleted=[], get_bind=lambda: None,
                         execute=lambda query: SimpleNamespace(one=meta),
                         get=lambda model, *args, **kwargs: workspace if model is staffing.m.Workspace else dept)
    state.db = db

    def prepare(i, **kwargs):
        value = WhyInput(workspace_id=workspace.id, expected_revision=workspace.revision,
                         shift_ids=[data['focus_ids'][i]], **kwargs)
        return *staffing.prepare_why(db, actor, value), value

    state.prepare = prepare
    return state


def test_second_duty_keeps_every_trial_and_the_exact_answer(draft, monkeypatch):
    # A participant leaves halfway through a duty. Coverage is per interval, not per duty.
    shift = draft.data['shifts'][4]
    shift['participants'][0]['end'] = shift['start'].replace('T08:', 'T10:')
    draft.data['input_manifest'] = input_manifest.manifest(draft.data)
    draft.data['fingerprint'] = draft.data['input_manifest']['token']
    calls = Counter()
    pairs, trials = [], []
    evaluate, schedule, effects = staffing.evaluate, score.schedule_score, score.placement_effects

    def checked(data, **kwargs):
        calls['full' if kwargs == dict(explain_findings=False, session_parts=True) else 'candidate'] += 1
        return evaluate(data, **kwargs)

    def scored(data, *args, **kwargs):
        assert not any(key.startswith('_why_') for key in data)
        result = schedule(data, *args, **kwargs)
        if '_partial' in data:
            trials.append(result)
        else:
            calls['base'] += 1
        return result

    def placed(data, check, *args, **kwargs):
        pairs.append((check, kwargs['base_score']))
        return effects(data, check, *args, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', checked)
    monkeypatch.setattr(score, 'schedule_score', scored)
    monkeypatch.setattr(score, 'placement_effects', placed)
    staffing.why(*draft.prepare(0))
    assert calls['full'] == calls['base'] == 1
    assert len(pairs[0][0]['coverage']) > len(draft.data['focus_ids'])
    pairs[0][0]['findings'].clear()
    pairs[0][1]['score'] = -1
    calls.clear()
    trials.clear()
    warm = staffing.why(*draft.prepare(1))
    assert calls['full'] == calls['base'] == 0
    warm_trials, warm_calls = trials.copy(), calls.copy()
    assert len(warm_trials) == 6
    staffing._WHY_RESULT_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    calls.clear()
    trials.clear()
    cold = staffing.why(*draft.prepare(1))
    assert calls == warm_calls + Counter(full=1, base=1)
    assert warm == cold and warm_trials == trials and pairs[1] == pairs[2]
    assert pairs[1][0]['quota_report']['complete']
    assert not any(key.startswith('_why_') for key in next(iter(staffing._WHY_SOURCE_CACHE.values()))['base_index']['fast'])


def test_pending_check_retires_the_old_generation_even_if_cleared_again(draft):
    source, options, value = draft.prepare(0)
    draft.pending = True
    pending = draft.prepare(1)
    draft.pending = False
    after = draft.prepare(2)
    staffing.why(source, options, value)
    staffing.why(*pending)
    entry = next(iter(staffing._WHY_SOURCE_CACHE.values()))
    assert 'fallback' not in entry
    staffing.why(*after)
    assert 'fallback' in entry
    draft.workspace.validation = {'scope': 'command_changes', 'display_pending': True}
    staffing.why(*draft.prepare(3))
    assert 'fallback' not in entry


def test_replacement_during_scoring_cannot_receive_old_evidence(draft, monkeypatch):
    source, options, value = draft.prepare(0)
    cache = staffing._WHY_SOURCE_CACHE
    key, old = next(iter(cache.items()))
    schedule = score.schedule_score

    def replace(data, *args, **kwargs):
        if '_partial' not in data:
            cache[key] = dict(old)
        return schedule(data, *args, **kwargs)

    monkeypatch.setattr(score, 'schedule_score', replace)
    staffing.why(source, options, value)
    assert cache[key] is not old
    assert 'fallback' not in cache[key] and 'fallback' not in old


def test_only_one_pair_charged_to_source_budget_and_oversize_is_rejected(draft, monkeypatch):
    source, options, value = draft.prepare(0)
    cache = staffing._WHY_SOURCE_CACHE
    key, entry = next(iter(cache.items()))
    weight = entry['weight_bytes']
    monkeypatch.setattr(staffing, 'WHY_SOURCE_CACHE_MAX_BYTES', weight)
    staffing.why(source, options, value)
    assert 'fallback' not in entry and cache[key] is entry
    monkeypatch.setattr(staffing, 'WHY_SOURCE_CACHE_MAX_BYTES', weight * 2)
    draft.actor.organisation_id = 'another-organisation'
    other = draft.prepare(1)
    assert len(cache) == 2
    staffing.why(*other)
    assert key not in cache
    retained = next(iter(cache.values()))
    packed = retained['fallback'][1]
    charged = retained['weight_bytes']
    assert isinstance(packed, bytes) and charged >= weight + len(packed)
    staffing.why(*draft.prepare(2))
    assert retained['weight_bytes'] == charged


@pytest.mark.parametrize('case', ['runner', 'write', 'expiry', 'unkeyed', 'partial', 'stamp', 'fingerprint'])
def test_bypass(draft, case):
    if case == 'write':
        draft.db.dirty.add(1)
    if case == 'expiry':
        draft.expiry = staffing.m.now().timestamp() + 60
    runner = {'runner_up': True, 'person_id': next(iter(draft.data['people']))} if case == 'runner' else {}
    source, options, value = draft.prepare(0, **runner)
    if case == 'unkeyed':
        del source['_why_key']
    elif case == 'partial':
        source['_partial'] = None
    elif case == 'stamp':
        source['_why_validation_stamp'] = ('changed',)
    elif case == 'fingerprint':
        source['fingerprint'] = 'b' * 64
    answer = staffing.why(source, options, value)
    assert any('effect' in row for row in answer['sessions'][0]['rows'])
    assert all('fallback' not in entry for entry in staffing._WHY_SOURCE_CACHE.values())


@pytest.mark.parametrize('flag', ['_rounds_pending', '_ranked_pending', 'incomplete_quota', 'ambiguous'])
def test_incomplete_or_lossy_checks_stay_request_local(draft, monkeypatch, flag):
    evaluate = staffing.evaluate
    checks = []

    def checked(data, **kwargs):
        check = evaluate(data, **kwargs)
        if kwargs == dict(explain_findings=False, session_parts=True):
            if flag == 'incomplete_quota':
                check['quota_report']['complete'] = False
            elif flag == 'ambiguous':
                check['extra'] = (1, 2)  # JSON would turn this tuple into a list.
            else:
                check[flag] = True
            checks.append(check)
        return check

    monkeypatch.setattr(staffing, 'evaluate', checked)
    staffing.why(*draft.prepare(0))
    staffing.why(*draft.prepare(1))
    assert len(checks) == 2
    assert 'fallback' not in next(iter(staffing._WHY_SOURCE_CACHE.values()))


def test_options_tenant_and_check_stamp_must_match_and_work_is_still_charged(draft, monkeypatch):
    calls = []
    schedule = score.schedule_score

    def scored(data, *args, **kwargs):
        if '_partial' not in data:
            calls.append(data['fingerprint'])
        return schedule(data, *args, **kwargs)

    monkeypatch.setattr(score, 'schedule_score', scored)
    staffing.why(*draft.prepare(0))
    source, _, value = draft.prepare(1)
    staffing.why(source, {'scoring': {}}, value)
    draft.sql_null = True
    staffing.why(*draft.prepare(2))
    draft.actor.organisation_id = 'another-organisation'
    staffing.why(*draft.prepare(3))
    assert calls == [draft.data['fingerprint']] * 4
    assert len(staffing._WHY_SOURCE_CACHE) == 2
    source, _, _ = draft.prepare(4)
    data = source['_why_base_index']['fast']
    cost = (len(data['shifts']) + sum(len(s['participants']) for s in data['shifts'])
            + len(data['people']) * (len(data['policies']) + 1) + len(data.get('wishes') or []))
    monkeypatch.setattr(staffing, 'WHY_SCORE_WORK', cost)
    person = next(iter(data['people']))
    result = staffing.why(*draft.prepare(4, person_id=person))
    session = result['sessions'][0]
    assert session['score_status'] == 'work_limit' and 'effect' not in session['rows'][0]
