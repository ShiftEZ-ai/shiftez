"""Explicit draft selections survive even when calendars omit all their sessions."""
from datetime import date, timedelta

from packages.domain.recurrence import occurrence_timing


def selected_revision(data, series_id: str, day: date) -> int | None:
    """An absent session can only be restored from the revision reviewed for its logical date."""
    workspace = data['workspace']
    key = day.isoformat()
    if workspace['status'] != 'draft' or not workspace['starts_on'] <= key < workspace['ends_on']:
        return None
    selected = (data.get('_series_selection') or {}).get(series_id, {})
    revisions = selected.get('revisions', {})
    start = max((boundary for boundary in revisions if boundary <= key), default=None)
    return revisions.get(start)


def omitted_by(data, series, day: date, set_id: str, *, calendar_id: str | None = None) -> bool:
    """A calendar opening and a series exclusion using the same set are different sources."""
    revision = selected_revision(data, series['id'], day)
    if revision is None or revision != series['revision']:
        return False
    omissions = data['_series_selection'][series['id']].get('omissions', {})
    return omissions.get(day.isoformat()) == [set_id, calendar_id]


def clear_omissions(workspace, series_id, days, *, manual=False):
    """Consume restored proof. A manual deletion must stay unproven on later calendar refreshes."""
    selection = workspace.series_selection or {}
    if series_id not in selection and not manual:
        return
    selected = selection.get(series_id, {'revisions': {}, 'omissions': {}})
    omissions = dict(selected['omissions'])
    for day in days:
        if manual:
            omissions[day.isoformat()] = None
        else:
            omissions.pop(day.isoformat(), None)
    workspace.series_selection = {**selection, series_id: {**selected, 'omissions': omissions}}


def reviewed_occurrences(data, series, previous, occurrences, omissions):
    """Keep manual and unproven gaps out of a repeated expansion or following update."""
    selection = data.get('_series_selection')
    selected = (selection or {}).get(series.id, {})
    evidence = selected.get('omissions', {})
    existing = {row.occurrence_on for row in previous}
    if not selected.get('revisions') and (previous or selected or selection is None):
        # A legacy draft cannot attribute an already absent date to today's opening rules.
        return ([row for row in occurrences if row['occurrence_on'] in existing],
                {key: source for key, source in omissions.items() if date.fromisoformat(key) in existing})

    def eligible(day):
        key = day.isoformat()
        if key in evidence and evidence[key] is None:
            return False
        # New weekdays in a reviewed template change are legitimate additions. Within
        # the same revision an absent day can only return with recorded evidence.
        return (selected_revision(data, series.id, day) != series.revision
                or bool(evidence.get(key)) or day in existing)

    return [row for row in occurrences if eligible(row['occurrence_on'])], omissions


def select_following(selection, series, definition, from_on, ends_on, *, omissions, materialised, replacing=()):
    """Replace a reviewed suffix in the command's working copy, leaving earlier versions intact."""
    if not materialised and not replacing and not omissions:
        # Distinguish an entirely closed calendar from a pattern with no dates in this slice.
        first, last = max(from_on, series.starts_on), min(ends_on, series.ends_on or ends_on)
        if not series.active or not any(occurrence_timing(definition, first + timedelta(days=i))
                                        for i in range((last - first).days)):
            return
    boundary = from_on.isoformat()
    prior = selection.get(series.id, {})
    revisions = prior.get('revisions', {})
    kept = {start: rev for start, rev in revisions.items() if start < boundary}
    if not kept or kept[max(kept)] != series.revision:
        kept[boundary] = series.revision
    previous = prior.get('omissions', {})
    evidence = {day: source for day, source in previous.items()
                if day < boundary or source is None}
    # A later closure cannot acquire credit for a date already absent under a different rule.
    reviewed_from = min(revisions, default=None)
    for day, source in omissions.items():
        if (not reviewed_from or day < reviewed_from or previous.get(day) == source
                or date.fromisoformat(day) in replacing):
            evidence.setdefault(day, source)
    # Expansion can keep a session even when its date would now be omitted.
    for day in materialised:
        evidence.pop(day.isoformat(), None)
    selection[series.id] = {'revisions': kept, 'omissions': evidence}
