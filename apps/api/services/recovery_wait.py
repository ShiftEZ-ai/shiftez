"""What is known about a lost job that waits for its recovery: written by the worker, read by the run's page and Operations.

It is one entry of its own in the job's read metadata, beside the history of its attempts, which others read to continue a
run. It counts only while the job runs in the attempt it names: so nothing has to remove it, and one left behind by a
worker of an earlier version, or by an earlier attempt, is never shown."""
from collections.abc import Mapping

from pydantic import ValidationError
from sqlalchemy import Text, and_, cast

from apps.api import models as m
from packages.contracts.schemas import RecoveryWait

KEY = 'recovery_wait'
SHOWN = 20  # as many as the list of failed jobs
WITH_A_SCHEDULE = frozenset({'candidate_feasible', 'candidate_with_gaps'})


def waiting_for_recovery():
    """The jobs whose entry counts. Compared as text: PostgreSQL stops the whole query at a damaged number."""
    return and_(m.Job.status == 'running',
                cast(m.Job.read_metadata[KEY]['attempt'].as_string(), Text) == cast(m.Job.attempts, Text))


def recovery_wait(value, *, status, attempts):
    """The entry if it counts, else None. A damaged one is none: it is only information."""
    if status != 'running' or not isinstance(value, Mapping):
        return None
    try:
        entry = RecoveryWait.model_validate(value)
    except ValidationError:
        return None
    return entry if entry.attempt == attempts else None


def for_the_run(value, *, status, attempts, result_status):
    """What the page of the run says: when, and whether a schedule is saved. The cause is for operators."""
    entry = recovery_wait(value, status=status, attempts=attempts)
    return entry and {'next_try_at': entry.next_try_at, 'schedule_saved': result_status in WITH_A_SCHEDULE}
