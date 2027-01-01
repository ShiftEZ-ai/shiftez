"""Explicit draft selections survive even when calendars omit all their sessions."""
from datetime import date, timedelta

from packages.domain.recurrence import occurrence_timing


def selected_revision(data, series_id: str, day: date) -> int | None:
    """An absent session can only be restored from the revision reviewed for its logical date."""
    workspace = data['workspace']
    key = day.isoformat()
    if workspace['status'] != 'draft' or not workspace['starts_on'] <= key < workspace['ends_on']:
        return None
    revisions = (data.get('_series_selection') or {}).get(series_id, {})
    start = max((boundary for boundary in revisions if boundary <= key), default=None)
    return revisions.get(start)


def select_following(selection, series, definition, from_on, ends_on, *, has_sessions):
    """Replace a reviewed suffix in the command's working copy, leaving earlier versions intact."""
    if not has_sessions:
        # Distinguish an entirely closed calendar from a pattern with no dates in this slice.
        first, last = max(from_on, series.starts_on), min(ends_on, series.ends_on or ends_on)
        if not series.active or not any(occurrence_timing(definition, first + timedelta(days=i))
                                        for i in range((last - first).days)):
            return
    boundary = from_on.isoformat()
    prior = selection.get(series.id, {})
    kept = {start: revision for start, revision in prior.items() if start < boundary}
    if not kept or kept[max(kept)] != series.revision:
        kept[boundary] = series.revision
    selection[series.id] = kept
