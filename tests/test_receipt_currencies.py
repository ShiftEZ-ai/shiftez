"""receipt_currencies: a currency hint proves only data inputs; every receipt must also carry the current toolchain.

Pure: the currency hint and authoritative fingerprints are stubbed, so ordering and malformed metadata are
exercised deterministically for feasibility receipts and generation results (including an old checkpoint).
"""
from types import SimpleNamespace

import pytest

from apps.api import snapshots
from apps.api.serialization import effective_input_fingerprint
from apps.api.settings import quota_policy_limit
from packages.domain.input_manifest import FEASIBILITY_COMPONENTS, FORMAT, digest, feasibility_digest, toolchain
from packages.domain.solver_rules import COMPILER_VERSION
# Loaded before a test replaces a name in snapshots: on a first import it would keep the stand-in for good.
import apps.api.services.jobs  # noqa: F401

HINT = {'organisation': 7, 'department': 3}
WORKSPACE = SimpleNamespace(id='w1')


def current_toolchain():
    return digest(toolchain(quota_policy_limit()))


def earlier_toolchain(component, version):
    return digest({**toolchain(quota_policy_limit()), component: version})


def path(manifest, *keys):
    for key in keys:
        manifest = manifest.get(key) if isinstance(manifest, dict) else None
    return manifest


def projected(manifest):
    """What FEASIBILITY_RECEIPT_MANIFEST reads: the raw JSON at format and each hashed component, or None."""
    return (path(manifest, 'format'), *(path(manifest, 'components', key) for key in FEASIBILITY_COMPONENTS))


# Receipts use real tokens over their components. Map them back to labels for assertions.
LABELS = {}


def labelled(result):
    return {ident: LABELS.get(value, value) for ident, value in result.items()}


def receipt(ident, fingerprint, tools, *, kind='feasibility', hint=HINT, manifest=..., token_tools=...,
            compiler=COMPILER_VERSION):
    """A generation result keeps its manifest in its own snapshot; a feasibility receipt keeps it in its baseline.

    token_tools records the fingerprint under another toolchain than the stored baseline, as damaged storage would."""
    if manifest is ...:
        manifest = {'format': FORMAT, 'components': {'content': digest(['content', ident]),
                                                     'mandatory_inputs': digest(['mandatory', ident]), 'toolchain': tools}}
        if kind == 'generation':
            manifest['components']['objective_inputs'] = digest(['objective', ident])
            manifest['token'] = digest({'format': manifest['format'], **manifest['components']})
            LABELS[manifest['token']], fingerprint = fingerprint, manifest['token']
    if kind == 'feasibility' and all(isinstance(value, (int, str)) for value in projected(manifest)):
        version, *hashes = projected(manifest)
        components = dict(zip(FEASIBILITY_COMPONENTS, hashes))
        if token_tools is not ...:
            components['toolchain'] = token_tools
        token = feasibility_digest(version, components)
        LABELS[token], fingerprint = fingerprint, token
    snapshot = {'currency_hint': hint}
    if kind == 'generation':
        # The compiler witnesses preparation independently of a missing or damaged manifest.
        snapshot.update(generation_engine='cp_sat', generation_options={}, compiler_version=compiler)
        if manifest is not None:
            snapshot['input_manifest'] = manifest
    return SimpleNamespace(id=ident, kind=kind, status='succeeded', input_fingerprint=fingerprint,
                           baseline_manifest=projected(manifest),
                           read_metadata={'input_snapshot': snapshot, 'result': None, 'input_fingerprint': fingerprint})


def baseline_manifests(jobs):
    return {job.id: job.baseline_manifest for job in jobs if job.kind == 'feasibility'}


@pytest.fixture
def currencies(monkeypatch):
    monkeypatch.setattr(snapshots, 'currency_hint', lambda db, workspace: HINT)
    builds = []
    def build(db, pending):
        builds.append([w.id for w in pending])
        return {w.id: 'authoritative' for w in pending}
    def run(*jobs):
        return labelled(snapshots.receipt_currencies(None, [WORKSPACE], {WORKSPACE.id: list(jobs)}, build,
                                                     feasibility_manifests=baseline_manifests(jobs))), builds
    return run


@pytest.mark.parametrize('kind', ['feasibility', 'generation'])
def test_current_receipt_proves_currency_without_a_rebuild(currencies, kind):
    result, builds = currencies(receipt('j1', 'recorded', current_toolchain(), kind=kind))
    assert result == {'w1': 'recorded'} and builds == []


@pytest.mark.parametrize('kind', ['feasibility', 'generation'])
@pytest.mark.parametrize('component,version', [('score', 'score-v13'), ('score', 'score-v14'), ('score', 'score-v15'),
    ('score', 'score-v16'), ('fairness', 'fairness-v12'), ('fairness', 'fairness-v13'), ('fairness', 'fairness-v14'), ('fairness', 'fairness-v15'),
    ('validator', 'manual-core-72'), ('validator', 'manual-core-73'), ('validator', 'manual-core-74'),
    ('validator', 'manual-core-150'), ('validator', 'manual-core-153'),
    ('compiler', 'cp-sat-62'), ('compiler', 'cp-sat-69'), ('compiler', 'cp-sat-154')])
def test_earlier_engine_receipt_needs_the_authoritative_fingerprint(currencies, kind, component, version):
    result, builds = currencies(receipt('j1', 'recorded', earlier_toolchain(component, version), kind=kind,
                                       compiler=version if component == 'compiler' else COMPILER_VERSION))
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


def test_old_checkpoint_generation_result_is_not_current(currencies):
    # A result resumed from a checkpoint frozen under an earlier engine keeps that engine's manifest.
    old = receipt('j1', 'checkpointed', earlier_toolchain('fairness', 'fairness-v12'), kind='generation')
    result, builds = currencies(old)
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


@pytest.mark.parametrize('stale_first', [True, False])
def test_mixed_receipts_use_the_current_one_in_either_order(currencies, stale_first):
    stale = receipt('stale', 'stale-recorded', earlier_toolchain('score', 'score-v14'))
    current = receipt('current', 'current-recorded', current_toolchain())
    result, builds = currencies(*([stale, current] if stale_first else [current, stale]))
    assert result == {'w1': 'current-recorded'} and builds == []


MALFORMED_MANIFESTS = {
    'manifest-missing': None, 'manifest-string': 'not a manifest', 'manifest-list': ['components'], 'manifest-number': 7,
    'manifest-empty': {}, 'components-missing-value': {'components': None}, 'components-list': {'components': ['toolchain']},
    'components-string': {'components': 'toolchain'}, 'components-empty': {'components': {}},
    'digest-missing': {'components': {'toolchain': None}}, 'digest-list': {'components': {'toolchain': ['x']}},
    'digest-mapping': {'components': {'toolchain': {'score': 'score-v15'}}}, 'digest-number': {'components': {'toolchain': 15}},
    'digest-invalid': {'components': {'toolchain': 'synthetic-malformed'}}, 'digest-empty': {'components': {'toolchain': ''}},
}


@pytest.mark.parametrize('kind', ['feasibility', 'generation'])
@pytest.mark.parametrize('manifest', MALFORMED_MANIFESTS.values(), ids=MALFORMED_MANIFESTS.keys())
def test_missing_or_malformed_metadata_cannot_prove_currency(currencies, manifest, kind):
    result, builds = currencies(receipt('j1', 'recorded', None, kind=kind, manifest=manifest))
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


@pytest.mark.parametrize('snapshot', [None, 'not a snapshot', ['input_manifest']], ids=['none', 'string', 'list'])
def test_malformed_input_snapshot_cannot_prove_currency(currencies, snapshot):
    job = receipt('j1', 'recorded', current_toolchain())
    job.read_metadata = {**job.read_metadata, 'input_snapshot': snapshot}
    result, builds = currencies(job)
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


@pytest.mark.parametrize('hint', [None, 'not a hint', ['organisation'], {}], ids=['missing', 'string', 'list', 'empty'])
def test_missing_or_malformed_hint_cannot_prove_currency(currencies, hint):
    result, builds = currencies(receipt('j1', 'recorded', current_toolchain(), hint=hint))
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


def test_stale_hint_with_current_toolchain_still_rebuilds(currencies):
    result, builds = currencies(receipt('j1', 'recorded', current_toolchain(), hint={**HINT, 'department': 4}))
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


@pytest.mark.parametrize('baseline,forged,expected', [
    ('stale', 'current', 'authoritative'), ('current', 'stale', 'recorded'), ('current', None, 'recorded')])
def test_feasibility_receipt_reads_only_its_baseline_manifest(currencies, baseline, forged, expected):
    tools = {'current': current_toolchain(), 'stale': earlier_toolchain('fairness', 'fairness-v12')}
    job = receipt('j1', 'recorded', tools[baseline])
    if forged:
        # A top-level manifest is not where a feasibility receipt records its engines.
        job.read_metadata['input_snapshot']['input_manifest'] = {'components': {'toolchain': tools[forged]}}
    result, builds = currencies(job)
    assert result == {'w1': expected} and builds == ([['w1']] if expected == 'authoritative' else [])


@pytest.mark.parametrize('kind', ['stale-token', 'foreign-digest'])
def test_current_baseline_digest_cannot_prove_a_receipt_recorded_under_another_engine(currencies, kind):
    """Damaged storage: the baseline toolchain reads as current, but the recorded fingerprint was not built from it.

    stale-token: only the toolchain was overwritten to the current digest; the token still carries the earlier engine.
    foreign-digest: a separate control whose consistent token was built from a digest that is no engine's."""
    if kind == 'stale-token':
        job = receipt('j1', 'recorded', current_toolchain(), token_tools=earlier_toolchain('score', 'score-v14'))
    else:
        job = receipt('j1', 'recorded', digest('foreign'))
    result, builds = currencies(job)
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


@pytest.mark.parametrize('version', [None, True, '3', 3.0], ids=['missing', 'bool', 'string', 'float'])
def test_feasibility_manifest_format_must_be_an_integer(currencies, version):
    job = receipt('j1', 'recorded', current_toolchain())
    job.baseline_manifest = (version, *job.baseline_manifest[1:])
    result, builds = currencies(job)
    assert result == {'w1': 'authoritative'} and builds == [['w1']]


def test_reader_does_not_mutate_the_receipt(currencies):
    job = receipt('j1', 'recorded', earlier_toolchain('score', 'score-v13'))
    from copy import deepcopy
    before = deepcopy(job.read_metadata)
    currencies(job)
    assert job.read_metadata == before


class Guarded:
    """A receipt that refuses any read beyond its bounded projection, so a per-receipt load fails the test."""
    def __init__(self, job):
        for name in ('id', 'kind', 'status', 'read_metadata', 'input_fingerprint'):
            object.__setattr__(self, name, getattr(job, name))

    def __getattr__(self, name):
        raise AssertionError(f'receipt_currencies read {name} from a receipt')

    def __setattr__(self, name, value):
        raise AssertionError(f'receipt_currencies wrote {name} on a receipt')


@pytest.mark.parametrize('status', ['queued', 'running', 'failed'])
def test_unprepared_generation_never_uses_the_request_token(currencies, status):
    job = receipt('request', 'request-token', None, kind='generation', manifest=None)
    job.status = status
    # Even if the request markers and launch were lost, there is no frozen input.
    job.read_metadata['input_snapshot'] = {'currency_hint': HINT}
    for row in (job, Guarded(job)):
        assert effective_input_fingerprint(row, projection=row.read_metadata) is None
        result, builds = currencies(row)
        assert result == {} and builds == []


@pytest.mark.parametrize('snapshot', [None, 'bad', [], {}])
def test_guarded_damaged_feasibility_receipt_still_rebuilds_but_current_sibling_wins(monkeypatch, snapshot):
    damaged = receipt('broken', 'old', current_toolchain())
    damaged.read_metadata = {'input_snapshot': snapshot, 'input_fingerprint': damaged.input_fingerprint}
    current = receipt('good', 'new', current_toolchain())
    builds = []

    def build(db, pending):
        builds.append([workspace.id for workspace in pending])
        return {'broken': 'rebuilt'}

    assert batch(monkeypatch, {'broken': [damaged], 'mixed': [damaged, current]}, build) == {
        'broken': 'rebuilt', 'mixed': 'new'}
    assert builds == [['broken']]


class NoDatabase:
    def __getattr__(self, name):
        raise AssertionError(f'receipt_currencies used the database for {name}')


def batch(monkeypatch, receipts, build):
    from copy import deepcopy
    hints = []
    def hint(db, workspace):
        hints.append(workspace.id)
        return {**HINT, 'department': 4} if workspace.id == 'stale-hint' else HINT
    monkeypatch.setattr(snapshots, 'currency_hint', hint)
    workspaces = [SimpleNamespace(id=ident) for ident in receipts]
    candidates = {ident: [Guarded(job) for job in jobs] for ident, jobs in receipts.items()}
    before = deepcopy({ident: [job.read_metadata for job in jobs] for ident, jobs in receipts.items()})
    result = labelled(snapshots.receipt_currencies(NoDatabase(), workspaces, candidates, build, feasibility_manifests=
                                                   baseline_manifests([job for jobs in receipts.values() for job in jobs])))
    assert {ident: [job.read_metadata for job in jobs] for ident, jobs in receipts.items()} == before
    assert hints == list(receipts)  # One compact hint per workspace, never one per receipt.
    return result


def test_mixed_workspaces_build_once_for_exactly_the_unresolved(monkeypatch):
    receipts = {
        'current': [receipt('c1', 'current-recorded', current_toolchain())],
        'stale-score': [receipt('s1', 'r', earlier_toolchain('score', 'score-v13'))],
        'stale-fairness': [receipt('f1', 'r', earlier_toolchain('fairness', 'fairness-v12'), kind='generation')],
        'stale-validator': [receipt('v1', 'r', earlier_toolchain('validator', 'manual-core-72'))],
        'missing': [receipt('m1', 'r', None, manifest=None)],
        'malformed': [receipt('x1', 'r', None, manifest={'components': {'toolchain': ['x']}})],
        'mixed': [receipt('o1', 'r', earlier_toolchain('score', 'score-v14')),
                  receipt('o2', 'mixed-recorded', current_toolchain())],
        'stale-hint': [receipt('h1', 'r', current_toolchain())],
        'no-receipt': [],
    }
    builds = []
    def build(db, pending):
        assert isinstance(db, NoDatabase)
        builds.append([w.id for w in pending])
        return {w.id: f'authoritative-{w.id}' for w in pending}
    result = batch(monkeypatch, receipts, build)
    unresolved = ['stale-score', 'stale-fairness', 'stale-validator', 'missing', 'malformed', 'stale-hint']
    assert builds == [unresolved]
    assert result == {'current': 'current-recorded', 'mixed': 'mixed-recorded',
                      **{ident: f'authoritative-{ident}' for ident in unresolved}}


def test_fully_current_workspaces_never_build(monkeypatch):
    receipts = {f'w{n}': [receipt(f'j{n}', f'recorded-{n}', current_toolchain(), kind=kind)]
                for n, kind in enumerate(['feasibility', 'generation', 'feasibility'])}
    result = batch(monkeypatch, receipts, lambda db, pending: pytest.fail('A fully current batch rebuilt'))
    assert result == {f'w{n}': f'recorded-{n}' for n in range(3)}
