"""The staffing index is useful in both processes. Edit previews belong to the API."""
from collections import OrderedDict
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.engine.result import IteratorResult, SimpleResultMetaData

from apps.api import models as m, snapshots
from apps.api.auth import Actor
from apps.api.errors import Problem
from apps.api.services import staffing
from packages.contracts.schemas import FillOptionsInput, FillOptionsResult
from tests.clock_support import freeze_clock
from tests.rota_strategies import DEPARTMENT, ROTA, snapshot, uid


class DraftRead:
    """Record queries for a cacheable draft with no baseline, events or earlier publications."""

    def __init__(self):
        org = m.Organisation(id=uid('organisation'), revision=6, input_revision=7, availability_revision=8,
                             timezone='Etc/UTC', week_start=0, share_people_between_departments=False)
        dept = m.Department(id=DEPARTMENT, organisation_id=org.id, revision=4, catalogue_revision=5,
                            generation_defaults={})
        self.draft = m.Workspace(id=ROTA, department_id=DEPARTMENT, revision=3, content_revision=1,
                                 status='draft', starts_on=date(2026, 10, 18), ends_on=date(2026, 10, 23),
                                 rule_adjustments=[], target_overrides=[], series_selection={})
        self.rows = {m.Department: dept, m.Organisation: org, m.Workspace: self.draft}
        self.actor = Actor(uid('planner'), DEPARTMENT, org.id, 'Planner', frozenset({'coordinator'}), None, '')
        self.info = {'workspace_actor': self.actor, 'rota_organisation_id': org.id}
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), engine=self, info={},
                                    get_execution_options=dict)
        self.pool = self
        self.new, self.dirty, self.deleted = [], [], []
        self.queries = []

    def get_bind(self):
        return self.bind

    connection = get_bind

    def get_transaction(self):
        return self

    def in_nested_transaction(self):
        return False

    def get(self, cls, ident, **kwargs):
        assert self.rows[cls].id == ident
        return self.rows[cls]

    def execute(self, query):
        columns = query.selected_columns.keys()
        self.queries.append(columns)
        org, dept = self.rows[m.Organisation], self.rows[m.Department]
        rows = []
        if 'c1' in columns:
            rows = [('o', str(org.revision), str(org.input_revision), str(org.availability_revision), org.timezone),
                    ('d', dept.id, str(dept.revision), str(dept.catalogue_revision), None)]
        elif 'catalogue_revision' in columns:
            rows = [(dept.id, dept.revision, dept.catalogue_revision)]
        elif 'min' in columns:
            rows = [(None, False)]
        return IteratorResult(SimpleResultMetaData(columns), iter(rows))

    def scalar(self, query):
        return self.execute(query).scalar()

    def scalars(self, query):
        return self.execute(query).scalars()


@pytest.mark.unit
def test_queued_fill_skips_only_the_edit_base_work(monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 19, tzinfo=UTC))
    data = snapshot({'zone': 'Etc/UTC', 'first': '2026-10-18', 'people': 4, 'duties': [[0, 'day']],
                     'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': []})
    shifts = data.pop('shifts')
    data['department_ids'] = [DEPARTMENT]
    reads = []

    def inputs(db, org):
        reads.append(org.id)
        return {**data, 'organisation': {**data['organisation'], 'revision': org.revision,
                                         'input_revision': org.input_revision,
                                         'availability_revision': org.availability_revision}}

    monkeypatch.setattr(snapshots, '_snapshot_inputs', inputs)
    monkeypatch.setattr(snapshots, '_own_snapshot_shifts', lambda *args, **kwargs: shifts)
    monkeypatch.setattr(snapshots, '_PREVIEW_EDIT_BASE_CACHE', OrderedDict())
    monkeypatch.setattr(staffing, '_STAFFING_INDEX_CACHE', OrderedDict())
    value = FillOptionsInput(workspace_id=ROTA, expected_revision=3, shift_id=uid('d0'))

    def fill(db, expected_source=None):
        pages, selections = [], []
        result = staffing.fill_options(db, db.actor, value, progress=pages.append, expected_source=expected_source,
                                       snapshot_read=selections.append)
        assert pages and pages[0]['provisional_page'] and result['candidates'] and result['assignment_stamp']
        assert len(selections) == 1
        return result, pages, selections

    reference = DraftRead()
    expected = fill(reference)
    assert len(snapshots._PREVIEW_EDIT_BASE_CACHE) == 1
    stamp = snapshots.preparation_stamp(reference, reference.draft)
    reference_queries = len(reference.queries)
    assert snapshots.preview_edit_base(reference, reference.draft, stamp) is not None
    snapshots.clear_preview_edit_base_cache()
    staffing._STAFFING_INDEX_CACHE.clear()

    worker = DraftRead()
    token = expected[0]['source_fingerprint']
    assert fill(worker, token) == expected
    assert not snapshots._PREVIEW_EDIT_BASE_CACHE
    # Include the post-page worker stamp. It still needs the event-date read on this draft.
    assert snapshots.preparation_stamp(worker, worker.draft) == stamp
    assert len(worker.queries) == reference_queries - 4
    assert fill(worker, token) == expected
    with pytest.raises(Problem) as stale:
        fill(worker, 'stale')
    assert stale.value.code == 'STALE_INPUTS'
    assert reads == [uid('organisation')] * 2


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_worker_and_warm_api_fill_match_with_separate_caches(h, monkeypatch):
    from tests.test_fill_options_async import completed_options
    from tests.test_shift_update_preview_reuse import _fill_options, _make_two_shift_draft

    freeze_clock(monkeypatch)
    workspace, _, shift, _, _ = _make_two_shift_draft(h)
    monkeypatch.setattr(snapshots, '_PREVIEW_EDIT_BASE_CACHE', OrderedDict())
    monkeypatch.setattr(staffing, '_STAFFING_INDEX_CACHE', OrderedDict())
    queued = completed_options(h, workspace, shift['id'])
    assert queued['candidates'] and queued['assignment_stamp'] and not queued['provisional_page']
    assert len(staffing._STAFFING_INDEX_CACHE) == 1
    assert not snapshots._PREVIEW_EDIT_BASE_CACHE

    # The real API runs in another process. Its first read must still build an edit base.
    staffing._STAFFING_INDEX_CACHE.clear()
    # The job keeps stored JSON; the direct reply passes through its response model, which spells UTC as Z.
    expected = FillOptionsResult.model_validate(queued).model_dump(mode='json', exclude_unset=True)
    assert _fill_options(h, workspace, shift) == expected
    entry, = staffing._STAFFING_INDEX_CACHE.values()
    preview, = snapshots._PREVIEW_EDIT_BASE_CACHE.values()
    assert _fill_options(h, workspace, shift) == expected
    assert next(iter(staffing._STAFFING_INDEX_CACHE.values())) is entry
    assert next(iter(snapshots._PREVIEW_EDIT_BASE_CACHE.values())) is preview
