"""One history of the settings: who changed what, from what to what, when and why, newest first.

It only reads what each save already keeps. Three rules hold for every row:
- Who may read a section's history is who may save that section now: the same roles the command bus asks (`writers`).
- Only listed fields leave the server. A stored record can hold more than its settings page shows; what is not listed
  here (email settings, a secret, a key) is never compared or named.
- Only this department's changes, and for a setting its organisation's departments share (name and logo, sign-in, the
  organisation's own) the changes made from any of them, each named. Never one made in another organisation.
Where the value before was not kept, the row says the setting changed and gives no value."""
from functools import cached_property
import heapq
import hmac
from types import SimpleNamespace

from pydantic import ValidationError
from sqlalchemy import Integer, cast, func, literal, or_, select, tuple_, union_all

from apps.api import models as m
from apps.api.auth import purpose_key
from apps.api.errors import require
from apps.api.settings import Settings
from packages.contracts import schemas as s
from .access import can_edit_organisation_settings, may_change_shared_settings
from .display_settings import STORED_BEFORE_DEFAULTS, form_part
from .score_settings import scoring_part

# The command that saves each section. Sign-in is saved outside the command bus, by its own permission.
COMMANDS = {
    **dict.fromkeys(('auto_schedule', 'swaps', 'changes', 'reminders', 'department', 'ai'), 'department.settings'),
    **dict.fromkeys(('names', 'times_of_day', 'display'), 'department.display'),
    'organisation': 'organisation.settings', 'sign_in_sessions': 'department.sessions', 'scheduling_groups': 'planning.settings',
    'notifications': 'notification.policy.update', 'branding': 'branding.update',
    'ai_provider': 'ai_provider.enabled', 'integrations': 'integration.github.connect',
}
SIGN_IN_PERMISSION = 'access.installation_admin'

_DISPLAY, _BULK = 'display_settings', 'bulk_settings'
_DISPLAY_FIELDS = {
    'names': ('names_default', 'person_labels_enabled', 'person_label', 'properties', 'honorifics', 'name_particles',
              'ignore_al_prefix', 'avoid_duplicate_codes', 'tags'),
    'times_of_day': ('times_of_day',),
    'display': ('rule_catalogue',),
}
# Section -> field -> where a department snapshot holds it. A mapping found there is one field per leaf.
DEPARTMENT_FIELDS = {
    'department': {'department_name': ('name',), 'weekend_days': ('weekend_days',),
                   'operating_calendar_id': ('operating_calendar_id',),
                   'leave_reason_display': ('leave_reason_display',),
                   'print_min_scale': (_DISPLAY, 'print_min_scale'),
                   'offline_duties_ttl_hours': (_DISPLAY, 'offline_duties_ttl_hours')},
    'swaps': {key: (key,) for key in ('swap_kinds_allowed', 'swap_open_offers', 'swap_offer_window_days',
                                      'swap_open_offer_cap', 'swap_review_route_id', 'swap_auto_prepare',
                                      'swap_auto_publish')},
    'changes': {'policy_retire_approvals_required': ('policy_retire_approvals_required',),
                **{key: (_DISPLAY, key) for key in s.PUBLISHED_CHANGE_DEFAULTS},
                **{key: (_BULK, key) for key in s.BulkSettings.model_fields}},
    'reminders': {key: (key,) for key in ('announcement_send_time', 'announcement_auto_reminder_days',
                                          'announcement_reminder_interval_hours', 'event_horizon_days',
                                          'event_receipt_window_days', 'cover_alert_lead_hours')},
    'ai': {key: (key,) for key in ('agent_access_enabled', 'score_check_enabled')},
    'sign_in_sessions': {'idle_minutes': ('session_idle_minutes',), 'idle_unlimited': ('session_idle_unlimited',),
                         'max_hours': ('session_max_hours',), 'max_unlimited': ('session_max_unlimited',),
                         'agent_idle_days': ('agent_idle_days',), 'agent_max_days': ('agent_max_days',)},
    **{section: {key: (_DISPLAY, key) for key in fields} for section, fields in _DISPLAY_FIELDS.items()},
    'auto_schedule': {**{key: ('generation_defaults', key) for key in s.GenerationOptions.model_fields},
                      'extension_minutes': (_DISPLAY, 'generation_controls', 'extension_minutes'),
                      'wishes': ('wish_settings', 'types'), 'animation': (_DISPLAY, 'autoschedule_animation')},
}
DEPARTMENT_FIELDS['display'] |= {key: (_DISPLAY, 'whereabouts', key) for key in s.WhereaboutsSettings.model_fields}
ORGANISATION_FIELDS = {'organisation_name': 'name', 'timezone': 'timezone', 'week_start': 'week_start',
                       'share_people_between_departments': 'share_people_between_departments'}
# Kinds whose snapshot is the whole department, on one counter; a save made through one of them can touch only these.
DEPARTMENT_KINDS = {
    'department_settings': ('department', 'swaps', 'changes', 'reminders', 'ai', 'auto_schedule'),
    'department_bulk_settings': ('changes',), 'department_display': tuple(_DISPLAY_FIELDS),
    'department_sessions': ('sign_in_sessions',), 'department_agent_sessions': ('sign_in_sessions',),
}
# Where a department snapshot holds what a version of its own table holds.
SNAPSHOT_KEY = {m.DisplaySettingsVersion: _DISPLAY, m.ScoreSettingsVersion: 'generation_defaults'}
BRANDING_FIELDS = ('app_name', 'short_name', 'institution_name', 'emblem_alt', 'wordmark_alt', 'icon_background')
AI_FIELDS = {'ai_provider.enabled': 'ai_enabled', 'ai_provider.save': 'provider', 'ai_provider.key': 'api_key',
             'ai_provider.delete': 'provider_deleted', 'ai_provider.restore': 'provider_restored'}
GITHUB_FIELDS = {'integration.github.connect': 'github_connected', 'integration.github.disconnect': 'github_disconnected'}
SIGN_IN_ACTIONS = ('auth.config.update', 'auth.config.undo', 'auth.config.reset')
SECTIONS = ('auto_schedule', 'scheduling_groups', 'swaps', 'changes', 'names', 'times_of_day', 'notifications', 'reminders',
            'organisation', 'department', 'branding', 'display', 'sign_in', 'sign_in_sessions', 'integrations', 'ai', 'ai_provider')
# One request looks at this many saves at most; the cursor goes on from there, so a long history stays quick.
SCAN, BATCH = 300, 50
_ABSENT = object()


def writers(section):
    """The roles that may save this section now, from the rule its own save is checked by."""
    if section == 'sign_in':
        return s.PERMISSIONS[SIGN_IN_PERMISSION]
    from ..commands import command_roles
    return command_roles(SimpleNamespace(kind=COMMANDS[section], payload={}))


def readable(db, actor):
    # A connected agent changes no setting, so it reads no settings history either.
    if actor.agent_grant_id:
        return []
    if actor.permits(*s.SYSTEM_ROLES):
        shared = True
    elif not actor.permits(s.INSTALLATION_ADMIN_ROLE):
        shared = False
    else:
        shared = may_change_shared_settings(db, actor)
    return [section for section in SECTIONS if actor.permits(*writers(section)) and (shared or section not in ('branding', 'sign_in'))]


def _at(value, path):
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return _ABSENT
        value = value[key]
    return value


def _leaves(key, value):
    if isinstance(value, dict):
        return {name: leaf for part, inner in value.items() for name, leaf in _leaves(f'{key}.{part}', inner).items()}
    return {key: value}


def _defaults():
    """What a field that was never saved means. Bulk limits are left out: theirs is the deployment's."""
    whereabouts = s.WhereaboutsSettings().model_dump(mode='json')
    display = {key: field.get_default(call_default_factory=True) for key, field in s.DisplaySettingsInput.model_fields.items()
               if not field.is_required()}
    return {'generation_defaults': s.GenerationOptions().model_dump(mode='json'),
            'wish_settings': s.WishSettings().model_dump(mode='json'),
            _DISPLAY: {**display, **s.PUBLISHED_CHANGE_DEFAULTS, **STORED_BEFORE_DEFAULTS, 'whereabouts': whereabouts,
                       'times_of_day': list(s.TIMES_OF_DAY_DEFAULTS), 'print_min_scale': s.PRINT_MIN_SCALE_DEFAULT,
                       'offline_duties_ttl_hours': s.OFFLINE_DUTIES_TTL_HOURS_DEFAULT,
                       'generation_controls': s.GenerationControls().model_dump(mode='json'),
                       'autoschedule_animation': s.AutoscheduleAnimationSettings().model_dump(mode='json')}}


def _changes(section, before, after, defaults=None):
    """Fields that differ, in the listed order. An absent value was the default: it is left out of the change, and a
    default that was only written down is no change."""
    found = []
    for key in dict.fromkeys([*before, *after]):
        was, now, usual = (side.get(key, _ABSENT) for side in (before, after, defaults or {}))
        if was == now or (was is _ABSENT and now == usual) or (now is _ABSENT and was == usual):
            continue
        found.append({'section': section, 'field': key, 'known': True, **({} if was is _ABSENT else {'was': was}),
                      **({} if now is _ABSENT else {'now': now})})
    return found


def _department_changes(older, newer, sections, defaults):
    found = []
    for section in SECTIONS:
        if section not in sections or not (fields := DEPARTMENT_FIELDS.get(section)):
            continue
        before, after, usual = {}, {}, {}
        for key, path in fields.items():
            was, now = _at(older, path), _at(newer, path)
            if was == now:
                continue
            if was is not _ABSENT:
                before.update(_leaves(key, was))
            if now is not _ABSENT:
                after.update(_leaves(key, now))
            if (default := _at(defaults, path)) is not _ABSENT:
                usual.update(_leaves(key, default))
        # Compare the whole section so newly added leaves still follow all previously saved ones.
        if before or after:
            found += _changes(section, before, after, usual)
    return found


def _changed(section, *fields):
    return [{'section': section, 'field': field, 'known': False} for field in fields]


def _entry(row, changes, **more):
    return {'id': row.id, 'at': row.created_at, 'actor_id': row.actor_id, 'reason': row.reason, 'changes': changes, **more}


def _spot(model):
    """A saved row's place in the order: when, then its revision (the audit log has its insertion order instead), then id.
    Two saves in one instant so stay in the order they were made."""
    place = (func.coalesce(model.seq, 0) if model is m.AuditEvent else model.object_revision if model is m.DefinitionHistory
             else model.revision)
    return model.created_at, place, model.id


def _place(found):
    """Where a page goes on: a save of this very list, or no place at all."""
    require(found is not None, 'INVALID_CURSOR', 'Open the history again')
    return found


def _max_revision_query(model, actor, *, kinds=(), object_id=None, shared=False):
    """The highest revision for a revision-numbered source, using the same index shape as `_by_revision`."""
    number = model.object_revision if model is m.DefinitionHistory else model.revision
    department = m.Department
    home = department.organisation_id == actor.organisation_id if shared else department.id == actor.department_id
    scopes = [(model.kind == kind, model.object_id == object_id) for kind in kinds] or [()]
    tops = union_all(*(select(select(number).where(model.department_id == department.id, *scope)
                              .order_by(number.desc()).limit(1).correlate(department).scalar_subquery().label('top')).where(home)
                       for scope in scopes)).subquery()
    return select(func.max(tops.c.top))


def _by_revision(db, model, actor, start, *, kinds=(), object_id=None, shared=False, initial_top=_ABSENT, initial=None):
    """(its spot, row, the row saved before it) newest first from the save `start`, for saves numbered by one counter:
    this department's, or with `shared` any of its organisation's. Read down the table's unique key (department, kind,
    object, revision), a window of BATCH revisions at a time, so a page costs the same however long the history is."""
    number = model.object_revision if model is m.DefinitionHistory else model.revision
    department = m.Department
    home = department.organisation_id == actor.organisation_id if shared else department.id == actor.department_id
    scopes = [(model.kind == kind, model.object_id == object_id) for kind in kinds] or [()]
    here = (_here(model, actor) if shared else model.department_id == actor.department_id,
            *((model.kind.in_(kinds), model.object_id == object_id) if kinds else ()))

    def newest(below):
        """The last revision before `below`: one entry of the key for each kind and department."""
        tops = union_all(*(select(select(number).where(model.department_id == department.id, *scope,
                                                       *(() if below is None else (number < below,)))
                                  .order_by(number.desc()).limit(1).correlate(department).scalar_subquery().label('top')).where(home)
                           for scope in scopes)).subquery()
        return select(func.max(tops.c.top))

    held, below = None, None if start is None else _place(db.scalar(select(number).where(*here, model.id == start))) + 1
    if start is None and initial:
        for row in initial:
            if held is not None:
                yield *held, row
            held = (row.created_at, getattr(row, number.key), row.id), row
        if len(initial) < BATCH:
            yield *held, None
            return
        below = getattr(initial[-1], number.key)
    first_window = start is None and initial_top is not _ABSENT and not initial
    while below is None or below > 1:
        top, first_window = (initial_top, False) if first_window else (db.scalar(newest(below)), False)
        if top is None:
            break
        below = top - BATCH + 1
        for row in db.scalars(select(model).where(*here, number <= top, number >= below).order_by(number.desc())).all():
            if held is not None:
                yield *held, row
            held = (row.created_at, getattr(row, number.key), row.id), row
    if held is not None:
        yield *held, None


class _Max:
    """Reverse comparison so `heapq` pops the newest `(created_at, ...)` first."""
    __slots__ = ('key',)

    def __init__(self, key):
        self.key = key

    def __lt__(self, other):
        return self.key > other.key


def _target_match(column, target):
    return column.is_(None) if target is None else column == target


def _targets_match(column, targets):
    non_null = [target for target in targets if target is not None]
    has_null = any(target is None for target in targets)
    if non_null and has_null:
        return or_(column.in_(non_null), column.is_(None))
    if non_null:
        return column == non_null[0] if len(non_null) == 1 else column.in_(non_null)
    return column.is_(None)


class _AuditStream:
    """One `(department, target, action)` slice of `audit_events`, walked newest-first down
    `ix_audit_events_target_action_at` in bounded batches.

    Normal batches use `ORDER BY created_at DESC LIMIT size` with no sort. A batch boundary timestamp is left for the
    next batch so a tie group is never split; if `size` or more rows share one timestamp (or at the cursor's timestamp),
    that single timestamp is stepped by `(seq, id)`."""

    __slots__ = ('db', 'base', 'place', 'size', 'mode', 'ceiling', 'tie_at', 'tie_bound', 'upper_at', 'buf', 'done')

    def __init__(self, db, department_id, target, action, max_at, size, start_spot=None):
        event = m.AuditEvent
        self.db = db
        self.place = func.coalesce(event.seq, 0)
        self.base = select(event, self.place).where(
            event.department_id == department_id,
            _target_match(event.target_id, target),
            event.action == action,
        )
        self.size = size
        self.upper_at = max_at
        self.buf = []
        self.done = False
        if start_spot is not None and max_at == start_spot[0]:
            self.mode = 'tie'
            self.tie_at = start_spot[0]
            self.tie_bound = ('<=', (start_spot[1], start_spot[2]))
            self.ceiling = None
        else:
            self.mode = 'range'
            self.ceiling = ('<=', max_at)
            self.tie_at = None
            self.tie_bound = None

    def fill(self):
        event = m.AuditEvent
        while not self.buf and not self.done:
            size = self.size
            if self.mode == 'tie':
                query = self.base.where(event.created_at == self.tie_at)
                if self.tie_bound is not None:
                    op, bound = self.tie_bound
                    pair = tuple_(self.place, event.id)
                    query = query.where(pair <= bound if op == '<=' else pair < bound)
                rows = self.db.execute(query.order_by(self.place.desc(), event.id.desc()).limit(size)).all()
                self.buf = [((row.created_at, place, row.id), row) for row, place in reversed(rows)]
                if len(rows) == size:
                    last_row, last_place = rows[-1]
                    self.tie_bound = ('<', (last_place, last_row.id))
                    self.upper_at = self.tie_at
                else:
                    self.mode = 'range'
                    self.ceiling = ('<', self.tie_at)
                    self.upper_at = self.tie_at
                    self.tie_at = self.tie_bound = None
            else:
                op, ts = self.ceiling
                query = self.base.where(event.created_at <= ts if op == '<=' else event.created_at < ts)
                rows = self.db.execute(query.order_by(event.created_at.desc()).limit(size)).all()
                if not rows:
                    self.done = True
                    return
                if len(rows) < size:
                    self.buf = sorted((((row.created_at, place, row.id), row) for row, place in rows), key=lambda item: item[0])
                    self.done = True
                elif rows[0][0].created_at == rows[-1][0].created_at:
                    self.mode = 'tie'
                    self.tie_at = rows[0][0].created_at
                    self.tie_bound = None
                    self.upper_at = self.tie_at
                else:
                    tail_at = rows[-1][0].created_at
                    kept = [((row.created_at, place, row.id), row) for row, place in rows if row.created_at > tail_at]
                    self.buf = sorted(kept, key=lambda item: item[0])
                    self.ceiling = ('<=', tail_at)
                    self.upper_at = tail_at
        if self.buf:
            self.size = min(BATCH, max(self.size * 2, self.size + 1))


def _readable(part):
    """`part` of a stored definition, or None where it is not valid as settings are read today: nothing is matched with it
    and nothing goes back to it."""
    def read(definition):
        try:
            return part(definition)
        except ValidationError:
            return None
    return read


_scoring, _display = _readable(scoring_part), _readable(form_part)


class _Versions:
    """The versions a department's snapshots were saved with, read by revision as the page goes back. A save is matched
    with its version by what both hold, never by time alone: a clock that was set back can not name a neighbour. Among
    versions that hold the same, the last one before the save's record is taken; any of them brings back the same settings.

    `part` is what a restore of them brings back, `now` that part of what is in force."""

    def __init__(self, db, model, department_id, part, now, settings=lambda definition: definition or {}, *, initial=None):
        self.db, self.model, self.of, self.part, self.now, self.settings = db, model, model.department_id == department_id, part, now, settings
        self.key, self.created = model.revision, model.created_at
        self.query = select(model.id, model.previous_id, model.revision, model.created_at, model.definition).where(self.of)
        self.held = ([(row, self.settings(row.definition)) for row in initial] if initial is not None
                     else self._below(None))
        self.sought = False
        self.top = self.held
        self.latest = self.held[0][0] if self.held else None
        self.settled = False  # whether the latest change is among the saves read so far

    @cached_property
    def lately(self):
        """The newest versions that hold what is in force, and whether that is all of them down to the last change: then
        the last of them brought it."""
        held = []
        for row, _ in self.top:
            if self.part(row.definition) != self.now:
                return held, True
            held.append(row)
        return held, len(self.top) < BATCH

    def way_back(self, was, part, version, first, *, save=None):
        """What a save offers: (the version it made, whether it is the latest change, to be taken back), or None. `was` and
        `part` are what it found and left behind, `first` whether the newest save of all was read. No version: not found.

        Saves are read newest first, so the first change that left what is in force is the latest one, and the order of
        the versions says which it made, whatever the clock said. Undo is offered only if it brings back what the save
        found. Where the newest versions do not reach that far, the save's own is offered instead: it changes nothing."""
        if part != self.now:
            self.settled = True
            return version if part is not None else None, False
        if self.settled or was == part:
            return None
        self.settled = True
        held, complete = self.lately
        if not first:
            if version is None:
                return None
            # A version row identifies itself. A department snapshot can match several versions of the same
            # settings, so only the department's save order can tell whether a later change was skipped.
            if (save is None or not complete) and version.id not in {row.id for row in held}:
                return None if complete else (version, False)
            if save is not None and held and not self._unchanged_since(save):
                return None
        brought = held[-1] if complete and held else None if complete else version
        if brought and was is not None and self._before(brought) == was:
            return brought, True
        return None if complete and version else (version, False)

    def _unchanged_since(self, save):
        """Check skipped saves of the one kind that can change this part. A legacy score cursor carries no
        evidence about earlier pages, so replay at most one page's scan budget in indexed batches."""
        h = m.DefinitionHistory
        query = select(h.object_revision, h.snapshot[SNAPSHOT_KEY[self.model]]).where(
            h.department_id == save.department_id, h.kind == save.kind, h.object_id == save.object_id,
            h.object_revision > save.object_revision).order_by(h.object_revision.desc())
        budget = SCAN if self.model is m.ScoreSettingsVersion else BATCH
        below = None
        while budget:
            size = min(budget, BATCH)
            window = query if below is None else query.where(h.object_revision < below)
            newer = self.db.execute(window.limit(size)).all()
            if any(self.part(value) != self.now for _, value in newer):
                return False
            if len(newer) < size or newer[-1][0] == save.object_revision + 1:
                return True
            below = newer[-1][0]
            budget -= size
        # Many unrelated saves (such as swaps) can share the same kind. A complete version history can
        # still prove the change unique, even when the skipped snapshots would not fit in one window.
        held, _ = self.lately
        return self.latest.revision == len(self.top) and all(
            self.part(row.definition) != self.now for row, _ in self.top[len(held):])

    def _before(self, version):
        """What the version before this one holds; None where there is none, or it is not valid today."""
        if version.previous_id is None:
            return None
        near = {row.id: row.definition for row, _ in (*self.top, *self.held)}
        return self.part(near[version.previous_id] if version.previous_id in near else self.db.scalar(
            select(self.model.definition).where(self.of, self.model.id == version.previous_id).limit(1)))

    def _below(self, revision, count=1):
        query = self.query if revision is None else self.query.where(self.key < revision)
        return [(row, self.settings(row.definition)) for row in
                self.db.execute(query.order_by(self.key.desc()).limit(count * BATCH)).all()]

    def made_by(self, settings, moment):
        """The version that holds exactly the settings a save left behind, or None: then nothing is offered for it."""
        if settings is None or not self.held:
            return None
        far = self.held[-1][0].created_at > moment  # a cursor far back: go there, not through all between
        for way in (self._near, self._held, self._further) if far else (self._held, self._further, self._near):
            window = way(moment)
            if found := [row for row, held in window if held == settings]:
                # The next save may be far from this one again: other pages save into the same table.
                self.held, self.sought = window, False
                # A save writes its version first, then its record: its own is the last one not after that.
                return min(found, key=lambda row: (row.created_at > moment, abs(row.created_at - moment), row.revision))
        return None

    def _held(self, _):
        return self.held

    def _further(self, _):
        """One batch more, down from the held ones; three at most are kept."""
        return [*self.held[-2 * BATCH:], *self._below(self.held[-1][0].revision)]

    def _near(self, moment):
        """A batch on either side of where the clock says the save was, and the newest versions: after a clock was set back
        its own is one of those. Not again until a save is found."""
        if self.sought:
            return []
        self.sought = True
        near = self._below(self._first_after(moment, self.latest.revision + 1) + BATCH, 2)
        return [*(pair for pair in self.top if not near or pair[0].revision > near[0][0].revision), *near]

    def _first_after(self, moment, revision):
        """The oldest revision newer than a save, by halving: few one-row reads on the revision's index, however many
        versions a cursor skips."""
        low, high = 0, revision
        while high - low > 1:
            middle = (low + high) // 2
            created = self.db.scalar(select(self.created).where(self.of, self.key <= middle).order_by(self.key.desc()).limit(1))
            low, high = (low, middle) if created is not None and created > moment else (middle, high)
        return high


def _current(db, model, department_id):
    return db.scalar(select(model).where(model.department_id == department_id).order_by(model.revision.desc()).limit(1))


def _restore(kind, version, latest, expected_revision, *, target_id=None, **payload):
    """The restore this setting already has: the `latest` change goes back to the version before it, an older save comes back."""
    return {'kind': kind, 'latest': latest, 'expected_revision': expected_revision,
            'payload': {'version_id': version.previous_id if latest else version.id, **payload}, 'target_id': target_id}


def _way_back(kept, row, older, first, kind, **more):
    """What a save that is a version of its own offers."""
    version, latest = kept.way_back(kept.part(older.definition if older else {}), kept.part(row.definition), row, first) or (None, False)
    return version and _restore(kind, version, latest, kept.latest.revision, **more)


def _changes_score(changes):
    return any(change['field'].startswith(('scoring.weights', 'scoring.strengths')) for change in changes)


def _department(db, actor, sections, start, *, probe=_ABSENT, score_head=None):
    asked = set(sections) & set(DEPARTMENT_FIELDS)
    if not asked or (start is None and probe is None):
        return
    kinds = [kind for kind, touches in DEPARTMENT_KINDS.items() if asked & set(touches)]
    h, department, defaults = m.DefinitionHistory, None, _defaults()

    def current_department():
        nonlocal department
        if department is None:
            department = db.get(m.Department, actor.department_id)
        return department

    versions = {}

    def kept_of(model, *how):
        if model not in versions:
            part = how[0]
            versions[model] = _Versions(db, model, actor.department_id, part, part(getattr(current_department(), SNAPSHOT_KEY[model])), *how[1:])
        return versions[model]

    def version_of(row, kept):
        """The version this save made."""
        return kept.made_by(kept.settings(row.snapshot.get(SNAPSHOT_KEY[kept.model])), row.created_at)

    def back(kind, before, row, version, kept, expected_revision):
        was, part = (kept.part(side.get(SNAPSHOT_KEY[kept.model])) for side in (before, row.snapshot))
        first = start is None or (kept.model is m.ScoreSettingsVersion and kept.latest is not None
                                  and kept.latest.revision == score_head)
        if (offer := kept.way_back(was, part, version, first, save=row)) is None:
            return {}
        return {'undo': _restore(kind, *offer, expected_revision, target_id=current_department().id)} if offer[0] else {'no_restore': True}

    # Every kind shares the department's counter, so the save before may be of another kind: all are read.
    for spot, row, older in _by_revision(db, h, actor, start, kinds=tuple(DEPARTMENT_KINDS), object_id=actor.department_id,
                                         initial_top=probe):
        if row.kind not in kinds:
            yield spot, None
            continue
        touched = asked & set(DEPARTMENT_KINDS[row.kind])
        kept = kept_of(m.DisplaySettingsVersion, _display) if row.kind == 'department_display' else None
        display = version_of(row, kept) if kept else None
        before = older.snapshot if older else None
        if before is None and display and display.previous_id:
            before = {_DISPLAY: db.get(m.DisplaySettingsVersion, display.previous_id).definition}  # its own versions go further back
        if before is None:
            # Only the result of the first kept save is known, not what it changed. A department's own creation is one.
            yield spot, _entry(row, [], first=True)
            continue
        changes = _department_changes(before, row.snapshot, touched, defaults)
        entry = _entry(row, changes)
        if row.kind == 'department_display':
            offer = back('department.display.restore', before, row, display, kept, current_department().revision)
            entry |= offer if changes else {}  # a change of another section counts for the order only
        elif _changes_score(changes):
            kept = kept_of(m.ScoreSettingsVersion, _scoring, _scoring)
            entry |= back('score.settings.rollback', before, row, version_of(row, kept), kept, kept.latest.revision if kept.latest else None)
        yield spot, entry


def _here(model, actor):
    """Rows of this organisation, whichever department saved them: a setting they share may come from any of them."""
    return model.department_id.in_(select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id))


def _elsewhere(actor, row):
    """The other department a shared setting was saved from, named with the page (_name_references)."""
    return None if row.department_id == actor.department_id else row.department_id


def _organisation(db, actor, sections, start, *, probe=_ABSENT):
    if 'organisation' not in sections or (start is None and probe is None) or not can_edit_organisation_settings(db, actor):
        return
    for spot, row, older in _by_revision(db, m.DefinitionHistory, actor, start, kinds=('organisation_settings',),
                                         object_id=actor.organisation_id, shared=True, initial_top=probe):
        if older is None or older.object_revision != row.object_revision - 1:
            # The save before was not kept: what this one changed is not known.
            changes = _changed('organisation', 'organisation')
        else:
            changes = _changes('organisation', *({key: source.snapshot[name] for key, name in ORGANISATION_FIELDS.items()
                                                  if name in source.snapshot} for source in (older, row)))
            # Each save keeps its own before: the save beside it may come from a release that did not know these settings.
            before, after = (row.snapshot.get(name) for name in ('settings_before', 'settings'))
            if after is not None:
                changes += _changes('organisation', before or {}, after, s.OrganisationSettings().model_dump(mode='json'))
        yield spot, _entry(row, changes, department=_elsewhere(actor, row))


def _between(section, before, after):
    """What a save changed between two versions as read today; one that is not valid today (None) shows no values."""
    return _changed(section, section) if before is None or after is None else _changes(section, before, after)


def _versions(db, actor, model, start, build, *, initial=None):
    for spot, row, older in _by_revision(db, model, actor, start, initial=initial):
        yield spot, build(row, older)


def _notifications(db, actor, sections, start, *, probe=_ABSENT):
    if 'notifications' not in sections or (start is None and probe is None):
        return
    from . import pwa
    model = m.NotificationPolicyVersion
    fields = ('push_enabled', 'lock_screen_detail', 'duty_reminder_range', 'event_defaults')

    def side(definition):
        # What the page itself shows: the policy's own defaults filled in, and no reminder setting before its release.
        value = pwa.public_policy(s.NotificationPolicy.model_validate(definition).model_dump(mode='json'), None)
        value['event_defaults'] = {key: {name: channel for name, channel in event.items() if name in {'push', 'email', 'urgency'}}
                                   for key, event in (value.get('event_defaults') or {}).items() if key in value['events']}
        return {name: leaf for key in fields if key in value for name, leaf in _leaves(key, value[key]).items()}

    shown = _readable(side)
    initial = list(db.scalars(select(model).where(model.department_id == actor.department_id)
                              .order_by(model.revision.desc()).limit(BATCH)))
    if not initial:
        return
    # Its Undo keeps the reminder settings in force, so it brings back all but those.
    part = _readable(lambda definition: side(pwa.without_reminder(model, definition)))
    kept = _Versions(db, model, actor.department_id, part, part(initial[0].definition), initial=initial)

    def build(row, older):
        return _entry(row, _between('notifications', shown(older.definition), shown(row.definition)), undo=_way_back(
            kept, row, older, start is None, 'notification.policy.undo', department_id=actor.department_id)) if older else None
    yield from _versions(db, actor, model, start, build, initial=initial)


def _planning(db, actor, sections, start, *, probe=_ABSENT):
    if 'scheduling_groups' not in sections or (start is None and probe is None):
        return
    model = m.PlanningSettingsVersion
    initial = list(db.scalars(select(model).where(model.department_id == actor.department_id)
                              .order_by(model.revision.desc()).limit(BATCH)))
    if not initial:
        return

    def whole(definition):
        return s.PlanningSettingsDefinition.model_validate(definition).model_dump(mode='json')
    part = _readable(whole)
    kept = _Versions(db, model, actor.department_id, part, part(initial[0].definition), initial=initial)

    def build(row, older):
        return _entry(row, _between('scheduling_groups', part(older.definition if older else {}), part(row.definition)),
                      undo=_way_back(kept, row, older, start is None, 'planning.settings.rollback'))
    yield from _versions(db, actor, model, start, build, initial=initial)


def _branding(db, actor, sections, start, *, probe=_ABSENT):
    if 'branding' not in sections or (start is None and probe is None):
        return
    live = db.get(m.ApplicationBranding, 'application')
    # Each snapshot keeps the values before it too, so another organisation's save in between is never needed or named.
    for spot, row, _ in _by_revision(db, m.DefinitionHistory, actor, start, kinds=('application_branding',),
                                     object_id='application', shared=True, initial_top=probe):
        after, before = row.snapshot.get('data') or {}, row.snapshot.get('previous')
        if before is None:
            yield spot, None
            continue
        changes = _changes('branding', *({key: side[key] for key in BRANDING_FIELDS if key in side} for side in (before, after)))
        changes += _changed('branding', *(name for name in ('emblem', 'wordmark')
                                          if before.get(f'{name}_image_id') != after.get(f'{name}_image_id')))
        last = live is not None and live.previous is not None and live.revision == row.object_revision
        yield spot, _entry(row, changes, department=_elsewhere(actor, row), undo={
            'kind': 'branding.undo', 'latest': True, 'expected_revision': live.revision, 'payload': {}, 'target_id': None} if last else None)


def _audited(db, actor, start, actions, targets, build, *, shared=False):
    """Saves that kept no values: the audit log holds who, when, why and which command. Walk each
    `(department, target, action)` slice down `ix_audit_events_target_action_at` in bounded batches and merge newest
    first, so a page costs the same however long the audit log is."""
    event, department = m.AuditEvent, m.Department
    actions, targets = tuple(dict.fromkeys(actions)), tuple(dict.fromkeys(targets))
    scopes = [(target, action) for target in targets for action in actions]
    if not scopes:
        return
    here = _here(event, actor) if shared else event.department_id == actor.department_id
    start_spot = None
    if start is not None:
        spot = _spot(event)
        start_spot = tuple(_place(db.execute(
            select(*spot).where(here, event.action.in_(actions), _targets_match(event.target_id, targets), event.id == start)
        ).one_or_none()))
    home = department.organisation_id == actor.organisation_id if shared else department.id == actor.department_id
    start_at = None if start_spot is None else start_spot[0]
    branches = [
        select(
            department.id.label('department_id'),
            literal(index).label('scope_index'),
            select(event.created_at)
            .where(
                event.department_id == department.id,
                _target_match(event.target_id, target),
                event.action == action,
                *(() if start_at is None else (event.created_at <= start_at,)),
            )
            .order_by(event.created_at.desc())
            .limit(1)
            .correlate(department)
            .scalar_subquery()
            .label('top'),
        ).where(home)
        for index, (target, action) in enumerate(scopes)
    ]
    tops = (branches[0] if len(branches) == 1 else union_all(*branches)).subquery()
    active = db.execute(
        select(tops.c.department_id, tops.c.scope_index, tops.c.top)
        .where(tops.c.top.is_not(None))
    ).all()
    if not active:
        return
    initial_size = min(BATCH, max(2, BATCH // len(active)))
    streams = [
        _AuditStream(db, dept_id, *scopes[scope_index], max_at, initial_size, start_spot)
        for dept_id, scope_index, max_at in active
    ]
    heap = [_Max((stream.upper_at, 1, index)) for index, stream in enumerate(streams)]
    heapq.heapify(heap)
    while heap:
        top = heapq.heappop(heap).key
        index = top[-1]
        stream = streams[index]
        if top[1] == 1:
            stream.fill()
            if stream.buf:
                spot = stream.buf[-1][0]
                heapq.heappush(heap, _Max((spot[0], 0, spot[1], spot[2], index)))
        else:
            spot, row = stream.buf.pop()
            if stream.buf:
                nxt = stream.buf[-1][0]
                heapq.heappush(heap, _Max((nxt[0], 0, nxt[1], nxt[2], index)))
            elif not stream.done:
                heapq.heappush(heap, _Max((stream.upper_at, 1, index)))
            yield spot, build(row)


def _sign_in(db, actor, sections, start, *, probe=_ABSENT):
    if 'sign_in' not in sections or (start is None and probe is None):
        return
    live = db.scalar(select(m.AuthConfiguration.revision))

    def build(row):
        detail = row.detail or {}
        fields = [key for key in s.AuthSettings.model_fields if key in (detail.get('changed_fields') or [])]
        return _entry(row, _changed('sign_in', *fields, *(['client_secret'] if detail.get('client_secret_changed') else [])),
                      department=_elsewhere(actor, row), undo={
                          'kind': 'auth.config.undo', 'latest': True, 'expected_revision': live, 'payload': {}, 'target_id': None}
                      if live is not None and detail.get('revision') == live else None)  # its own Undo: the latest save only
    yield from _audited(db, actor, start, SIGN_IN_ACTIONS, ('environment',), build, shared=True)


def _ai_provider(db, actor, sections, start, *, probe=_ABSENT):
    if 'ai_provider' not in sections or (start is None and probe is None):
        return
    model = m.AiProviderProfile
    names = {row.id: row for row in db.execute(select(model.id, model.name, model.revision, model.archived_at).where(
        model.department_id == actor.department_id))}

    def build(row):
        about = names.get(row.target_id)
        # A deleted provider can come back, from the delete that archived it (an older one was restored since).
        gone = about and row.action == 'ai_provider.delete' and about.archived_at and about.archived_at <= row.created_at
        return _entry(row, [{**change, **({'about': about.name} if about else {})} for change in _changed('ai_provider', AI_FIELDS[row.action])],
                      undo={'kind': 'ai_provider.restore', 'latest': True, 'expected_revision': about.revision, 'payload': {},
                            'target_id': about.id} if gone else None)
    yield from _audited(db, actor, start, tuple(AI_FIELDS), (*names, actor.department_id, None), build)


def _integrations(db, actor, sections, start, *, probe=_ABSENT):
    if 'integrations' not in sections or (start is None and probe is None):
        return
    yield from _audited(db, actor, start, tuple(GITHUB_FIELDS), (None,),
                        lambda row: _entry(row, _changed('integrations', GITHUB_FIELDS[row.action])))


SOURCES = (_department, _organisation, _notifications, _planning, _branding, _sign_in, _ai_provider, _integrations)
_SCORE_HEAD = -1  # extra probe, not a separate history stream


def _has_audit_query(actor, actions, *, target=_ABSENT, shared=False):
    """Whether any matching audit event exists, using the same per-(department, action) index shape as `_audited`."""
    event, department = m.AuditEvent, m.Department
    home = department.organisation_id == actor.organisation_id if shared else department.id == actor.department_id
    target_filter = () if target is _ABSENT else (_target_match(event.target_id, target),)
    arms = [
        select(
            select(literal(1))
            .where(event.department_id == department.id, event.action == action, *target_filter)
            .order_by(event.created_at.desc())
            .limit(1)
            .correlate(department)
            .scalar_subquery()
            .label('hit')
        ).where(home)
        for action in actions
    ]
    hits = (arms[0] if len(arms) == 1 else union_all(*arms)).subquery()
    return select(func.max(hits.c.hit))


def _probe_sources(db, actor, sections, starts):
    """Discover which `start is None` sources hold any rows (and top revisions) in one round trip."""
    section_set = set(sections)
    probes = (
        (0, bool(section_set & set(DEPARTMENT_FIELDS)),
         lambda: _max_revision_query(m.DefinitionHistory, actor, kinds=tuple(DEPARTMENT_KINDS), object_id=actor.department_id)),
        (1, 'organisation' in section_set,
         lambda: _max_revision_query(m.DefinitionHistory, actor, kinds=('organisation_settings',), object_id=actor.organisation_id, shared=True)),
        (2, 'notifications' in section_set,
         lambda: select(m.NotificationPolicyVersion.revision).where(m.NotificationPolicyVersion.department_id == actor.department_id)
         .order_by(m.NotificationPolicyVersion.revision.desc()).limit(1)),
        (3, 'scheduling_groups' in section_set,
         lambda: select(m.PlanningSettingsVersion.revision).where(m.PlanningSettingsVersion.department_id == actor.department_id)
         .order_by(m.PlanningSettingsVersion.revision.desc()).limit(1)),
        (4, 'branding' in section_set,
         lambda: _max_revision_query(m.DefinitionHistory, actor, kinds=('application_branding',), object_id='application', shared=True)),
        (5, 'sign_in' in section_set,
         lambda: _has_audit_query(actor, SIGN_IN_ACTIONS, target='environment', shared=True)),
        (6, 'ai_provider' in section_set,
         lambda: _has_audit_query(actor, tuple(AI_FIELDS))),
        (7, 'integrations' in section_set,
         lambda: _has_audit_query(actor, tuple(GITHUB_FIELDS), target=None)),
    )
    arms = [select(literal(idx).label('idx'), cast(query().scalar_subquery(), Integer).label('top'))
            for idx, active, query in probes if starts[idx] is None and active]
    if 'auto_schedule' in section_set and starts[0] != '':
        score = m.ScoreSettingsVersion
        latest = select(score.revision).where(score.department_id == actor.department_id).order_by(score.revision.desc()).limit(1)
        arms.append(select(literal(_SCORE_HEAD).label('idx'), latest.scalar_subquery().label('top')))
    return dict(db.execute(arms[0] if len(arms) == 1 else union_all(*arms)).all()) if arms else {}


def _name_references(db, actor, entries):
    """A calendar, a review route or a person is said by name, looked up only in this department; another department
    only where a saved row of this page came from it."""
    if not entries:
        return
    kinds = {'operating_calendar_id': m.OperatingCalendar, 'swap_review_route_id': m.ReviewRoute}
    changes = [change for entry in entries for change in entry['changes'] if change['known']]
    lists = [change for change in changes if change['field'] == 'coordinator_identity_ids']
    people = ({entry['actor_id'] for entry in entries}
              | {ident for change in lists for side in ('was', 'now') for ident in change.get(side) or []}) - {None}
    away = {entry['department'] for entry in entries if entry.get('department')}
    arms = []
    for field, model in kinds.items():
        held = {change[side] for change in changes if change['field'] == field for side in ('was', 'now') if change.get(side)}
        if held:
            arms.append(select(literal(field).label('k'), model.id.label('id'), model.name.label('name')).where(
                model.department_id == actor.department_id, model.id.in_(held)))
    if people:
        arms.append(select(literal('identity').label('k'), m.Identity.id.label('id'), m.Identity.display_name.label('name'))
                    .where(m.Identity.id.in_(people)))
    if away:
        arms.append(select(literal('department').label('k'), m.Department.id.label('id'), m.Department.name.label('name')).where(
            m.Department.organisation_id == actor.organisation_id, m.Department.id.in_(away)))
    looked_up = {'operating_calendar_id': {}, 'swap_review_route_id': {}, 'identity': {}, 'department': {}}
    if arms:
        for bucket, ident, label in db.execute(arms[0] if len(arms) == 1 else union_all(*arms)):
            looked_up[bucket][ident] = label
    for field in kinds:
        field_names = looked_up[field]
        for change in changes:
            if change['field'] == field:
                change.update({side: field_names.get(change[side], 'No longer available') for side in ('was', 'now') if change.get(side)})
    names = looked_up['identity']
    for change in lists:
        change.update({side: [names.get(ident, 'No longer available') for ident in change[side]] for side in ('was', 'now') if side in change})
    places = looked_up['department']
    for entry in entries:
        if 'department' in entry:
            entry['department'] = places[entry['department']]
        entry['actor'] = names.get(entry.pop('actor_id')) or 'Someone no longer listed'


def _score_proof(db, actor, revision, start):
    """The department stream reached this save from the top without consuming a scoring change. Bind that fact
    to the department, its newest score version and the exact next save. Unrelated saves keep it valid."""
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings.from_env()
    key = purpose_key(settings, b'settings-history-score:v1')
    message = f'{actor.department_id}.{revision}.{start}'.encode()
    return hmac.digest(key, message, 'sha256')[:16].hex()


def read(db, actor, section=None, *, cursor=None, limit=30):
    allowed = readable(db, actor)
    require(bool(allowed) if section is None else section in allowed, 'FORBIDDEN', 'Your current role does not permit this action', 403)
    sections, starts = allowed if section is None else [section], cursor.split('.') if cursor else [None] * len(SOURCES)
    proof = starts.pop() if len(starts) == len(SOURCES) + 1 and len(starts[-1]) == 32 else None
    require(len(starts) == len(SOURCES), 'INVALID_CURSOR', 'Open the history again')
    probes = _probe_sources(db, actor, sections, starts)
    # Old cursors and stale proofs still resume by id, using the bounded snapshot check for skipped changes.
    score_head = probes.get(_SCORE_HEAD)
    if cursor and score_head is not None and (not proof or not hmac.compare_digest(proof, _score_proof(db, actor, score_head, starts[0]))):
        score_head = None
    # The cursor names the next save of every source, so a page goes on exactly where the one before it stopped, also
    # where a clock was set back between two saves. A source that has ended is an empty place.
    reads = [iter(()) if start == '' else source(db, actor, sections, start, probe=probes.get(idx, _ABSENT),
                                                **({'score_head': score_head} if source is _department else {}))
             for idx, (source, start) in enumerate(zip(SOURCES, starts, strict=True))]
    heads, entries, scanned = [next(rows, None) for rows in reads], [], 0
    while any(heads) and len(entries) < limit and scanned < SCAN:
        newest = max((n for n, head in enumerate(heads) if head), key=lambda n: heads[n][0])
        entry, heads[newest] = heads[newest][1], next(reads[newest], None)
        scanned += 1
        if entry and (entry['changes'] or entry.get('first')):
            entries.append({key: value for key, value in entry.items() if value is not None})
    _name_references(db, actor, entries)
    places = [head[0][2] if head else '' for head in heads]
    # The prefetched head belongs to the next page. Only consumed entries can end the proof.
    if places[0] and score_head is not None and not any(_changes_score(entry['changes']) for entry in entries):
        places.append(_score_proof(db, actor, score_head, places[0]))
    return {'sections': allowed, 'entries': entries, 'next_cursor': '.'.join(places) if any(heads) else None}
