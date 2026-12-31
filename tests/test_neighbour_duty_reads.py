"""#4798: naming the other rota's duty costs one read, and none when every finding lies within the checked rota."""
from contextlib import contextmanager
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import series_conflicts
from apps.api.services.series_conflicts import finding_actions
from apps.api.services.workspace_detail import reader_validation
from apps.worker.main import process_one
from . import once_a_minute

A, B = ('2026-10-04', '2026-10-11'), ('2026-10-11', '2026-10-18')
LATE = ('2026-10-10T14:00:00+02:00', '2026-10-10T22:00:00+02:00')
MORNING = ('2026-10-11T08:00:00+02:00', '2026-10-11T12:00:00+02:00')
ELSEWHERE = ('2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00')


def broken_rest(h, rotas):
    """Two people work a late and the next morning, ten of eleven hours apart: within one rota, or over the border of two."""
    people = h.seed['people'][:2]
    h.policy({'kind': 'min_rest', 'hours': 11})
    if rotas == 'one':
        w = h.workspace('One rota', A[0], B[1])
        for person in people:
            w = h.shift(w, *LATE, people=[person])['workspace']
    else:
        old = h.workspace('Rota A', *A)
        for person in people:
            old = h.shift(old, *LATE, people=[person])['workspace']
        h.publish(old)
        w = h.workspace('Rota B', *B)
    for person in people:
        w = h.shift(w, *MORNING, people=[person], seed_restricted=True)['workspace']
    return h.detail(w)['workspace']


def viewer(h):
    return Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                 'Synthetic coordinator', frozenset({'coordinator'}), None, '')


def edit(h, w):
    """What the save made of its check: the reply itself keeps a summary of it. A save is prepared before the write lock and
    repeated within it, and each of these passes names its findings."""
    made = []

    def kept(*args, **kwargs):
        made.append(finding_actions(*args, **kwargs))
        return made[-1]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(series_conflicts, 'finding_actions', kept)
        h.command('coordinator', 'shift.create', {'workspace_id': w['id'], 'assignment_type_id': h.seed['type'],
            'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]], 'start': ELSEWHERE[0], 'end': ELSEWHERE[1],
            'participants': [], 'attributes': {}}, revision=w['revision'], hydrate_validation=False)
    return {**made[-1], 'passes': len(made)}


def whole_rota(h, w):
    return h.detail(w)['workspace']['validation']


def page(h, w):
    """One day only: within one rota the late of the day before lies outside the page."""
    return {'findings': h.get('coordinator', f"/api/workspaces/{w['id']}/parts?part=validation&start=2026-10-11&end=2026-10-12")['items']}


def finished_check(h, w):
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'}, revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    return h.get('coordinator', f"/api/jobs/{job['id']}/status")['job']['delta']['validation']


def approval_reply(h, w):
    with transaction(h.app.state.engine) as db:
        return reader_validation(db, viewer(h), db.get(m.Workspace, w['id']))


def rest(validation):
    return [f for f in validation['findings'] if f['code'] == 'MIN_REST']


@contextmanager
def naming_reads(h):
    asked = []

    def count(_connection, _cursor, statement, *_):
        if ' AS duty' in statement:
            asked.append(statement)
    once_a_minute.listen(h.app.state.engine, count)
    try:
        yield asked
    finally:
        once_a_minute.remove(h.app.state.engine, count)


def test_many_findings_about_another_rota_still_cost_one_read(h):
    """A month of recurring sessions beside a published month: a double booking for each of them."""
    [found, _] = rest(broken_rest(h, 'two')['validation'])
    found['detail'].pop('other_duty')  # As stored: the whole-rota read has named it already.
    many = [{**found, 'detail': {**found['detail'], 'previous_shift_id': str(uuid.uuid4())}} for _ in range(1600)] + [found]
    with transaction(h.app.state.engine) as db, naming_reads(h) as asked:
        read = finding_actions(db, viewer(h), {'findings': many})['findings']
    assert len(asked) == 1
    assert read[-1]['detail']['other_duty']['rota'] == 'Rota A' and not any('other_duty' in row['detail'] for row in read[:-1])


def test_more_ids_than_one_read_takes_are_read_in_batches_and_all_named(h, monkeypatch):
    found = rest(broken_rest(h, 'two')['validation'])
    said = [f['detail'].pop('other_duty') for f in found]
    ids = {f['detail'][key] for f in found for key in ('previous_shift_id', 'next_shift_id')}
    monkeypatch.setattr(series_conflicts, 'NAMED_PER_READ', 1)  # Both duties of each finding in batches of their own.
    with transaction(h.app.state.engine) as db, naming_reads(h) as asked:
        read = finding_actions(db, viewer(h), {'findings': found})['findings']
    assert len(asked) == len(ids) == 4 and [f['detail']['other_duty'] for f in read] == said and all(said)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_more_ids_than_a_statement_takes_are_still_read(h):
    """Nothing limits how many rotas lie around this one."""
    [found, _] = rest(broken_rest(h, 'two')['validation'])
    said = found['detail'].pop('other_duty')
    many = [found, *({**found, 'shift_id': str(uuid.uuid4()), 'detail': {'previous_shift_id': str(uuid.uuid4())}} for _ in range(35_000)), found]
    with transaction(h.app.state.engine) as db, naming_reads(h) as asked:
        read = finding_actions(db, viewer(h), {'findings': many})['findings']
    assert len(asked) == 8 and read[0]['detail']['other_duty'] == read[-1]['detail']['other_duty'] == said


@pytest.mark.parametrize('rotas,reads', [('one', 0), ('two', 1)])
def test_every_reader_asks_for_the_other_rotas_duties_once_or_not_at_all(h, rotas, reads):
    from apps.api.serialization import clear_workspace_json_cache
    w = broken_rest(h, rotas)
    clear_workspace_json_cache()
    with naming_reads(h) as asked:
        for reader in (whole_rota, page, finished_check, approval_reply, edit):
            asked.clear()
            read = reader(h, w)
            found, passes = rest(read), read.get('passes', 1)
            assert len(found) == 2 and len(asked) == reads * passes, (reader.__name__, len(found), len(asked), passes)
            named = [f['detail'].get('other_duty') for f in found]
            assert [bool(row) for row in named] == [rotas == 'two'] * 2, reader.__name__
            assert all((row['rota'], row['starts_on'], row['ends_on']) == ('Rota A', *A) for row in named if row)


@pytest.mark.parametrize('case', ['one rota', 'two rotas', 'amendment'])
def test_a_skipped_read_never_changes_what_is_said(h, case):
    """The same findings with nothing known about the rota's own sessions, so that all of them are read."""
    w = broken_rest(h, 'one' if case == 'one rota' else 'two')
    if case == 'amendment':
        # An amendment's check reads the person's duties of other rotas too, and can put the finding on one of those.
        with transaction(h.app.state.engine) as db:
            issued = db.scalar(select(m.Publication.id))
        w = h.shift(h.workspace('Amendment', *A, base=issued), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                    people=[h.seed['people'][0]], seed_restricted=True)['workspace']
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, w['id']).validation
        known = finding_actions(db, viewer(h), stored)['findings']
        assert known == finding_actions(db, viewer(h), {'findings': stored['findings']})['findings']
    assert rest({'findings': known}) or case == 'amendment'
