"""Round trips through the coordinator routes with synthetic published duties."""
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import continuity
from packages.contracts import schemas as s
from packages.domain.schedule_export import SHEET, XLSX_MEDIA

from .test_continuity_workbook import cells
from .test_schedule_export import events, published_source
from .test_score_check_parser import workbook
from .unit_seed import SqliteScenarioPool, fast_lifecycle, fast_publish, fast_shift, fast_workspace, restore_scenario


@pytest.fixture(scope='module')
def pool(tmp_path_factory, database_template):
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('continuity'), *database_template)
    try:
        yield pool
    finally:
        pool.close()


def issue(h):
    with transaction(h.app.state.engine, write=True) as db:
        for pid, name in zip(h.seed['people'], ['First', 'Second', 'Third'], strict=True):
            person = db.get(m.Person, pid)
            person.display_name = name
            person.work_phone = 'Private contact'
            person.short_code = name[:2]
    w = fast_shift(h, fast_workspace(h, 'Published example'))['workspace']
    w = fast_shift(h, w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                   people=[h.seed['people'][1]])['workspace']
    published = fast_publish(h, w)['publication_id']
    source = published_source(h, published)
    return source, h.get('coordinator', '/api/publications/' + published)['snapshot']['shifts']


@pytest.fixture
def issued(pool):
    h = pool.prepare_test()
    source, shifts = restore_scenario(h, 'published', issue)
    return h, source, shifts


def download(h, source):
    response = h.client('coordinator').post(s.CONTINUITY_DOWNLOAD_PATH, json=source)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == XLSX_MEDIA
    assert response.headers['cache-control'] == 'private, no-store'
    assert 'attachment;' in response.headers['content-disposition']
    return response.content


def edited(content, **updates):
    return workbook({SHEET: {**cells(content), **updates}})


def preview(h, data):
    response = h.client('coordinator').post(s.CONTINUITY_PREVIEW_PATH, files={'file': ('input.xlsx', data)})
    assert response.status_code == 200, response.text
    assert 'no-store' in response.headers['cache-control']
    assert 'Private contact' not in response.text
    assert not any(pid in response.text for pid in h.seed['people'])
    return response.json()


def test_review_is_scoped_audited_and_read_only(issued):
    h, source, shifts = issued
    content = download(h, source)
    audit, = events(h)
    assert audit.target_id == source['id'] and audit.detail['row_count'] == 2
    assert 'First' not in str(audit.detail)
    values = cells(content)
    assert values['G2'] == 'First' and values['G3'] == 'Second'
    assert 'Private contact' not in str(values)
    blank = preview(h, content)
    assert blank['unchanged'] == 2 and blank['source'] == blank['target'] == source
    assert blank['changed'] == blank['recorded'] == blank['held'] == blank['issues'] == []
    changes = edited(content, H2='Th', I2='Replace', I3='Absent')
    result = preview(h, changes)
    assert result['unchanged'] == 0 and result['stage_blocker'] is None
    assert result['fingerprint'] != blank['fingerprint']
    assert result == preview(h, changes)
    assert result['held'] == result['issues'] == []
    cover, absent = result['changed']
    assert (cover['before'], cover['after'], cover['required_decision']) == ('First', 'Third', 'absence_or_not_absent')
    assert (absent['before'], absent['after'], absent['required_decision']) == ('Second', None, 'absence_category')
    assert cover['duty'] == values['C2'] and cover['location'] == values['D2'] and cover['services'] == values['E2']
    start = datetime.fromisoformat(cover['start'])
    assert start == datetime.fromisoformat(shifts[0]['start'])
    assert start.astimezone(ZoneInfo(result['timezone'])).date().isoformat() == cover['date']
    assert len(events(h)) == 1
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.PublicationChangeList.id))
        assert db.get(m.Publication, source['id']).snapshot['shifts'][0]['participants'][0]['person_id'] == h.seed['people'][0]
        assert not db.scalar(select(m.Workspace.id).where(m.Workspace.base_publication_id == source['id']))


def test_only_coordinator_with_csrf_can_download_or_preview_a_pinned_version(issued):
    h, source, _ = issued
    files = {'file': ('input.xlsx', download(h, source))}
    client = h.client('coordinator')
    for path, args in [(s.CONTINUITY_DOWNLOAD_PATH, {'json': source}), (s.CONTINUITY_PREVIEW_PATH, {'files': files})]:
        for role in ('approver', 'staff', 'auditor'):
            assert h.client(role).post(path, **args).status_code == 403
        assert client.post(path, **args, headers={'x-csrf-token': ''}).status_code == 403
        assert client.post(path + '?department_id=elsewhere', **args).status_code == 422
    for key, value in [('sequence', source['sequence'] + 1), ('current', False), ('in_force_until', '2026-10-06')]:
        reply = client.post(s.CONTINUITY_DOWNLOAD_PATH, json={**source, key: value})
        assert reply.status_code == 409 and reply.json()['error']['code'] == 'STALE_REVISION'
    assert len(events(h)) == 1


def test_wrong_scope_unknown_person_and_changed_cells_never_supply_ids_or_error_text(issued):
    h, source, _ = issued
    content = download(h, source)
    client = h.client('coordinator')
    secret = 'Sensitive filename and cell value'
    response = preview(h, edited(content, G2=secret, I2='Absent', H3=h.seed['people'][2], I3='Extra'))
    assert not response['changed'] and secret not in str(response)
    assert [(issue['row'], issue['code']) for issue in response['issues']] == [(2, 'changed_source'), (3, 'unknown_person')]
    foreign = m.uid()
    assert client.post(s.CONTINUITY_DOWNLOAD_PATH, json={**source, 'id': foreign}).status_code == 404
    for key, value, status in [('id', foreign, 404), ('sequence', str(source['sequence'] + 1), 409)]:
        header = cells(content)['J1'].replace(f"/ {source[key]}", f"/ {value}")
        bad = edited(content, J1=header, I2='Absent')
        reply = client.post(s.CONTINUITY_PREVIEW_PATH, files={'file': (secret, bad)})
        assert reply.status_code == status and secret not in reply.text
    for files in [[('file', (secret, content)), ('file', (secret, content))], {'file': (secret, secret.encode())},
                  {'other': (secret, content)}, {'file': (secret, b'')}]:
        refused = client.post(s.CONTINUITY_PREVIEW_PATH, files=files)
        assert refused.status_code == 422 and refused.json()['error']['code'] and secret not in refused.text
    assert client.post(s.CONTINUITY_PREVIEW_PATH, json={}).status_code == 415
    assert client.post(s.CONTINUITY_PREVIEW_PATH, files={'file': ('input.xlsx', content)},
                       headers={'content-length': str(s.SCORE_CHECK_LIMITS['file_bytes'] * 2)}).status_code == 413


def test_preview_rechecks_clock_and_safety_revisions(issued, monkeypatch):
    h, source, shifts = issued
    data = edited(download(h, source), I2='Absent')
    start = datetime.fromisoformat(shifts[0]['start']).astimezone(UTC)
    real = continuity.review

    def at(now):
        def review(db, actor, prepared, **kwargs):
            return real(db, actor, prepared, now=now)
        monkeypatch.setattr(continuity, 'review', review)
        return preview(h, data)

    early = at(start - timedelta(minutes=2))
    assert early == at(start - timedelta(minutes=1))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    later = at(start - timedelta(seconds=1))
    assert later['fingerprint'] != early['fingerprint']
    active, ended = at(start), at(datetime.fromisoformat(shifts[0]['end']))
    assert active['held'][0]['status'] == 'hold' and ended['held'][0]['status'] == 'correction'
    assert not active['changed'] and not ended['changed']
    assert len({value['fingerprint'] for value in (later, active, ended)}) == 3


def test_uploaded_absence_remains_recorded_through_intermediate_publications(issued):
    h, source, shifts = issued
    data = edited(download(h, source), I2='Absent')
    publication = source['id']
    for index in range(2):
        shift = shifts[index]
        changed = h.command('coordinator', 'publication.change', {
            'kind': 'absence', 'shift_id': shift['id'], 'assignment_id': shift['participants'][0]['id'],
            'reason': 'Synthetic private absence detail'}, target=publication, hydrate_validation=False)
        pending = preview(h, data)
        assert pending['stage_blocker'] == 'unsent_changes' and not pending['changed']
        assert 'private absence detail' not in str(pending)
        if not index:
            assert pending['held'][0]['code'] == 'already_pending'
        sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review this published change'},
                         target=publication, revision=changed['workspace']['revision'], hydrate_validation=False)
        assert preview(h, data)['stage_blocker'] == 'pending_review'
        approved = h.command('approver', 'workspace.approve', {
            'reason': 'Independent review of the uncovered place',
            'decisions': [{'item_id': item['id'], 'kind': item['kind'], 'accept': True,
                           'evidence_hash': item['source']['evidence_hash']} for item in sent['review_items']]},
            sent['workspace']['id'], sent['workspace']['revision'], hydrate_validation=False)
        publication = fast_lifecycle(h, approved['workspace'], 'publish')['publication_id']
        shifts = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    final = preview(h, data)
    assert final['source'] == {**source, 'current': False} and final['target']['id'] == publication
    assert final['stage_blocker'] is None and not final['changed']
    assert final['recorded'][0]['code'] == 'already_recorded'
    assert h.client('coordinator').post(s.CONTINUITY_DOWNLOAD_PATH, json=source).status_code == 409
