"""An editable schedule of demand, with the department's lookup labels on a separate sheet."""
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m, snapshots
from apps.api.errors import require
from packages.contracts.schemas import MAX_WORKSPACE_DAYS
from packages.domain.recurrence import inactive, stored_series_definition
from packages.domain.schedule_export import SHEET, tabular_xlsx
from packages.domain.time import aware

from . import planning, schedule, series_conflicts
from .common import scoped
from .people import active_people_on
from .score_check_parser import MAX_ROWS, REFERENCE_SECTIONS, REFERENCE_SHEET, TEMPLATE_VERSION
from .workspace_access import require_read


COLUMNS = ('session_id', 'date', 'start', 'end', 'duty_type', 'location', 'services', 'state',
           'person', 'overtime', 'team_lead', 'end_date')


def _seed(db, actor, start, end, workspace_id, publication_id, data):
    if workspace_id is not None:
        workspace = require_read(db, actor, workspace_id)
        require(workspace.starts_on <= start and end <= workspace.ends_on,
                'TEMPLATE_PERIOD', 'The workspace does not cover the selected period')
        return 'workspace', snapshots.workspace_shifts(db, workspace.id)
    if publication_id is not None:
        publication = scoped(db, m.Publication, publication_id, actor)
        require(publication.starts_on <= start and end <= publication.ends_on,
                'TEMPLATE_PERIOD', 'The publication does not cover the selected period')
        return 'publication', publication.snapshot['shifts']
    current = list(db.scalars(schedule.current_publications(db, [actor.department_id], as_query=True,
        defer_validation=True).where(m.Publication.starts_on == start, m.Publication.ends_on == end).limit(2)))
    if len(current) == 1:
        return 'publication', schedule.in_force_snapshot(db, current[0])['shifts']

    rows = []
    series = m.RecurringSeries
    for item in db.scalars(select(series).where(series.department_id == actor.department_id, series.active,
            series.starts_on < end, series.ends_on.is_(None) | (series.ends_on > start))):
        definition = stored_series_definition(item.definition)
        for occurrence in planning.series_occurrences(data, item, definition, max(start, item.starts_on),
                                                       min(end, item.ends_on or end)):
            rows.append({**occurrence, 'assignment_type_id': item.assignment_type_id,
                         'location_id': item.location_id, 'service_ids': definition.service_ids})
            require(len(rows) < MAX_ROWS, 'TEMPLATE_SIZE', 'Choose a shorter period for this template')
    return 'recurring_series' if rows else 'blank', rows


def _people(db, actor, start, end):
    membership = m.Membership
    members = select(membership.person_id).where(membership.department_id == actor.department_id,
        membership.starts_on < end, membership.ends_on.is_(None) | (membership.ends_on > start),
        active_people_on(membership.starts_on)).correlate(m.Person)
    return db.execute(select(m.Person.display_name, m.Person.short_code).where(
        m.Person.organisation_id == actor.organisation_id, active_people_on(start), m.Person.id.in_(members))
        .order_by(m.Person.display_name, m.Person.id))


def build_template(db, actor, starts_on, ends_on, *, workspace_id=None, publication_id=None):
    require(0 < (ends_on - starts_on).days <= MAX_WORKSPACE_DAYS,
            'TEMPLATE_PERIOD', f'Choose a period of 1–{MAX_WORKSPACE_DAYS} days')
    organisation = db.get(m.Organisation, actor.organisation_id)
    zone = ZoneInfo(organisation.timezone)
    data = series_conflicts.calendar_inputs(db, organisation, [actor.department_id])
    basis, shifts = _seed(db, actor, starts_on, ends_on, workspace_id, publication_id, data)
    rows = []
    for shift in shifts:
        start, end = (aware(shift[k]).astimezone(zone) for k in ('start', 'end'))
        if not starts_on <= start.date() < ends_on:
            continue
        names = sorted(data['services'][key]['name'] for key in shift['service_ids'])
        require(all(';' not in name for name in names), 'TEMPLATE_SERVICE',
                'A service name contains the service separator')
        rows.append((start.date().isoformat(), start.strftime('%H:%M'), end.strftime('%H:%M'),
            data['types'][shift['assignment_type_id']]['name'], data['locations'][shift['location_id']]['name'],
            '; '.join(names), 'cancelled' if inactive(shift) else 'scheduled',
            end.date().isoformat() if end.date() != start.date() else ''))
    rows.sort()
    schedule_rows = [COLUMNS, *((f'S{i:03d}', *row[:-1], '', '', '', row[-1]) for i, row in enumerate(rows, 1))]
    first, last = starts_on.isoformat(), ends_on.isoformat()
    fingerprint = snapshots.snapshot_hash([TEMPLATE_VERSION, first, last, basis, rows])

    def active(kind):
        return sorted((r for r in data[kind].values() if r['active'] and r['starts_on'] < last
                       and (not r['ends_on'] or r['ends_on'] > first)), key=lambda r: (r['name'], r['id']))

    reference = [('shiftez_template_version', TEMPLATE_VERSION, ''), ('period_start', first),
                 ('period_end', last), ('seed_basis', basis), ('seed_fingerprint', fingerprint)]
    duties = []
    for item in active('types'):
        timing = item['definition'].get('default_timing') or {}
        duties.append((item['name'], timing.get('start_time', ''), timing.get('end_time', '')))
    for (title, headers), entries in zip(REFERENCE_SECTIONS.items(), (
            _people(db, actor, starts_on, ends_on), duties, ((r['name'],) for r in active('locations')),
            ((r['name'],) for r in active('services'))), strict=True):
        reference.extend([(), (title,), headers])
        reference.extend(entries)
    require(max(len(schedule_rows), len(reference)) <= MAX_ROWS,
            'TEMPLATE_SIZE', 'The template exceeds the supported number of rows')
    return tabular_xlsx([(SHEET, schedule_rows), (REFERENCE_SHEET, reference)])
