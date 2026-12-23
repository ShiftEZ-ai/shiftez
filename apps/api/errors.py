import re
from sqlite3 import SQLITE_CONSTRAINT_UNIQUE

from packages.domain.serialization import PLAIN

INTEGRITY_CONFLICT_MESSAGE = "The write conflicts with a related or duplicate record; no partial change was committed"
VALUE_INVALID_MESSAGE = "A value is not valid for this request"

PROBLEM_DETAIL_LIMIT = 50
_PUBLIC_PROBLEM_DETAIL_FIELDS = ('rule_id', 'rule_revision', 'field', 'code', 'message')
_INPUT_ECHOING = {'value_error', 'assertion_error', 'union_tag_invalid', 'no_such_attribute'}
_SQLITE_UNIQUE_NAMES = {
    'accounts.username': 'accounts_username_key',
    'calendar_feeds.identity_id, calendar_feeds.department_id': 'uq_calendar_feeds_active',
    'identities.issuer, identities.subject': 'identities_issuer_subject_key',
    'jobs.workspace_id': 'uq_jobs_live_generation',
    'people.organisation_id, people.short_code': 'uq_people_organisation_short_code',
    'tags.department_id, tags.name': 'tags_department_id_name_key',
    "index 'uq_catalogue_rule_waiting'": 'uq_catalogue_rule_waiting',
    "index 'uq_jobs_live_validation'": 'uq_jobs_live_validation',
}


class Problem(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.details = details


def unique_violation(error):
    original = error.orig
    if (getattr(original, 'sqlstate', None) or getattr(original, 'pgcode', None)) == '23505':
        return getattr(getattr(original, 'diag', None), 'constraint_name', None)
    if getattr(original, 'sqlite_errorcode', None) == SQLITE_CONSTRAINT_UNIQUE:
        return _SQLITE_UNIQUE_NAMES.get(str(original).removeprefix('UNIQUE constraint failed: '))
    return None


def integrity_problem(error):
    code, message = {
        'uq_calendar_feeds_active': ('INTEGRITY_CONFLICT', INTEGRITY_CONFLICT_MESSAGE),
        'uq_jobs_live_generation': ('JOB_ALREADY_RUNNING', 'This draft already has a queued or running auto-schedule run'),
        'uq_jobs_live_validation': ('STALE_INPUTS', 'The rota check changed; queue it again'),
        'uq_people_organisation_short_code': ('SHORT_CODE_TAKEN', 'This short code is already used by another person'),
        'uq_catalogue_rule_waiting': ('PROPOSAL_WAITING', 'A change to this rule is already waiting for approval; approve or decline it first'),
        'tags_department_id_name_key': ('TAG_NAME_TAKEN', 'A tag with this name already exists'),
        'accounts_username_key': ('USERNAME_TAKEN', 'This sign-in name is already taken'),
    }.get(unique_violation(error), ('INTEGRITY_CONFLICT', INTEGRITY_CONFLICT_MESSAGE))
    return Problem(409, code, message)


def problem_payload(problem: 'Problem', *, cap: int | None = None):
    """Build the public refusal envelope; capped job copies keep only safe issue fields."""
    payload = {'code': problem.code, 'message': problem.message, 'details': problem.details}
    if cap is None:
        return payload
    raw = problem.details if isinstance(problem.details, list) else []
    payload['details'] = public_problem_details(raw, cap)
    payload['total'] = len(raw)
    return payload


def public_problem_details(details, cap):
    """Return the public issue fields retained in a capped stored problem envelope."""
    raw = details if isinstance(details, list) else []
    return [{key: item[key] for key in _PUBLIC_PROBLEM_DETAIL_FIELDS if key in item}
            for item in raw if isinstance(item, dict)][:cap]


def require(condition: bool, code: str, message: str, status: int = 422, details=None):
    if not condition:
        raise Problem(status, code, message, details)


def require_supervision_writer():
    from packages.contracts import schemas
    require(schemas.SUPERVISION_WRITES, 'SUPERVISION_READ_ONLY',
            'Weekly rounds and individual spread settings are read-only in this version. Keep the existing rule unchanged.', 409)


def incompatible_supervision(value):
    """Reject incompatible writes, including preserved decisions, trial saves and Undo.

    A whole spread rule and nested catalogue settings were already supported.
    Only bare per-person LineSettings have the narrower predecessor schema.
    """
    from packages.contracts import schemas
    if schemas.SUPERVISION_WRITES:
        return False
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if ('strict_weekly_group' in item or 'strict_weekly_rounds' in item
                    or 'weekly_rounds' in item or 'rejected_rounds' in item or '_rounds_pending' in item):
                return True
            if item.get('name') in ('requested_work_at_source', 'requested_cover_at_source', 'weekly_staffing') and 'proven_optimal' in item:
                return True
            settings = item.get('settings')
            if isinstance(settings, dict) and ('holder' in settings or 'within' in settings
                    or settings.get('mode') in ('levelled', 'maximum_gap')):
                return True
            catalogue_entry = 'family' in item and 'numbers' in item
            stack.extend(v for k, v in item.items()
                         if isinstance(v, (list, tuple, dict))
                         and not (catalogue_entry and k in ('setting_labels', 'setting_help')
                                  and isinstance(v, dict) and all(isinstance(text, str) for text in v.values())))
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def require_compatible_supervision(value):
    if incompatible_supervision(value):
        require_supervision_writer()
    # Every persisted write path calls this guard; ranked fair turns use it with their own switch.
    if ranked_turn_format(value):
        require_ranked_turn_writer()


def require_ranked_turn_writer():
    from packages.contracts import schemas
    require(schemas.CANDIDATE_TIER_WRITES, 'RANKED_TURNS_READ_ONLY',
            'Ranked fair turns are switched off in this version. No ranked rule can be added or changed, and drafts '
            'cannot be scheduled or changed while one is active. To continue, retire it in '
            'Rules, then use Refresh draft baseline on each open draft.', 409)


def ranked_turn_format(value):
    """Whether a value holds the ranked fair turns format, recognised by its schema shapes only.

    A Fair share rule with the strict aim, a catalogue line or rule setting choosing it, a ranked
    turn report, or a validation result still waiting for one. Other keys of the same name (an
    objective list's tiers, a pending flag outside a validation result) are not matched, and neither is
    the record of a retired rule: retiring one is how a department leaves the format.
    """
    from packages.contracts import schemas
    if schemas.CANDIDATE_TIER_WRITES:
        return False
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            goal = item.get('balance_goal')
            reports = (item.get('ranked_turns'), item.get('rejected_turns'))
            if (item.get('kind') == 'balance_goal' and item.get('aim') == schemas.RANKED_TURNS
                    or isinstance(goal, dict) and goal.get('aim') == schemas.RANKED_TURNS
                    or any(isinstance(report, dict) and {'decision', 'pools'} <= report.keys() for report in reports)
                    or item.get('_ranked_pending') is True and {'engine_version', 'findings'} <= item.keys()):
                return True
            retired = item.get('status') == 'retired'
            stack.extend(v for k, v in item.items() if isinstance(v, (list, tuple, dict))
                         and not (retired and k == 'definition'))
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def incompatible_overtime_lines(value):
    """Per-line overtime limits and converted overtime pins, which the predecessor's strict reads reject."""
    from packages.contracts import schemas
    if schemas.OVERTIME_LINE_LIMIT_WRITES:
        return False
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get('overtime_pins'):
                return True
            rows = item.get('per_person')
            if isinstance(rows, list) and any(
                    isinstance(row, dict) and isinstance(row.get('settings'), dict)
                    and row['settings'].get('required_policy_ids') is not None for row in rows):
                return True
            stack.extend(v for v in item.values() if isinstance(v, (list, tuple, dict)))
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


_NEWER_FORMAT_KEYS = frozenset({'strict_weekly_group', 'strict_weekly_rounds', 'weekly_rounds', 'rejected_rounds',
                                '_rounds_pending', 'proven_optimal', '_ranked_pending'})
_NEWER_FORMAT_HOLDERS = _NEWER_FORMAT_KEYS | {'settings', 'overtime_pins', 'per_person', 'aim', 'ranked_turns', 'rejected_turns'}


def _may_be_newer_format(value):
    """One quick walk that is False only where none of `incompatible_supervision`, `ranked_turn_format` and
    `incompatible_overtime_lines` can be True: a key those start to read belongs in the sets above. A rota's check, edit
    history and receipt hold megabytes that almost never name these settings."""
    from packages.contracts.schemas import RANKED_TURNS
    stack, seen = [value], set()  # one reply holds the same session or finding many times
    for item in stack:  # grows while it is read
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, dict):
            if not _NEWER_FORMAT_HOLDERS.isdisjoint(item):
                settings, rows = item.get('settings'), item.get('per_person')
                if (not _NEWER_FORMAT_KEYS.isdisjoint(item) or item.get('overtime_pins') or item.get('aim') == RANKED_TURNS
                        or isinstance(item.get('ranked_turns'), dict) or isinstance(item.get('rejected_turns'), dict)
                        or isinstance(settings, dict) and ('holder' in settings or 'within' in settings or 'mode' in settings)
                        or isinstance(rows, list) and any(isinstance(row, dict) and row.get('settings') for row in rows)):
                    return True
            item = item.values()
        elif not isinstance(item, (list, tuple)):
            continue
        stack += [child for child in item if type(child) not in PLAIN]
    return False


def require_compatible_formats(value):
    """Every format guard for a value about to be stored."""
    if _may_be_newer_format(value):
        require_compatible_supervision(value)
        require_compatible_overtime_lines(value)


def require_compatible_overtime_lines(value):
    require(not incompatible_overtime_lines(value), 'OVERTIME_LINE_LIMITS_READ_ONLY',
            'Separate overtime limits for each line are read-only in this version. Keep the existing rule unchanged.', 409)


def safe_message(text: str) -> str:
    """Our own messages are plain sentences; library errors quote the offending input (int('â€¦'), fromisoformat('â€¦'),
    a union tag), so anything quoted (not an apostrophe inside a word), bracketed or escaped becomes a generic message."""
    risky = re.search(r"[\x00-\x1f\"`\\<>{}\[\]]|(?<![A-Za-z])'|'(?![A-Za-z])", text or "")
    return VALUE_INVALID_MESSAGE if not text or risky else text[:300]


def validation_issues(errors):
    """Keep the field, error code and screened message from a schema failure."""
    return [{
        'field': '.'.join(str(part) for part in error['loc'])[:200],
        'code': error['type'],
        'message': (safe_message(error['msg']) if error['type'] in _INPUT_ECHOING
                    or 'error' in (error.get('ctx') or {}) else error['msg'][:300]),
    } for error in errors[:PROBLEM_DETAIL_LIMIT]]
