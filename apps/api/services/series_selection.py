"""Explicit draft selections survive even when calendars omit all their sessions."""
from datetime import date, timedelta

from packages.domain.recurrence import occurrence_timing
from packages.domain.time import aware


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


def save_selection(workspace, selection, at):
    """The first edit of a legacy draft cannot vouch for any other pre-existing template."""
    if selection == (workspace.series_selection or {}):
        return False
    if workspace.series_selection is None:
        selection = {**selection, '_legacy_through': at.isoformat() if at else None}
    workspace.series_selection = selection
    return True


def clear_omissions(workspace, series_id, days, *, manual=False, at=None):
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
    save_selection(workspace, {**selection, series_id: {**selected, 'omissions': omissions}}, at)


def reviewed_occurrences(data, series, previous, occurrences, omissions):
    """Keep manual and unproven gaps out of a repeated expansion or following update."""
    selection = data.get('_series_selection')
    selected = (selection or {}).get(series.id, {})
    evidence = selected.get('omissions', {})
    existing = {row.occurrence_on.isoformat() for row in previous}
    reviewed_from = min(selected.get('revisions', {}), default=None)
    pattern = set(selected.get('dates', ()))
    unknown = selection is None or (not reviewed_from and bool(existing or selected))
    if not unknown and '_legacy_through' in selection:
        cutoff = selection['_legacy_through']
        created = getattr(series, 'created_at', None)
        unknown = not cutoff or not created or aware(created) <= aware(cutoff)

    def eligible(key):
        if key in evidence:
            return evidence[key] is not None
        if key in existing:
            return True
        if not reviewed_from or key < reviewed_from:
            return not unknown
        # Retiming or renaming a template cannot explain an old gap. Only a newly
        # scheduled logical date can be added (or earn its first omission proof).
        return 'dates' in selected and key not in pattern

    return ([row for row in occurrences if eligible(row['occurrence_on'].isoformat())],
            {key: source for key, source in omissions.items() if eligible(key)})


def select_following(selection, series, definition, from_on, ends_on, *, omissions, materialised, replacing=()):
    """Replace a reviewed suffix in the command's working copy, leaving earlier versions intact."""
    boundary = from_on.isoformat()
    prior = selection.get(series.id, {})
    # Capture the bounded pattern before calendar filtering, including dates with
    # multiple independent closures for which no single omission can be proven.
    first, last = max(from_on, series.starts_on), min(ends_on, series.ends_on or ends_on)
    by_day = {timing.weekday: timing for timing in definition.days}
    excluded = set(definition.excluded_dates)
    days = (first + timedelta(days=i) for i in range((last - first).days))
    dates = [day.isoformat() for day in days if series.active and occurrence_timing(definition, day, by_day, excluded)]
    old_dates = prior.get('dates', ())
    earlier = [day for day in old_dates if day < boundary]
    if not dates and not replacing and len(earlier) == len(old_dates):
        return
    revisions = prior.get('revisions', {})
    kept = {start: rev for start, rev in revisions.items() if start < boundary}
    if not kept or kept[max(kept)] != series.revision:
        kept[boundary] = series.revision
    previous = prior.get('omissions', {})
    evidence = {day: source for day, source in previous.items()
                if day < boundary or source is None}
    # A later closure cannot acquire credit for a date already absent under a different rule.
    for day, source in omissions.items():
        if previous.get(day, source) == source or date.fromisoformat(day) in replacing:
            evidence.setdefault(day, source)
    # Expansion can keep a session even when its date would now be omitted.
    for day in materialised:
        evidence.pop(day.isoformat(), None)
    selection[series.id] = {'revisions': kept, 'dates': earlier + dates, 'omissions': evidence}
