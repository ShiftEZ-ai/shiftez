"""Refresh one in-force workbook per worker pass, using current coordinator authority."""

from collections import deque
from dataclasses import dataclass
from datetime import timedelta
import logging
import os
import time
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import load_only

from apps.api import auth, models as m
from apps.api.db import DatabaseWriteDeferred, organisation_engine, transaction
from apps.api.errors import Problem
from apps.api.schema import require_current_schema
from apps.api.services import schedule, schedule_export
from apps.api.services.access import require_sign_in
from apps.api.services.people import active_people_on
from . import emergency_directory as store

log = logging.getLogger(__name__)


def _authorise(db, row):
    now = m.now()
    organisation = db.get(m.Organisation, row.organisation_id)
    department = db.get(m.Department, row.department_id)
    identity = db.scalar(select(m.Identity).outerjoin(m.Account, m.Account.identity_id == m.Identity.id).where(
        m.Identity.id == row.coordinator_id, m.Identity.disabled.is_(False),
        or_(m.Account.id.is_(None), m.Account.accepted_at.is_not(None)),
    ).options(load_only(m.Identity.id, m.Identity.issuer, m.Identity.person_id, m.Identity.display_name)))
    if (not organisation or organisation.paused_at or not department
            or department.organisation_id != row.organisation_id or not identity):
        raise Problem(403, 'INACTIVE_ENROLLMENT', 'Inactive enrollment')
    require_sign_in(identity)
    local = now.astimezone(ZoneInfo(organisation.timezone))
    if identity.person_id and not db.scalar(select(m.Person.id).where(
            m.Person.id == identity.person_id, m.Person.organisation_id == organisation.id, active_people_on(local.date()))):
        raise Problem(403, 'INACTIVE_PERSON', 'Inactive person')
    actor = auth.build_agent_actor(db, identity, department, now, grant_id=None)
    auth.require_permission(actor, 'planning.draft')
    return actor, local


def _sources(db, row, local):
    from apps.api.services.continuity import version

    publications = schedule.running_publications(
        db, row.department_id, local, local.date() + timedelta(days=row.days),
        zone=local.tzinfo, light=True, include_archived=False)
    result = {}
    for publication in publications:
        source = version(publication)
        result[store.version_key(publication.starts_on, source)] = source
    return result


@dataclass
class Delivery:
    row: store.Destination
    due: float = 0
    after: str = ''

    def refresh(self, engine):
        row = self.row
        fields = {'organisation_id': row.organisation_id, 'department_id': row.department_id,
                  'stage': 'directory'}
        try:
            with store.locked(row) as directory:
                now = m.now()
                copies, invalid = store.inventory(directory, row, now)
                if invalid:
                    log.error('emergency_delivery_failed', extra={
                        **fields, 'stage': 'inventory', 'error_code': 'INVALID_COPY', 'invalid_count': invalid})
                bound = organisation_engine(engine, row.organisation_id)
                try:
                    self._refresh(bound, directory, copies, invalid, now, fields)
                except Problem as exc:
                    if fields['stage'] == 'authority' and (exc.status == 403 or exc.code == 'AUTOMATION_IDENTITY'):
                        intact, _ = store.inventory(directory, row, now)
                        store.retire(directory, intact)
                    raise
        except DatabaseWriteDeferred:
            log.info('emergency_delivery_deferred', extra=fields)
        except Exception as exc:
            # An unavailable share or a refused export must not stop other work or disclose an exception message.
            code = exc.code if isinstance(exc, Problem) else type(exc).__name__
            log.error('emergency_delivery_failed', extra={**fields, 'error_code': code})

    def _refresh(self, bound, directory, copies, invalid, now, fields):
        from apps.api.services.continuity import build_published_workbook

        row = self.row
        with transaction(bound, snapshot=True) as db:
            fields['stage'] = 'authority'
            actor, local = _authorise(db, row)
            fields['stage'] = 'publication'
            sources = _sources(db, row, local)
            latest = {copy.version: copy for copy in sorted(copies, key=lambda item: item.issued)
                      if copy.version in sources}
            pending = [key for key in sources if key not in latest
                       or now - latest[key].issued >= timedelta(minutes=row.refresh_minutes)]
            fields.update(in_force=len(sources), pending=len(pending),
                          oldest_issued_at=min((copy.issued for copy in latest.values()), default=None))
            # Never offer a known superseded version if its successor cannot be rendered.
            fields['stage'] = 'retention'
            store.retire(directory, [copy for copy in copies if copy != latest.get(copy.version)])
            if invalid:  # Keep retiring intact copies but never release into a suspect directory.
                return
            if not pending:
                log.info('emergency_checked', extra=fields)
                return
            # A failed export must not starve a different rota in the same department.
            key = next((item for item in pending if item > self.after), pending[0])
            self.after = key
            source = sources[key]
            fields.update(stage='workbook', publication_id=source.id)
            body = build_published_workbook(db, actor, source)
        fields['stage'] = 'staging'
        with store.staged(directory, row, key, now, body):
            with transaction(bound, write=True) as db:
                require_current_schema(db)
                fields['stage'] = 'authority'
                actor, local = _authorise(db, row)
                fields['stage'] = 'currency'
                if _sources(db, row, local).get(key) != source:
                    raise ValueError('publication changed')
                fields['stage'] = 'audit'
                # This event records release authority. Only the post-link log confirms durable delivery.
                schedule_export._record_export_audit(
                    db, actor, target_id=source.id, private=False, reason='Emergency workbook authorised',
                    detail={'source': source.kind, 'sequence': source.sequence, 'format': 'xlsx',
                            'in_force_until': source.in_force_until.isoformat()}, correlation_id=m.uid())
            fields['stage'] = 'publication_link'
        fields['stage'] = 'retention'
        if key in latest:
            store.retire(directory, [latest[key]])
        log.info('emergency_delivered', extra={**fields, 'issued_at': now, 'pending': len(pending) - 1})


def configured():
    rows = store.destinations(os.environ.get('ROTA_EMERGENCY_DIRECTORIES', '[]'))
    return deque(Delivery(row) for row in rows)


def tick(engine, queue):
    if queue and queue[0].due <= (now := time.monotonic()):
        delivery = queue[0]
        queue.rotate(-1)
        delivery.due = now + 60
        delivery.refresh(engine)
