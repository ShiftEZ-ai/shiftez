"""Writers without definition history either invalidate catalogues or have an absolute expiry."""
from types import SimpleNamespace

from sqlalchemy import func, select, update

from apps.api import main, models as m
from apps.api.db import transaction
from tests.test_announcement_receipts import notice


def revisions_and_history(h):
    with transaction(h.app.state.engine) as db:
        stamp = db.execute(select(m.Department.catalogue_revision, m.Organisation.input_revision,
            m.Organisation.revision).join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
            .where(m.Department.id == h.seed['department_id'])).one()
        history = db.scalar(select(func.count()).select_from(m.DefinitionHistory).where(
            m.DefinitionHistory.department_id == h.seed['department_id']))
        return tuple(stamp), history


def test_closure_without_definition_history_refreshes_a_warm_catalogue(h):
    before = h.get('coordinator', '/api/catalogues?include=closures')
    stamp, history = revisions_and_history(h)
    created = h.command('coordinator', 'closure.create', {
        'location_id': h.seed['locations'][0], 'start': '2026-10-04T08:00:00+02:00',
        'end': '2026-10-04T12:00:00+02:00', 'reason': 'Synthetic maintenance closure'})['record']
    changed_stamp, changed_history = revisions_and_history(h)
    assert changed_history == history and changed_stamp[0] == stamp[0]
    assert changed_stamp[1] > stamp[1]

    after = h.get('coordinator', '/api/catalogues?include=closures&known=' + before['_versions']['closures'])
    assert after['_versions']['closures'] != before['_versions']['closures']
    assert next(row for row in after['closures'] if row['id'] == created['id'])['reason'] == created['reason']


def test_a_reminder_without_a_revision_or_history_shows_at_the_next_read(h):
    row = notice(h, {'roles': ['staff']})
    path = '/api/catalogues?include=department_content'
    before = h.get('coordinator', path)
    initial = next(item for item in before['department_content'] if item['id'] == row['id'])
    assert initial['last_reminded_at'] is None
    stamp, history = revisions_and_history(h)

    reminded = h.command('coordinator', 'department_content.remind', {'reason': 'Synthetic follow up'},
                         row['id'], row['revision'])
    assert reminded['reminded'] > 0 and reminded['record']['last_reminded_at'] is not None
    assert revisions_and_history(h) == (stamp, history)

    after = h.get('coordinator', path + '&known=' + before['_versions']['department_content'])
    current = next(item for item in after['department_content'] if item['id'] == row['id'])
    assert current['last_reminded_at'] == reminded['record']['last_reminded_at']
    # One reminder sends the list once: the next read finds nothing new.
    repeat = h.get('coordinator', path + '&known=' + after['_versions']['department_content'])
    assert repeat == {'_versions': after['_versions']}


def test_a_change_outside_the_application_shows_after_120_seconds_despite_cache_hits(h, monkeypatch):
    """No command leaves a list behind its stamp. A row changed directly in the database does: the age limit covers it."""
    clock = SimpleNamespace(seconds=1000)
    monkeypatch.setattr(main, 'time', SimpleNamespace(monotonic=lambda: clock.seconds))
    path = '/api/catalogues?include=locations'
    before = h.get('coordinator', path)
    stamp, history = revisions_and_history(h)
    location = h.seed['locations'][0]
    with h.app.state.engine.begin() as connection:
        connection.execute(update(m.Location.__table__).where(m.Location.__table__.c.id == location)
                           .values(name='Synthetic repaired name'))
    assert revisions_and_history(h) == (stamp, history)

    # A hit never extends the limit.
    for elapsed in (60, 119):
        clock.seconds = 1000 + elapsed
        assert h.get('coordinator', path + '&known=' + before['_versions']['locations']) == {
            '_versions': before['_versions']}

    clock.seconds = 1120
    after = h.get('coordinator', path + '&known=' + before['_versions']['locations'])
    assert next(row for row in after['locations'] if row['id'] == location)['name'] == 'Synthetic repaired name'
    assert after['_versions']['locations'] != before['_versions']['locations']
