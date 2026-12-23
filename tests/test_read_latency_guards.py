"""Pure guards for the bounded first-read paths (CI runs the API fixtures)."""
from collections import namedtuple
from types import SimpleNamespace
from uuid import uuid4

from apps.api import models as m, snapshots
from packages.domain import input_manifest
from packages.domain.rota_summary import cause_summary
# Loaded before a test replaces a name in snapshots: on a first import they would keep the stand-in for good.
import apps.api.services.jobs  # noqa: F401
import apps.api.services.reviews  # noqa: F401


Row = namedtuple('Row', 'id revision catalogue_revision input_revision availability_revision')


class _CurrencyDB:
    def __init__(self, department, organisation):
        self.department = department
        self.organisation = organisation
        self.gets = []
        self.revision_reads = 0
        self.revision = 1
        self.catalogue_revision = 1
        self.info = {}
        self.event_reads = 0

    def get_transaction(self):
        return self

    def scalars(self, query):
        assert query.column_descriptions[0]['entity'] is m.Event
        self.event_reads += 1
        return []

    def get(self, cls, ident):
        self.gets.append((cls, ident))
        if cls is m.Department:
            return self.department
        if cls is m.Organisation:
            return self.organisation
        raise AssertionError(cls)

    def execute(self, _query):
        # One joined column read per organisation: current department and organisation revisions.
        self.revision_reads += 1
        row = Row(self.department.id, self.revision, self.catalogue_revision, self.organisation.input_revision,
                  self.organisation.availability_revision)
        return SimpleNamespace(all=lambda: [row])


def test_cheap_fingerprints_never_infers_currency_from_a_stale_hint(monkeypatch):
    department_id, organisation_id, workspace_id = (str(uuid4()) for _ in range(3))
    department = SimpleNamespace(id=department_id, organisation_id=organisation_id)
    organisation = SimpleNamespace(id=organisation_id, input_revision=4, availability_revision=9)
    workspace = SimpleNamespace(id=workspace_id, department_id=department_id, content_revision=12, status='draft')
    token = 'a' * 64
    toolchain = input_manifest.digest(input_manifest.toolchain(snapshots.quota_policy_limit()))
    matching = {'input_manifest': {'token': token, 'dirty_hint': {
        'input_revision': 4, 'availability_revision': 9, 'content_revision': 12,
        'department_revisions': [[department_id, 1, 1]], 'baseline': [None, None],
        'draft_policy_basis': snapshots.DRAFT_POLICY_BASIS, **input_manifest.advice_cache_hint('draft')},
        'components': {'toolchain': toolchain}}}
    db = _CurrencyDB(department, organisation)

    def full_fingerprint(*_args, **_kwargs):
        raise AssertionError('a collection read never rebuilds a full fingerprint')

    monkeypatch.setattr(snapshots, 'fingerprints', full_fingerprint)
    current = {workspace_id: token}
    assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace_id: matching}) == current
    # Swap, display, access and other audited saves move the department and catalogue revisions only;
    # every scheduling input moves the input or availability revision.
    db.revision += 1
    db.catalogue_revision += 1
    assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace_id: matching}) == current
    hint = matching['input_manifest']['dirty_hint']
    version = hint.pop('quota_advice')
    assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace_id: matching}) == {}
    hint['quota_advice'] = version
    for name in ('input_revision', 'availability_revision'):
        setattr(organisation, name, getattr(organisation, name) + 1)
        assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace_id: matching}) == {}, name
        setattr(organisation, name, getattr(organisation, name) - 1)
    for rows in ([[str(uuid4()), 1, 1]], [[department_id, 1]], [department_id], None):
        stored = {**matching, 'input_manifest': {**matching['input_manifest'], 'dirty_hint': {
            **hint, 'department_revisions': rows}}}
        assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace_id: stored}) == {}, rows
    hint['content_revision'] = 11
    assert snapshots.cheap_fingerprints(db, [workspace], checks={workspace_id: matching}) == {}


def test_old_generation_receipt_must_recheck_advice_even_when_revisions_match(monkeypatch):
    draft = SimpleNamespace(id=str(uuid4()), status='draft')
    revision = {'input_revision': 1}
    monkeypatch.setattr(snapshots, 'currency_hint', lambda db, workspace: revision)
    tools = snapshots.current_toolchain_digest()
    manifest = {'components': {'toolchain': tools}}
    snapshot = {'currency_hint': revision, 'input_manifest': manifest}
    job = SimpleNamespace(id='j1', kind='generation', status='succeeded', input_fingerprint='recorded',
                          read_metadata={'input_snapshot': snapshot})

    def read(*, feasibility_manifests=None):
        return snapshots.receipt_currencies(None, [draft], {draft.id: [job]},
                                            lambda db, pending: {w.id: 'rebuilt' for w in pending},
                                            feasibility_manifests=feasibility_manifests)

    assert read() == {draft.id: 'rebuilt'}
    manifest['dirty_hint'] = input_manifest.advice_cache_hint(draft.status)
    assert read() == {draft.id: 'recorded'}
    manifest.pop('dirty_hint')
    job.kind = 'feasibility'
    components = {'content': 'c', 'mandatory_inputs': 'm', 'toolchain': tools}
    token = input_manifest.feasibility_digest(input_manifest.FORMAT, components)
    job.input_fingerprint = token
    projected = (input_manifest.FORMAT, *(components[key] for key in input_manifest.FEASIBILITY_COMPONENTS))
    assert read(feasibility_manifests={job.id: projected}) == {draft.id: token}


def test_cheap_fingerprints_reuses_shared_currency_rows():
    department_id, organisation_id = (str(uuid4()) for _ in range(2))
    department = SimpleNamespace(id=department_id, organisation_id=organisation_id)
    organisation = SimpleNamespace(id=organisation_id, input_revision=4, availability_revision=9)
    workspaces = [SimpleNamespace(id=str(uuid4()), department_id=department_id, content_revision=12)
                  for _ in range(3)]
    toolchain = input_manifest.digest(input_manifest.toolchain(snapshots.quota_policy_limit()))
    checks = {workspace.id: {'input_manifest': {'token': 'a' * 64, 'dirty_hint': {
        'input_revision': 4, 'availability_revision': 9, 'content_revision': 12,
        'department_revisions': [[department_id, 1, 1]], 'baseline': [None, None]},
        'components': {'toolchain': toolchain}}} for workspace in workspaces}
    db = _CurrencyDB(department, organisation)
    assert set(snapshots.cheap_fingerprints(db, workspaces, checks=checks)) == {w.id for w in workspaces}
    assert db.gets == [(m.Department, department_id)] and db.revision_reads == 1
    assert db.event_reads == 1


def test_review_fingerprint_cannot_renew_an_obsolete_published_change_check():
    from apps.api.services.published_changes import PUBLISHED_CHECK_VERSION

    from apps.api.services.rota_summary import amendment_contract

    reviewed = SimpleNamespace(id=str(uuid4()), base_publication_id=str(uuid4()))
    token = 'a' * 64
    scope = SimpleNamespace(id=reviewed.id, base_id=reviewed.base_publication_id, effective_until=None,
                            input_revision=3, availability_revision=4)
    check = {'checked': True, 'validation': {'scope': 'published_changes'}, 'fingerprint': token,
             'published_check_version': PUBLISHED_CHECK_VERSION,
             'amendment': {'base': scope.base_id, 'until': None, 'input': 3, 'availability': 4,
                           'contract': amendment_contract(), 'token': token, 'covered': []}}

    def fresh():
        reads = iter([SimpleNamespace(all=lambda: [scope]), []])
        db = SimpleNamespace(execute=lambda query: next(reads))
        return snapshots.collection_fresh_checks(db, [reviewed], {reviewed.id: check},
                                                review_inputs={reviewed.id: token})

    assert fresh() == {reviewed.id}
    check['published_check_version'] -= 1
    assert fresh() == set()


def test_cause_summary_keeps_the_small_projection_free_of_session_rows():
    shift_id = str(uuid4())
    finding = {'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': shift_id,
               'start': '2026-11-01T08:00:00+00:00', 'end': '2026-11-01T09:00:00+00:00',
               'cause': {'code': 'capacity_short', 'required': 1, 'eligible_people': 0},
               'fix_hints': []}
    result = cause_summary({'fingerprint': 'b' * 64, 'findings': [finding],
                            'coverage': [], 'error_count': 1, 'warning_count': 0}, [])
    assert set(result) == {'observations', 'repair_tasks', 'cause_groups'}
    assert result['repair_tasks'] and result['cause_groups']
    assert all('sessions' not in row for row in result['observations'])
