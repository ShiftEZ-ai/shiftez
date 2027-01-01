"""One usage receipt per job, including observations that a new lease or phase would erase."""
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace

from packages.domain.time import aware
from packages.domain.usage import JobUsage, measured_seconds

from . import hand_over

KEY = 'prior_usage'

# The same narrow projection for a locked job before reset and the organisation's usage query.
MEASUREMENTS = {
    'history': ('read_metadata', 'attempt_history'),
    'handed': ('read_metadata', hand_over.KEY),
    'prior': ('read_metadata', KEY),
    'manual_base': ('search_control', 'attempts_before_requeue'),
    'step_base': ('result', 'attempt_base'),
    'step_index': ('result', 'step_index'),
    'request': ('result', 'phase_timings', 'request_preparation_seconds'),
    'solver': ('result', 'phase_timings', 'preparation_seconds'),
    'search': ('result', 'search_elapsed_seconds'),
    'continued': ('result', 'continuation', 'search_seconds'),
    'spent': ('search_control', 'spent_seconds'),
    'live_request': ('progress', 'phase_timings', 'request_preparation_seconds'),
    'live_solver': ('progress', 'phase_timings', 'preparation_seconds'),
    'live_search': ('progress', 'search_elapsed_seconds'),
}


def _field(job, column, *path):
    value = getattr(job, column)
    for part in path:
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


def _observed(*values, combine=max):
    known = [seconds for value in values if (seconds := measured_seconds(value)) is not None]
    return measured_seconds(combine(known)) if known else None


def _queue_seconds(row, history):
    started = row.started_at if row.attempts <= 1 else None
    for entry in history:
        if entry['attempt'] == 1 and isinstance(entry.get('started_at'), str):
            started = entry['started_at']
            break
    if started is None:
        return None
    try:
        return max(0.0, (aware(started) - aware(row.created_at)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _count(value, upper):
    return value if type(value) is int and 0 <= value <= upper else 0


def _retries(row, base, prior, history):
    # Count a restart only once the replacement lease actually exists. A handover
    # of the latest lease cannot cancel an earlier genuine retry.
    entry = hand_over.hand_over(row.handed, row.attempts)
    handed = {item['attempt'] for item in history if item.get('status') == 'handed_over'
              and item['attempt'] < row.attempts}
    current = hand_over.handed_over_since(entry, base)
    if current and entry.attempt == row.attempts:
        current -= 1
    current = max(current, sum(attempt > base for attempt in handed))
    retries = max(0, row.attempts - base - 1 - current)
    if prior.get('base') == base:
        return _count(prior.get('prior_retries'), base), retries
    if not base:
        return 0, retries

    # Older rows have no saved total. Use only observed phase boundaries and
    # handovers. Step indices are zero-based, so index N follows N finished steps.
    phases = (_count(row.step_index, base) if row.kind != 'generation' else
              1 + len({item['attempt'] for item in history
                       if item.get('status') == 'succeeded' and item['attempt'] < base}))
    earlier = sum(attempt < base for attempt in handed)
    if entry and entry.attempt < base:
        earlier = max(earlier, entry.count)
    return max(0, base - max(1, phases) - earlier), retries


@dataclass(frozen=True)
class _Work:
    base: int
    prior_retries: int
    current_retries: int
    queue: float | None
    preparation: float | None
    completed: float | None
    phase: float | None

    @property
    def retries(self):
        return self.prior_retries + self.current_retries

    @property
    def search(self):
        return _observed(self.completed, self.phase, combine=sum)


def _measure(row):
    from .generation_sequence import KIND

    history = [item for item in row.history if isinstance(item, Mapping)
               and _count(item.get('attempt'), row.attempts)] if isinstance(row.history, list) else []
    base = _count(row.manual_base if row.kind == 'generation' else row.step_base if row.kind == KIND else None,
                  row.attempts)
    prior = row.prior if isinstance(row.prior, Mapping) and _count(row.prior.get('attempt'), row.attempts) else {}
    queue = measured_seconds(prior.get('queue_seconds'))
    if queue is None:
        queue = _queue_seconds(row, history)
    previous, current = _retries(row, base, prior, history)
    preparation = measured_seconds(prior.get('preparation_seconds'))
    completed = measured_seconds(prior.get('completed_search_seconds'))
    phase = measured_seconds(prior.get('phase_search_seconds'))

    # Preparation starts again on each lease. Progress and result describe the
    # same attempt. Solver search, in contrast, carries forward across leases.
    if prior.get('attempt') != row.attempts and (not base or row.attempts > base):
        if row.kind == 'generation':
            request = _observed(row.request, row.live_request)
            solver = _observed(row.solver, row.live_solver)
            preparation = _observed(preparation, request, solver, combine=sum)
            # A zero budget counter is initialised even before a worker starts.
            # Never read previous_search_seconds or total_search_seconds from a link.
            phase = _observed(phase, row.search, row.live_search, row.continued, row.spent or None)
        else:
            preparation = _observed(preparation, row.request, combine=sum)
            phase = _observed(phase, row.search)
    return _Work(base, previous, current, queue, preparation, completed, phase)


def job_usage(row):
    work = _measure(row)
    return JobUsage(job_id=f'{row.ai}:{row.id}', kind=row.kind, status=row.status, attempts=row.attempts,
                    queue_seconds=work.queue, preparation_seconds=work.preparation, search_seconds=work.search,
                    recorded_at=row.created_at, retries=work.retries)


def measurement_row(job):
    return SimpleNamespace(id=job.id, kind=job.kind, status=job.status, attempts=job.attempts, ai=False,
                           created_at=job.created_at, started_at=job.started_at,
                           **{name: _field(job, *path) for name, path in MEASUREMENTS.items()})


def retain_usage(job, *, reset):
    """Fold the last observation once under the existing job lock, before it is replaced."""
    if not job.attempts:
        return
    metadata = job.read_metadata
    if not isinstance(metadata, Mapping):
        from ..serialization import job_read_metadata
        metadata = job_read_metadata(job.input_snapshot, job.result)
    work = _measure(measurement_row(job))
    saved = {
        'attempt': job.attempts, 'base': job.attempts if reset else work.base,
        'prior_retries': work.retries if reset else work.prior_retries,
        'queue_seconds': work.queue, 'preparation_seconds': work.preparation,
        'completed_search_seconds': work.search if reset else work.completed,
        'phase_search_seconds': None if reset else work.phase,
    }
    job.read_metadata = {**metadata, KEY: saved}
