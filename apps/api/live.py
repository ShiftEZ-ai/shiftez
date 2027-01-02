"""Transaction-bound invalidations through one PostgreSQL LISTEN connection per API process.

The bounded history is a hint, not shared authority: a gap always requests a full refresh.
Generation topics retain their coordinator/workspace subscription boundary.
"""
import asyncio
from collections import OrderedDict, deque
import json
import logging
import secrets
import threading
from typing import NamedTuple

from pydantic import ValidationError
from sqlalchemy import text
from packages.contracts.schemas import LIVE_EDIT_SESSIONS, DraftEditDelta, LiveChange, LiveEdit
from .settings import Settings

CHANNEL = "rota_changes"
BATCH_SECONDS = 0.3
# The payload with the department's own organisation added, whichever the writer works for, and its commit's number, equal
# for all changes of one commit: PostgreSQL still drops an exact repetition.
NOTIFY = text("""SELECT pg_notify(:channel, left(:payload, -1)
    || coalesce((SELECT ',"organisation_id":"' || organisation_id || '"' FROM departments WHERE id = :department), '')
    || ',"commit":"' || pg_current_xact_id()::text || '"}')""")
# What a committed edit carries beside its rota's ID, for readers of that rota only.
EDIT_FIELDS = ('delta', 'workspace', 'validation', 'health', 'fix_list_delta')
ROTA_FIELDS = (*EDIT_FIELDS, 'edit')  # with the sessions it changed, for a page that reads those again


class _Entry(NamedTuple):
    previous: int
    number: int
    change: dict | None
    commit: str | None
    finished_topic: str | None  # Batch timing only. Never part of a reader's change.


log = logging.getLogger("rota.live")
_loop: asyncio.AbstractEventLoop | None = None
_events: dict[str | tuple[str, str], asyncio.Event] = {}
_waiters: dict[asyncio.Event, int] = {}
_versions: dict[str, int] = {}
_changes: dict[str, deque[_Entry]] = {}
_sequence = 0
_evicted_version = 0  # what was heard before the listener's connection: every topic without a history starts from here
_evicted: dict[str, int] = {}  # and those of one department from here, once a history of its own was dropped
_organisations: dict[str, str] = {}  # department -> organisation, as its notifications say
_held: dict[str, OrderedDict[str, None]] = {}  # organisation -> its topics with a history, the longest unheard first
_process = ''  # this history's own name: a position of another one is only found by its last commit (`position`)
_deaf = False  # the listener's connection is lost: what is committed now is not heard here
_history_size = Settings.live_history_size
_history_topics = Settings.live_history_topics  # for each organisation
FULL_ORGANISATIONS = 16  # so many with all their topics fit into this process
_stop = threading.Event()
_draining: asyncio.Event | None = None


def attach(loop):
    global _loop, _stop, _draining
    _stop.set()
    _clear_history()
    # A retired listener must never be revived by a later app clearing its stop event.
    _stop = threading.Event()
    _loop = loop
    _draining = asyncio.Event() if loop is not None else None


def _clear_history():
    global _sequence, _evicted_version, _process, _deaf
    for event in _events.values():
        event.set()
    _events.clear()
    _waiters.clear()
    _versions.clear()
    _changes.clear()
    _evicted.clear()
    _organisations.clear()
    _held.clear()
    _sequence = _evicted_version = 0
    _process, _deaf = secrets.token_hex(8), False


def _schedule(loop, lifetime, callback, *args):
    if loop is None or loop.is_closed() or lifetime.is_set():
        return

    def deliver():
        if _loop is loop and _stop is lifetime and not lifetime.is_set():
            callback(*args)

    try:
        loop.call_soon_threadsafe(deliver)
    except RuntimeError:  # Shutdown can close the loop between checking and enqueueing.
        pass


def configure(settings):
    global _history_size, _history_topics
    _history_size, _history_topics = settings.live_history_size, settings.live_history_topics


def sequence():
    return _sequence


def position(topic):
    """What this process has heard so far, for a later stream to continue from (`continued`). PostgreSQL gives every API
    process the same commits in the same order, so another one finds the place by the last commit heard here on `topic`,
    the department's own. Only the server reads it: it is opaque to the page (`/api/events`)."""
    commit = next((row.commit for row in reversed(_changes.get(topic, ())) if row.commit), '')
    return f'{_process}.{_sequence:020}.{commit:>20}'


def continued(topics, position):
    """The changes on these topics, the department's first, since `position`; None where nothing proves that they are all
    known: another start of the server, a commit not heard here (yet), a gap in the history, a connection lost now or since."""
    if _deaf:
        return None
    process, number, commit = position.split('.')
    if process == _process and int(number) <= _sequence:
        start = int(number)
    else:
        # Before the first change heard of that commit: one is named twice, never missed. Not from the oldest change kept:
        # one before it, of the same commit, may be missing here.
        kept = _changes.get(topics[0], ())
        start = next((row.number - 1 for row in kept if row.commit and row.commit == commit.strip()), None)
        if start is None or start < kept[0].number:
            return None
    return changes_since(topics, tuple(min(start, value) for value in version(topics)))


def version(department_id):
    if isinstance(department_id, tuple):
        return tuple(version(topic) for topic in department_id)
    return _versions.get(department_id) or max(_evicted_version, _evicted.get(_department(department_id), 0))


def generation_topic(department_id, workspace_id=None):
    return f'generation:{department_id}' + (f':{workspace_id}' if workspace_id else '')


# Routing describes reader dependencies, not configurable clinical policy. Record IDs stay private.
# The normal worker claims job outboxes when this scope changes; push-only workers listen to every scope.
WORKER_JOB_WAKE_SCOPE = 'jobs'
COMMAND_SCOPES = {
    'workspace': ('workspace',), 'shift': ('workspace',), 'issues': ('workspace',),
    'draft': ('workspace',), 'generation': ('workspace', 'jobs'), 'series': ('workspace', 'catalogue'),
    'publication': ('publication', 'workspace', 'requests', 'swaps', 'availability'),
    'policy': ('rules',), 'rule': ('rules',), 'exception': ('rules',),
    'catalogue': ('catalogue',), 'membership': ('people', 'catalogue'),
    'programme_membership': ('people', 'catalogue'),
    'eligibility': ('people', 'catalogue'), 'grant': ('people', 'catalogue'),
    'tag': ('catalogue', 'people'), 'person': ('people', 'rules', 'access'),
    'calendar': ('rules',), 'availability': ('availability', 'requests'),
    'availability_pattern': ('availability', 'requests'), 'wish': ('availability', 'requests'),
    'rotation': ('catalogue', 'availability', 'requests'), 'timeline': ('catalogue', 'availability', 'requests'),
    'trainee_note': ('people',), 'request': ('requests', 'availability'),
    'swap': ('swaps', 'requests', 'workspace', 'publication'),
    'notification': ('inbox',), 'outbox': ('inbox',), 'push': ('inbox', 'settings'),
    'pwa': ('inbox', 'settings'), 'event': ('catalogue', 'availability', 'inbox'),
    'event_types': ('catalogue',), 'department_content': ('inbox', 'catalogue'),
    'job': ('jobs',), 'score_import': ('jobs', 'workspace'), 'score_check': ('jobs', 'workspace'),
    'ai_provider': ('settings', 'jobs'), 'staff_import': ('people', 'catalogue', 'access'),
    'import': ('workspace', 'catalogue'), 'date_set': ('catalogue',), 'closure': ('catalogue',),
    'accounting_calendar': ('catalogue', 'rules'),
    'planning': ('settings', 'workspace'), 'planning_group': ('settings', 'workspace'),
    'score': ('settings', 'workspace'),  # score.settings(.rollback): scoring weights → configuration and every rota score
    'table_view': ('settings',), 'planner_view': ('settings',), 'department': ('settings', 'access'),
    'organisation': ('settings', 'access'),
    'branding': ('settings',), 'billing': ('settings',), 'email': ('settings', 'inbox'), 'integration': ('settings',),
    'calendar_feed': ('settings',),
    'agent_grant': (),  # Grant revocation does not announce account activity to department subscribers.
    'identity': ('access',), 'role': ('access',), 'account': ('access',), 'session': ('access',),
    'self_approval': ('access',), 'review_route': ('access', 'workspace'),
    'review_delegation': ('access', 'workspace'), 'absence_report': ('settings', 'requests'),
    'feedback': ('feedback',),
}


def _workspace_edit_fields(result):
    """Return the bounded committed edit reply, or no patch for full-read fallback."""
    if not isinstance(result, dict) or not isinstance(result.get('delta'), dict):
        return {}
    workspace = result.get('workspace')
    try:
        delta = DraftEditDelta.model_validate(result['delta'])
    except (TypeError, ValueError):
        return {}
    if not isinstance(workspace, dict) or not workspace.get('id'):
        return {}
    if not isinstance(workspace.get('revision'), int) or not isinstance(workspace.get('content_revision'), int):
        return {}
    if (delta.stale or delta.findings is None or delta.coverage is None
            or delta.base_revision >= delta.revision or delta.revision != workspace['revision']):
        return {}
    if any(not isinstance(result.get(key), dict) for key in ('validation', 'health', 'fix_list_delta')):
        return {}
    if any(row.get('participants') for row in delta.shifts):
        # Seated rows replace a reader's copy whole, and their rank and wish labels are projected for each reader
        # (planning.seat_projections), never broadcast: subscribers get the bare invalidation and read afresh.
        return {}
    # Only the saving coordinator's reply names the queued check in its patch; subscribers read its outcome from the
    # rota. The job itself keeps its usual authorised reads.
    return {'delta': delta.model_dump(mode='json', exclude={'validation_job_id', 'base_check', 'check'}),
            'workspace': {key: value for key, value in workspace.items()
                          if key not in ('undo_edit', 'undo_change_id', 'created_by', 'last_edited_by', 'archived_by',
                                         'owner_identity_id')},
            'validation': result['validation'], 'health': result['health'], 'fix_list_delta': result['fix_list_delta']}


def _edited_sessions(result):
    """The sessions whose row, cover or findings an edit changed, by ID alone. None: too many, or not known."""
    delta = result.get('delta') if isinstance(result, dict) else None
    workspace = result.get('workspace') if isinstance(result, dict) else None
    if (not isinstance(delta, dict) or not isinstance(workspace, dict) or delta.get('stale') or workspace.get('base_publication_id')
            or not isinstance(delta.get('findings'), dict) or not isinstance(delta.get('coverage'), dict)
            or delta.get('removed_assignment_ids') or delta.get('revision') != workspace.get('revision')):
        return None
    ids = {row.get('id') for row in delta.get('shifts') or ()} | set(delta.get('removed_shift_ids') or ())
    ids |= {row.get('shift_id') for row in delta.get('assignments') or ()}
    ids.update(*(delta[key].get('shift_ids') or () for key in ('findings', 'coverage')))
    return _live_edit(delta, delta, ids)


def _live_edit(first, last, ids):
    """`ids` are what changed from the revision and check before `first` to those of `last`."""
    if len(ids) > LIVE_EDIT_SESSIONS or None in ids:
        return None
    try:
        return LiveEdit(base_revision=first.get('base_revision'), revision=last.get('revision'), base_check=first.get('base_check'),
                        check=last.get('check'), shift_ids=sorted(ids)).model_dump(mode='json')
    except ValidationError:
        return None


def _joined(earlier, change):
    """The later of two changes of one record. Two edits in a row are named as one; otherwise the later names its own
    base, which a page that missed the earlier one does not hold. A check that ended between them changed more than they name."""
    first, then = (earlier or {}).get('edit'), change.get('edit')
    if not first or not then or (first['revision'], first['check']) != (then['base_revision'], then['base_check']):
        return change
    edit = _live_edit(first, then, {*first['shift_ids'], *then['shift_ids']})
    return {**{key: value for key, value in change.items() if key != 'edit'}, **({'edit': edit} if edit else {})}


def _attach_workspace_edit(changes, result):
    edit = _edited_sessions(result)
    fields = {**_workspace_edit_fields(result), **({'edit': edit} if edit else {})}
    if not fields:
        return changes
    workspace_id = (result.get('workspace') or {}).get('id')
    return [{**change, **fields} if change.get('scope') == 'workspace' and change.get('id') == workspace_id else change
            for change in changes]


def _issued(result):
    """Whether staff can see the rota of this reply: archiving it takes their duties away, restoring it brings them back.
    A rota that was never published is known by its state; a reply without one counts as issued."""
    return (result.get('workspace') or {}).get('status') not in {'draft', 'submitted', 'approved'}


def command_changes(kind, payload=None, result=None, *, target_id=None):
    """Resolve all reader scopes once at the command bus, including mixed bulk replies."""
    payload, result = payload or {}, result or {}
    if kind == 'bulk.apply':
        kinds = result.get('item_kinds') or [payload.get('item_kind')]
        changes = []
        for item_kind in kinds:
            found = command_changes(item_kind or '', {})
            if found is None:
                return None
            changes.extend(found)
        return _attach_workspace_edit(_deduplicate(changes), result) if changes else None
    if kind in {'bulk.stage', 'bulk.staged.drop'}:
        scopes = ('settings',)
    elif kind == 'department_content.seen':
        # One person's read receipt changes no page anyone has open: announced as the catalogue, it made every open
        # Home re-read the account and lists and draw again (its own reads started over). The periodic pulse remains.
        return None
    else:
        scopes = COMMAND_SCOPES.get(kind.partition('.')[0])
    if scopes is None:
        return None
    if result.get('staffing_proposal') or result.get('staffing_proposals') or result.get('staffing_decision'):
        scopes = (*scopes, 'rules', 'catalogue')
    if isinstance(result.get('job'), dict):
        scopes = (*scopes, 'jobs')
    if kind.startswith(('notification.policy.', 'notification.preferences.')):
        scopes = (*scopes, 'settings')
    if (kind in {'workspace.publish', 'workspace.approve', 'workspace.reopen', 'workspace.undo', 'workspace.redo'}
            or kind in {'workspace.archive', 'workspace.restore'} and _issued(result)):
        scopes = (*scopes, 'publication', 'swaps', 'requests', 'availability')
    if kind.startswith('catalogue.'):
        catalogue = payload.get('catalogue')
        if catalogue == 'people':
            scopes = (*scopes, 'people')
        elif catalogue in {'events', 'department_content'}:
            scopes = (*scopes, 'inbox', 'availability')
        elif catalogue in {'rotations', 'programme_calendar_entries'}:
            scopes = (*scopes, 'availability', 'requests')
    # Use the owning record from the reply: a shift/assignment ID is not a workspace ID.
    workspace = (result.get('workspace') or {}).get('id') or payload.get('workspace_id')
    if not workspace and kind.startswith(('workspace.', 'draft.')):
        workspace = target_id
    identifiers = {
        'catalogue': payload.get('catalogue'),
        'workspace': workspace,
        'jobs': (result.get('job') or {}).get('id') or payload.get('job_id')
            or (target_id if kind.startswith('job.') else None),
        'publication': result.get('publication_id') or payload.get('publication_id')
            or (target_id if kind.startswith('publication.') else None),
        'people': payload.get('person_id') or (target_id if kind.startswith('person.') else None),
        'availability': payload.get('person_id') or (target_id if kind.startswith('availability.') else None),
        'requests': (result.get('request') or {}).get('id') or payload.get('request_id')
            or (target_id if kind.startswith('request.') else None),
        'swaps': (result.get('swap') or {}).get('id') or payload.get('swap_id')
            or (target_id if kind.startswith('swap.') else None),
        'access': target_id if kind.startswith(('identity.', 'role.', 'account.', 'session.', 'grant.', 'self_approval.')) else None,
        'inbox': (result.get('notification') or {}).get('id')
            or (target_id if kind.startswith(('notification.', 'outbox.')) else None),
        'feedback': target_id if kind.startswith('feedback.') else None,
    }
    return _attach_workspace_edit(
        [{'scope': scope, 'id': identifiers.get(scope)} for scope in dict.fromkeys(scopes)], result)


def job_topic(department_id, job_id):
    return f'job:{department_id}:{job_id}'


def _department(topic):
    kind, _, rest = topic.partition(':')
    return rest.partition(':')[0] if kind in ('job', 'generation') and rest else topic


def subscription_topics(state, workspace_id=None, job_ids=(), ended=()):
    """`ended`: the requested jobs that can run no more. Their topics leave a kept stream; the others stay as they are."""
    department = state['department_id']
    # Coordinators receive the private generation stream even before a rota is
    # selected; a selected rota adds its own topic so another rota cannot wake
    # this view. Staff stay on the department stream only.
    return (department, *([generation_topic(department, workspace_id)]
        if 'coordinator' in state['roles'] and (workspace_id or not job_ids) else []),
        *(job_topic(department, job_id) for job_id in job_ids if job_id not in ended))


def _evict(topic):
    # Even a subscriber that started at zero must notice a first event evicted before its next read.
    department = _department(topic)
    _evicted[department] = max(_evicted.get(department, 0), _versions.pop(topic, 0))
    _changes.pop(topic, None)


def _hold(topic, organisation):
    """Each organisation has its own limit, so what others write drops nothing of it. Where the whole is too much, the
    one that holds most starts again. A notification of an earlier version, and every one on SQLite, names no organisation:
    its department counts. A topic has one owner: where another one is named, all topics of the department go there."""
    department = _department(topic)
    owner = _organisations.get(department, department)
    if organisation and owner != organisation:
        before = _held.pop(owner, {})
        moved = [one for one in before if _department(one) == department]
        if len(moved) < len(before):
            _held[owner] = OrderedDict.fromkeys(one for one in before if _department(one) != department)
        _organisations[department] = owner = organisation
        _held[owner] = OrderedDict.fromkeys(sorted((*_held.get(owner, ()), *moved), key=_versions.__getitem__))
    held = _held.setdefault(owner, OrderedDict())
    held[topic] = None
    held.move_to_end(topic)
    while len(held) > _history_topics:
        _evict(held.popitem(last=False)[0])
    if len(_changes) > FULL_ORGANISATIONS * _history_topics:
        for expired in _held.pop(max(_held, key=lambda one: len(_held[one]))):
            _evict(expired)


def _bump(topic, change=None, commit=None, organisation=None, finished=False):
    global _sequence
    previous = version(topic)
    _sequence += 1
    _versions[topic] = _sequence
    finished_topic = None
    if change and change.get('id'):
        if change['scope'] == 'workspace' and change.get('job_id') and ':' not in topic:
            finished_topic = job_topic(topic, change['job_id'])
        elif (finished is True and change['scope'] == 'jobs' and not change.get('job_id')
              and topic == job_topic(_department(topic), change['id'])):
            finished_topic = topic
    entry = _Entry(previous, _sequence, change, commit, finished_topic)
    _changes.setdefault(topic, deque(maxlen=_history_size)).append(entry)
    if finished_topic and (batch := _events.pop(('finished', finished_topic), None)):
        batch.set()
    event = _events.pop(topic, None)
    if event:
        event.set()
    _hold(topic, organisation)


def _change(scope, id, job_id=None, *, delta=None, workspace=None, validation=None, health=None, fix_list_delta=None,
            command=None, writer_id=None, shared=False, edit=None):
    """`shared`: every planner of the department may read this rota. An edit's fields go out with that word only."""
    if scope is None:
        return None
    if delta is not None and scope == 'workspace' and shared:
        fields = _workspace_edit_fields({'delta': delta, 'workspace': workspace, 'validation': validation,
                                         'health': health, 'fix_list_delta': fix_list_delta})
        if fields:
            delta, workspace, validation, health, fix_list_delta = (
                fields.get('delta'), fields.get('workspace'), fields.get('validation'),
                fields.get('health'), fields.get('fix_list_delta'))
        else:
            delta = workspace = validation = health = fix_list_delta = None
    else:
        delta = workspace = validation = health = fix_list_delta = None
    try:
        value = LiveChange(scope=scope, id=id, job_id=job_id, delta=delta, workspace=workspace,
                           validation=validation, health=health, fix_list_delta=fix_list_delta,
                           edit=edit if scope == 'workspace' and shared else None).model_dump(mode='json')
        for key in ('job_id', *ROTA_FIELDS, 'command'):
            if value.get(key) is None:
                value.pop(key, None)
        if 'delta' in value or 'edit' in value:
            value['shared'] = True
        # Keep the exact client key only with its trusted writer. A legacy notification without a writer is untagged.
        if isinstance(command, str) and isinstance(writer_id, str) and writer_id:
            value.update(command=command, writer_id=writer_id)
        return value
    except ValidationError:
        return None


def changed(department_id, *, scope=None, id=None, job_id=None, delta=None, workspace=None, validation=None,
            health=None, fix_list_delta=None, command=None, writer_id=None, shared=False, commit=None,
            edit=None, organisation=None, finished=False):
    """Wake this process after commit; unknown scope requests the existing full refresh."""
    if not department_id:
        return
    loop, lifetime = _loop, _stop
    change = _change(scope, id, job_id, delta=delta, workspace=workspace, validation=validation,
                     health=health, fix_list_delta=fix_list_delta, command=command, writer_id=writer_id, shared=shared, edit=edit)
    commit = commit if isinstance(commit, str) and commit.isdecimal() else None
    organisation = organisation if isinstance(organisation, str) else None
    _schedule(loop, lifetime, _bump, department_id, change, commit, organisation, finished)
    # A generation workspace topic also wakes the coordinator's generation view,
    # while retaining the workspace-specific history and never touching staff's department topic.
    if department_id.startswith('generation:') and department_id.count(':') == 2:
        _schedule(loop, lifetime, _bump, department_id.rsplit(':', 1)[0], change, commit, organisation)


def receive(payload):
    """Accept scoped JSON and legacy department-only NOTIFYs during rolling upgrades."""
    try:
        value = json.loads(payload)
    except (TypeError, ValueError):
        changed(payload)
        return
    if isinstance(value, dict) and isinstance(value.get('department_id'), str):
        changed(value['department_id'], scope=value.get('scope'), id=value.get('id'), job_id=value.get('job_id'),
                delta=value.get('delta'), workspace=value.get('workspace'), validation=value.get('validation'),
                health=value.get('health'), fix_list_delta=value.get('fix_list_delta'), command=value.get('command'),
                writer_id=value.get('writer_id'), shared=value.get('shared') is True, commit=value.get('commit'),
                edit=value.get('edit'), organisation=value.get('organisation_id'), finished=value.get('finished'))
    elif isinstance(value, str):
        changed(value)
    else:
        _schedule(_loop, _stop, invalidate)


def invalidate():
    """A listener reconnect may have missed commits, even if a later notification is scoped."""
    global _sequence, _evicted_version
    # A stream between two waits may hold a topic nothing was heard on yet: its next named event must not look continuous.
    _sequence += 1
    _evicted_version = _sequence
    # Nobody goes on from before the gap, so every history starts again.
    for kept in (_evicted, _changes, _versions, _held):
        kept.clear()
    for topic in list(_events):
        if isinstance(topic, str):  # A gap wakes readers, but does not end a batch already collecting changes.
            _events.pop(topic).set()


def _hears(connected):
    global _deaf
    _deaf = not connected
    if connected:
        invalidate()


def detach(loop):
    global _loop, _draining, _history_size, _history_topics
    if _loop is loop:
        _stop.set()
        _loop = None
        _clear_history()
        _draining = None
        _history_size, _history_topics = Settings.live_history_size, Settings.live_history_topics


def begin_draining():
    """Wake API streams for process shutdown; the listener lifetime remains separate."""
    if _draining is not None:
        _draining.set()


def is_draining():
    return _draining is not None and _draining.is_set()


def activity(db, department_id):
    """The rota/request activity aggregate, also returned in command replies."""
    from sqlalchemy import Integer, and_, cast, func, or_, select
    from . import models as m
    tables = (m.Workspace, m.SwapRequest, m.RequestRecord, m.Availability, m.AvailabilityPattern, m.StaffWish)
    parts = [select((func.coalesce(func.sum(table.revision), 0) + func.count()).label("value")).where(
        table.department_id == department_id) for table in tables]
    # Audience and successful validation jobs can change a page without revising the request or rota.
    # Include them in the periodic pulse so a missed notification still refreshes the page.
    parts.append(select((func.coalesce(func.sum(m.Job.revision), 0) + func.count()).label("value")).where(
        m.Job.department_id == department_id, or_(m.Job.kind == "swap_audience",
            and_(m.Job.kind == "validation", m.Job.status == "succeeded"))))
    # A check a command ran itself leaves neither a revision nor a job, only its count (workspace_reads).
    from .services.read_projections import CANONICAL_AUDIENCE
    C = m.WorkspaceReadProjection
    parts.append(select(func.coalesce(func.sum(cast(C.stamp, Integer)), 0).label("value")).join(
        m.Workspace, m.Workspace.id == C.workspace_id).where(
            m.Workspace.department_id == department_id, C.audience == CANONICAL_AUDIENCE, C.kind == "direct_checks"))
    parts_union = parts[0].union_all(*parts[1:]).subquery("parts_union")
    return int(db.scalar(select(func.coalesce(func.sum(parts_union.c.value), 0)).select_from(parts_union)) or 0)


def signal(db, department_id, *, scope=None, id=None, job_id=None, delta=None, workspace=None, validation=None,
           health=None, fix_list_delta=None, command=None, writer_id=None, edit=None, finished=False):
    """Queue a compact committed notification on the reader topic for its place."""
    if not department_id:
        return
    if any(value is not None for value in (delta, validation, fix_list_delta)):
        from types import SimpleNamespace
        from .services.finding_privacy import redact_result
        redacted = redact_result(
            db, SimpleNamespace(department_id=department_id),
            {'delta': delta, 'validation': validation, 'fix_list_delta': fix_list_delta},
        )
        delta, validation, fix_list_delta = redacted['delta'], redacted['validation'], redacted['fix_list_delta']
    shared = False
    if delta is not None or edit is not None:
        from .services.workspace_access import open_to_planners
        shared = open_to_planners(db, department_id, id)
    change = _change(scope, id, job_id, delta=delta, workspace=workspace, validation=validation,
                     health=health, fix_list_delta=fix_list_delta, command=command, writer_id=writer_id, shared=shared, edit=edit)
    # Writers must name a contract scope. Legacy/unrecognised writes are
    # recovered by the periodic pulse; they must never publish an unknown
    # change that widens every reader's refresh.
    if change is None:
        return
    topic = job_topic(department_id, id) if scope == 'jobs' and id and not str(department_id).startswith('job:') else department_id
    if finished is True and scope == 'jobs':
        change['finished'] = True  # Private transport field, consumed by changed() on both backends.
    if db.bind.dialect.name != 'postgresql':
        db.info.setdefault('_live_changes', []).append((topic, change))
        return
    payload = json.dumps({'department_id': topic, **change}, separators=(',', ':'))
    # PostgreSQL NOTIFY's protocol limit is 8000 bytes, including its terminating byte and what NOTIFY adds.
    if len(payload.encode()) >= 7890:
        # Keep the wake-up when the bounded patch cannot fit; the reader then
        # reads the sessions it names, or the workspace as a whole.
        change = _change(scope, id, job_id, command=command, writer_id=writer_id, shared=shared, edit=edit)
        if change is None:
            return
        payload = json.dumps({'department_id': topic, **change}, separators=(',', ':'))
        if len(payload.encode()) >= 7890:
            return
    db.execute(NOTIFY, {'channel': CHANNEL, 'payload': payload, 'department': _department(topic)})


def announce(db, department_id, kind, payload=None, result=None, *, target_id=None):
    """Name what a command run on the host changed, as the command bus does for one from the app."""
    for change in command_changes(kind, payload, result, target_id=target_id) or ():
        signal(db, department_id, **change)


def _deduplicate(changes):
    # Keys are unique per writer. An equal key from another writer must retain a separate invalidation.
    def command_scope(change):
        return change['scope'], change.get('writer_id'), change.get('command')

    whole = {command_scope(change) for change in changes if change.get('id') is None}
    deduped = {}
    for change in changes:
        scope = command_scope(change)
        record_id = change.get('id')
        if record_id is None or scope not in whole:
            key = (*scope, record_id)
            # Keep the latest occurrence in order for per-reader deduplication after keys are removed.
            deduped[key] = _joined(deduped.pop(key, None), change)
    return list(deduped.values())


def changes_since(topics, seen, through=None):
    """Read the exact captured interval; gaps, evictions and unscoped writers return null."""
    if isinstance(topics, str):
        topics, seen = (topics,), (seen,)
        through = (through,) if through is not None else None
    through = through if through is not None else version(topics)
    changes = []
    for topic, start, end in zip(topics, seen, through):
        if start == end:
            continue
        ring = _changes.get(topic)
        if start > end or not ring or ring[0].previous > start:
            return None
        for row in ring:
            if start < row.number <= end:
                if row.change is None:
                    return None
                changes.append(row.change)
    return _deduplicate(changes)


def changes_for_reader(changes, identity_id):
    """Remove internal marks and give each reader only their own command keys, and an edit's fields only where the change
    says that every planner may read its rota (a server of an earlier version does not say so)."""
    return _deduplicate([
        {key: value for key, value in change.items()
         if key not in {'writer_id', 'shared'} and (key not in ROTA_FIELDS or change.get('shared') is True) and (key != 'command' or change.get('writer_id') == identity_id)}
        for change in changes
    ])


async def wait(department_id, seen, timeout):
    """Return on a subscribed change, process drain, or the session recheck deadline."""
    if version(department_id) != seen:
        return
    topics = department_id if isinstance(department_id, tuple) else (department_id,)
    await _wait_for_events(topics, timeout)


async def batch(topics, seen):
    """Coalesce for 300 ms unless a watched job finishes, even if progress started the batch."""
    jobs = {topic for topic in topics if topic.startswith('job:')}
    if not jobs:
        await asyncio.sleep(BATCH_SECONDS)
        return
    # It may already have arrived, including while the previous pulse was being read. Check and subscribe on
    # the same loop turn. Later progress cannot wake this wait or extend its deadline.
    for topic, start in zip(topics, seen, strict=True):
        for row in reversed(_changes.get(topic, ())):
            if row.number <= start:
                break
            if row.finished_topic in jobs:
                return
    await _wait_for_events([('finished', job) for job in jobs], BATCH_SECONDS)


async def _wait_for_events(topics, timeout):
    events = [_events.setdefault(topic, asyncio.Event()) for topic in topics]
    for event in events:
        _waiters[event] = _waiters.get(event, 0) + 1
    tasks = [asyncio.create_task(event.wait()) for event in events]
    if _draining is not None:
        tasks.append(asyncio.create_task(_draining.wait()))
    try:
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for topic, event in zip(topics, events, strict=True):
            remaining = _waiters.get(event, 1) - 1
            if remaining:
                _waiters[event] = remaining
            else:
                _waiters.pop(event, None)
                if _events.get(topic) is event:
                    _events.pop(topic, None)
        await asyncio.gather(*tasks, return_exceptions=True)


def listen(database_url):
    """One LISTEN connection per API process, reconnecting with backoff. PostgreSQL only."""
    if not database_url.startswith("postgresql"):
        return
    from sqlalchemy.engine import make_url
    import psycopg
    conninfo = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    loop, lifetime = _loop, _stop

    def run():
        delay = 1
        while not lifetime.is_set():
            try:
                with psycopg.connect(conninfo, autocommit=True) as conn:
                    conn.execute(f"LISTEN {CHANNEL}")
                    _schedule(loop, lifetime, _hears, True)
                    delay = 1
                    while not lifetime.is_set():
                        for note in conn.notifies(timeout=5):
                            _schedule(loop, lifetime, receive, note.payload)
            except Exception as exc:
                _schedule(loop, lifetime, _hears, False)
                log.warning("live_listener_reconnect", extra={"error_code": type(exc).__name__})
                lifetime.wait(delay)
                delay = min(delay * 2, 60)

    threading.Thread(target=run, name="live-listener", daemon=True).start()
