"""Recover a worker-issued workbook against a newer published rota, through the normal review process."""
import json
from xml.etree import ElementTree as ET

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import continuity
from apps.worker import emergency_delivery
from packages.contracts import schemas as s

from .governance_support import identity, second_department
from .test_continuity_api import issue, preview
from .test_continuity_stage import KIND, stage
from .test_continuity_workbook import parts, xml_part
from .test_emergency_delivery import enroll
from .test_published_changes import change
from .test_reason_stays_with_its_person import send
from .test_score_check_parser import zip_parts
from .unit_seed import fast_lifecycle


def edit_copy(data, **updates):
    """Change only the input cells, retaining the worker's workbook, references, styles and protection."""
    files = parts(data)
    path = 'xl/worksheets/sheet1.xml'
    sheet = xml_part(data, path)
    for address, value in updates.items():
        sheet.find(f'.//{{*}}c[@r="{address}"]/{{*}}is/{{*}}t').text = value
    files[path] = ET.tostring(sheet)
    return zip_parts(files)


def effective(h, publication, *people):
    window = h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    assert [s['id'] for s in window['sources'] if s['kind'] == 'published'] == [publication]
    duties = sorted(window['shifts'], key=lambda row: row['start'])
    assert [[p['person_id'] for p in duty['participants']] for duty in duties] == [[pid] for pid in people]


def test_emergency_workbook_recovers_only_safe_cover_after_an_intervening_publication(h, tmp_path, monkeypatch):
    first, second, third = h.seed['people']
    editor = h.seed['identities']['coordinator']
    h.command('admin', 'role.grant', {'identity_id': editor, 'role': 'approver', 'starts_on': '2020-01-01',
                                      'reason': 'Test independent review of workbook edits'})
    identity(h, 'elsewhere', ['coordinator'], department=second_department(h))
    rest = h.policy({'kind': 'min_rest', 'hours': 24})
    source, shifts = issue(h)
    directory = tmp_path / 'independent'
    destination = enroll(h, directory)
    monkeypatch.setenv('ROTA_EMERGENCY_DIRECTORIES', json.dumps([destination.model_dump()]))
    emergency_delivery.tick(h.app.state.engine, emergency_delivery.configured())

    def unavailable(*args, **kwargs):
        pytest.fail('Offline retrieval or editing required a live portal')

    with monkeypatch.context() as outage:
        outage.setattr(h, 'client', unavailable)
        outage.setattr(h.app.state.engine, 'connect', unavailable)
        outage.setattr(continuity, 'build_published_workbook', unavailable)
        delivered, = directory.glob('rota_*.xlsx')
        working = tmp_path / 'working.xlsx'
        working.write_bytes(edit_copy(delivered.read_bytes(), H2='Second', I2='Replace', I3='Absent'))

    # The portal has since reassigned the second duty, without recording anyone absent.
    portal = change(h, source['id'], shifts[1], person_id=third, absence_reason='')
    sent = send(h, source['id'], portal)
    approved = fast_lifecycle(h, sent['workspace'], 'approve', 'approver')
    current = fast_lifecycle(h, approved['workspace'], 'publish')['publication_id']
    effective(h, current, first, third)

    data = working.read_bytes()
    review = preview(h, data)
    assert review['source'] == {**source, 'current': False} and review['target']['id'] == current
    assert [(r['row'], r['after']) for r in review['changed']] == [(2, 'Second')]
    assert [(r['row'], r['code']) for r in review['held']] == [(3, 'person_left')]
    selection = [{'row': 2, 'decision': 'sick'}]
    # Trying Third as alternative cover would now leave only 21 hours' rest.
    unsafe = edit_copy(data, H2='Third')
    error = stage(h, unsafe, preview(h, unsafe), selection, status=422)
    assert error['code'] == 'VALIDATION_FAILED'
    assert any(f['code'] == 'MIN_REST' and f['rule_id'] == rest['id'] for f in error['details']['findings'])
    assert not h.get('coordinator', f'/api/publications/{current}/pending-changes')['workspace']

    refused = h.client('elsewhere').post(s.CONTINUITY_PREVIEW_PATH, files={'file': ('working.xlsx', data)})
    assert refused.status_code == 404 and source['id'] not in refused.text
    assert stage(h, data, review, selection, role='elsewhere', status=404)['code'] == 'NOT_FOUND'

    # The same bytes reviewed on return can still be staged after the refusals.
    draft = stage(h, data, review, selection)
    assert draft['publication_id'] == current and draft['staged_rows'] == [2] and draft['held_rows'] == [3]
    cover, = draft['changes']
    assert (cover['status'], cover['person_id'], cover['records_absence']) == ('draft', second, True)
    sent = send(h, current, draft)
    assert [(c['id'], c['status']) for c in sent['changes']] == [(cover['id'], 'submitted')]
    assert fast_lifecycle(h, sent['workspace'], 'approve', status=403)['error']['code'] == 'SELF_APPROVAL'
    approved = fast_lifecycle(h, sent['workspace'], 'approve', 'approver')
    effective(h, current, first, third)
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.Availability.id).filter_by(kind='actual_absence'))
    final = fast_lifecycle(h, approved['workspace'], 'publish')['publication_id']

    replay = preview(h, working.read_bytes())
    assert replay['target']['id'] == final and replay['changed'] == replay['issues'] == []
    assert [(r['row'], r['code']) for r in replay['recorded']] == [(2, 'already_recorded')]
    assert [(r['row'], r['code']) for r in replay['held']] == [(3, 'person_left')]
    assert stage(h, data, replay, selection, status=422)['code'] == 'CONTINUITY_SELECTION'
    assert not h.get('coordinator', f'/api/publications/{final}/pending-changes')['workspace']
    effective(h, final, second, third)
    with transaction(h.app.state.engine) as db:
        absence, = db.scalars(select(m.Availability).filter_by(kind='actual_absence'))
        assert (absence.person_id, absence.private_reason) == (first, 'sick')
        exported, staged = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action.in_(['schedule.export', KIND])).order_by(m.AuditEvent.seq))
        assert (exported.target_id, exported.actor_id) == (source['id'], destination.coordinator_id)
        assert (staged.target_id, staged.actor_id, staged.detail['receipt_id']) == (current, editor, draft['receipt_id'])
