"""A published rota that nobody changes is read by the supervision it was issued with, whatever its duty type asks for since (#4952)."""
import copy
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_cover_alerts, restore_check
from apps.api.snapshots import domain_snapshot
from apps.worker.main import process_one
from packages.domain.validation import evaluate

SUPERVISION = ('SUPERVISION_GAP', 'SUPERVISION_PAIRING')


class Issued:
    """A trainee under a supervisor, published for the day after tomorrow."""

    def __init__(self, h):
        self.h = h
        self.supervisor, self.second, self.trainee = h.seed['people']
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Membership).where(m.Membership.person_id == self.trainee)):
                row.category_id = h.seed['trainee_category']
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        self.definition = {'requirements': [{'minimum': 1}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': True}}
        self.duty = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01', 'definition': self.definition})['record']
        today = m.now().date()
        start, end = (f'{(today + timedelta(days=2)).isoformat()}T{hour}:00:00+02:00' for hour in ('08', '12'))
        rota = h.workspace('Supervised rota', today.isoformat(), (today + timedelta(days=14)).isoformat())
        self.workspace = h.publish(h.shift(rota, start, end, typ=self.duty['id'], people=[
            {'person_id': self.supervisor, 'start': start, 'end': end, 'participation': 'supervisor'},
            {'person_id': self.trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': self.supervisor}])['workspace'])
        self.publication = self.workspace['publication_id']

    def publish_an_amendment(self):
        amendment = self.h.workspace('Amendment', *(self.workspace['workspace'][key] for key in ('starts_on', 'ends_on')), base=self.publication)
        self.publication = self.h.publish(amendment)['publication_id']

    def ask_for_another_skill(self):
        skill = self.h.configure('capabilities', {'name': 'Another skill', 'starts_on': '2020-01-01'})['record']['id']
        definition = copy.deepcopy(self.definition)
        definition['supervision']['capability_id'] = skill
        self.h.configure('assignment_types', {'name': self.duty['name'], 'starts_on': '2020-01-01', 'definition': definition},
                         self.duty['id'], self.duty['revision'])

    def stored(self, read):
        with transaction(self.h.app.state.engine) as db:
            publication = db.get(m.Publication, self.publication)
            return read(db, db.get(m.Workspace, publication.workspace_id), publication)

    def post(self, role, path, value):
        reply = self.h.client(role).post(path, json=value)
        assert reply.status_code == 200, reply.text
        return reply.json()


def coverage(rota):
    return rota.h.get('coordinator', f'/api/publications/{rota.publication}/coverage')['evaluation']


def cover_alert(rota):
    return rota.stored(lambda db, workspace, publication: sorted(published_cover_alerts.short_duties(
        db, workspace, db.scalars(select(m.Shift).where(m.Shift.workspace_id == workspace.id)).all())))


def restoring_it(rota):
    return rota.stored(lambda db, workspace, publication: restore_check.own_findings(db, workspace, publication)[:3])


def beside_a_restored_rota(rota):
    return rota.stored(lambda db, workspace, publication: evaluate(domain_snapshot(db, workspace, operational=True, current_safety=True)))


def catalogue_preview(rota):
    place = rota.h.get('admin', '/api/catalogues')['locations'][0]
    fields = {'name': 'Another name', 'starts_on': place['starts_on'], 'location_type_id': place['location_type_id'], 'capacity': 1}
    return rota.post('admin', '/api/catalogue/preview', {'kind': 'catalogue.update', 'target_id': place['id'],
        'expected_revision': place['revision'], 'payload': {'catalogue': 'locations', 'value': fields, 'reason': 'Synthetic change'}})


def bulk_preview(rota):
    place = rota.h.get('admin', '/api/catalogues')['locations'][0]
    return rota.post('admin', '/api/commands/preview', {'kind': 'bulk.apply', 'payload': {
        'item_kind': 'catalogue.update', 'common': {'catalogue': 'locations'}, 'reason': 'Synthetic change', 'items': [
            {'target_id': place['id'], 'expected_revision': place['revision'], 'changes': [{'field': 'capacity', 'value': 1}]}]}})


def eligibility_impact(rota):
    target = rota.stored(lambda db, workspace, publication: db.scalar(select(m.Eligibility.id).where(
        m.Eligibility.person_id == rota.second, m.Eligibility.service_id == rota.h.seed['services'][0])))
    return rota.post('credentialer', f'/api/eligibilities/{target}/published-impact', {
        'ends_on': (m.now().date() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic end'})


def rule_check(rota):
    policy = rota.h.command('coordinator', 'policy.create', {'name': 'Synthetic limit', 'owner': 'Test owner', 'source': 'Synthetic',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'max_hours', 'hours': 1}, 'severity': 'mandatory'}})['record']
    issued = rota.stored(lambda db, workspace, publication: {'id': workspace.id, 'revision': workspace.revision})
    job = rota.h.command('approver', 'job.create', {'workspace_id': issued['id'], 'kind': 'feasibility', 'check_seconds': 10,
        'rule_changes': [{'policy_id': policy['id'], 'expected_revision': policy['revision']}]}, revision=issued['revision'])['job']
    assert process_one(rota.h.app.state.engine)
    checked = rota.stored(lambda db, workspace, publication: db.get(m.Job, job['id']))
    assert checked.status == 'succeeded', checked.error
    return checked.result


READERS = [coverage, cover_alert, restoring_it, beside_a_restored_rota, catalogue_preview, bulk_preview, eligibility_impact, rule_check]


def neutral(value):
    """The answer without what names a revision, a time or a record: a reader may say that the duty type was edited."""
    if isinstance(value, dict):
        return {key: neutral(row) for key, row in value.items()}
    if isinstance(value, (list, tuple)):
        return [neutral(row) for row in value if not (isinstance(row, dict) and row.get('code') == 'TYPE_VERSION_CHANGED')]
    return value


def problems(value):
    """Every mandatory problem and every count of them, wherever the answer holds one."""
    if isinstance(value, dict):
        own = [(value.get('code'), value.get('severity'))] if value.get('severity') == 'error' else []
        own += [(key, value[key]) for key in ('error_count', 'valid') if key in value]
        return own + [row for key in sorted(value) for row in problems(value[key])]
    return [row for item in value for row in problems(item)] if isinstance(value, (list, tuple)) else []


@pytest.mark.parametrize('reader', READERS, ids=lambda reader: reader.__name__)
def test_an_edited_duty_type_changes_no_answer_about_the_published_rota(h, reader):
    rota = Issued(h)
    rota.ask_for_another_skill()
    answer = neutral(reader(rota))
    assert not any(code in str(answer) for code in SUPERVISION)
    if reader is cover_alert:
        assert answer == []
    if reader is rule_check:
        assert {code for code, _ in problems(answer)} <= {'MAX_HOURS', 'error_count', 'valid'}
    elif reader is not eligibility_impact:
        assert not [row for row in problems(answer) if row not in (('error_count', 0), ('valid', True))]


def test_a_rota_that_was_published_as_an_amendment_answers_like_any_other(h):
    rota = Issued(h)
    rota.publish_an_amendment()
    rota.ask_for_another_skill()
    for reader in (coverage, restoring_it, beside_a_restored_rota):
        answer = neutral(reader(rota))
        assert not any(code in str(answer) for code in SUPERVISION) and not [row for row in problems(answer) if row not in (('error_count', 0), ('valid', True))]
