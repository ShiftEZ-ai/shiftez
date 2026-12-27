"""A job whose worker was stopped in an orderly way: noted by that worker, read by the next one and by the run's page.

One entry of its own in the job's read metadata, like recovery_wait. It names the last attempt that was handed over and how
many were since the tries were last counted anew, because the history of attempts keeps only the last few. An attempt that
was handed over is no failed try. Without the entry, or with a damaged one, it counts as one: the job ends sooner, never
later."""
from collections.abc import Mapping

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

KEY = 'handed_over'


class HandOver(BaseModel):
    model_config = ConfigDict(extra='ignore')
    attempt: int = Field(ge=1, strict=True)
    count: int = Field(ge=1, strict=True)
    base: int = Field(ge=0, strict=True)  # the attempt after which the tries are counted
    worker_id: str = Field(max_length=120)
    release: str | None = None
    at: AwareDatetime


def hand_over(value, attempts):
    """The entry, or None if there is none that can belong to this job."""
    try:
        entry = HandOver.model_validate(value) if isinstance(value, Mapping) else None
    except ValidationError:
        return None
    return entry if entry and entry.attempt <= attempts and entry.count <= entry.attempt - entry.base else None


def entry_of(job):
    return hand_over(job.read_metadata.get(KEY), job.attempts) if isinstance(job.read_metadata, Mapping) else None


def handed_over_since(entry, base):
    """How many attempts after `base` were handed over."""
    return entry.count if entry and entry.base == base else 0


def noted(job, base, *, worker_id, release, at):
    """The job's metadata with this attempt handed over."""
    count = handed_over_since(entry_of(job), base) + 1
    entry = HandOver(attempt=job.attempts, count=count, base=base, worker_id=worker_id, release=release, at=at)
    return {**job.read_metadata, KEY: entry.model_dump(mode='json')}


def for_the_run(value, *, attempts):
    """The attempt that was handed over, if it is this one or the one before: later it says nothing about the run."""
    entry = hand_over(value, attempts)
    return entry.attempt if entry and entry.attempt >= attempts - 1 else None
