"""The check of a published rota against today's inputs: one kept result for the Schedule's List and the files."""
from time import monotonic

from apps.api.serialization import without_round_evidence
from packages.domain.input_manifest import check_key, digest
from packages.domain.validation import evaluate
from . import read_projections


class CheckLate(Exception):
    """The time a reader may wait for this check is over."""


def live_stamp(db, workspace, tag):
    return digest([read_projections.input_stamp(db, workspace), tag])


def live_check(db, actor, publication, workspace, tag, *, own_only=False, seconds=None):
    """{evaluation, input_changes, stamp}, kept until an input changes. `seconds`: CheckLate rather than a longer wait."""
    from apps.api.snapshots import current_toolchain_digest, domain_snapshot
    from .published_inputs import publication_input_changes

    ends = None if seconds is None else monotonic() + seconds

    def in_time():
        if ends is not None and monotonic() > ends:
            raise CheckLate

    def build(_, stale):
        db.info['_check_budget'] = in_time
        try:
            data = domain_snapshot(db, workspace, operational=True)
        finally:
            db.info.pop('_check_budget', None)
        in_time()
        key = check_key(data, current_toolchain_digest())
        # An edit elsewhere that no check reads (a clinic's description) keeps the stored check: same result.
        if isinstance(stale, dict) and stale.get('check_key') == key and 'evaluation' in stale:
            evaluation = stale['evaluation']
        else:
            data['_check_budget'] = in_time
            evaluation = without_round_evidence(evaluate(data, _skip_rounds=True))
        changes = [] if own_only else publication_input_changes(db, publication, actor.organisation_id)
        return {'evaluation': evaluation, 'check_key': key, 'input_changes': changes}

    stamp = live_stamp(db, workspace, tag)
    entry = read_projections.cached(db, [workspace.id], 'publication_coverage', {workspace.id: stamp}, build,
                                    reuse=True)[workspace.id]
    return {**entry, 'stamp': stamp}
