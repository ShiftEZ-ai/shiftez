"""Pure, fail-closed resolution of dated service-scoped rank equivalence."""
from .conditions import conditions_match
from .validation import capabilities_for, categories_for, valid_dates


def _session_location_ids(data, shift):
    from .validation import ancestor_ids
    location_id = shift.get('location_id')
    return (set(ancestor_ids(data, location_id)) if location_id
            else set(shift.get('location_ids') or ()))


def _policy_rows(data):
    # The normal source is policy.definition. The top-level form is accepted for
    # already-materialised snapshots so a reader never silently widens scope.
    for row in (data.get('role_equivalence_policies')
                or data.get('role_equivalences') or ()):
        yield {}, row
    for policy in data.get('policies') or ():
        definition = policy.get('definition') or {}
        for row in (definition.get('role_equivalence_policies')
                    or definition.get('role_equivalences') or ()):
            yield policy, row


def _companion_owner(policy):
    """Whether a stored equivalence row belongs to a companion-cover rule."""
    definition = policy.get('definition') or {}
    rule = definition.get('rule') or {}
    return (rule.get('kind') == 'minimum_cover' and rule.get('companion_count') == 'supervisor') or (
        rule.get('kind') == 'catalogue' and rule.get('id') == 'companion_cover')


def _owner_scope_applies(data, policy, shift, a, b, zone):
    if not policy:
        return True
    if (policy.get('status', 'active') != 'active'
            or policy.get('active', True) is False
            or policy.get('_v2_source_projection_only')
            or (policy.get('definition', {}).get('rule') and not _companion_owner(policy))):
        return False
    if not valid_dates(policy, a, b, zone):
        return False
    definition = policy.get('definition') or {}
    if definition.get('scope'):
        from .conditions import scope_matches_throughout, session_scope
        if not scope_matches_throughout(
                data, session_scope(definition['scope']), None, shift, a, b):
            return False
    return True


def _source_matches(data, row, person_id, shift, a, b):
    source = row.get('source_evidence') or {}
    if set(source.get('category_ids') or ()) & categories_for(data, person_id, a, b):
        return True
    if (set(source.get('capability_ids') or ())
            & capabilities_for(data, person_id, shift, a, b)):
        return True
    people = data.get('_safety_person_tags') or data.get('people') or {}
    tags = {str(tag).lower() for tag in (people.get(person_id, {}).get('tags') or ())}
    if tags & {str(tag).lower() for tag in source.get('tags') or ()}:
        return True
    return bool(source.get('conditions')) and conditions_match(
        data, source['conditions'], person_id, shift, a, b)


def role_equivalence_applies(data, person_id, shift, target_rank_id, a, b, *,
                             parent_policy=None):
    """Return true only for an active row matching every required scope dimension."""
    if not target_rank_id or not shift or a >= b:
        return False
    zone = data.get('organisation', {}).get('timezone')
    if not zone:
        return False
    services = set(shift.get('service_ids') or ())
    locations = _session_location_ids(data, shift)
    assignment_type_id = shift.get('assignment_type_id')
    for policy, row in _policy_rows(data):
        if parent_policy is not None and policy is not parent_policy and policy.get('id') != parent_policy.get('id'):
            continue
        if row.get('target_rank_id') != target_rank_id:
            continue
        if (policy.get('status', 'active') != 'active'
                or policy.get('active', True) is False):
            continue
        if not _owner_scope_applies(data, policy, shift, a, b, zone):
            continue
        department_id = policy.get('department_id')
        duty_department = (data.get('types', {}).get(assignment_type_id) or {}).get(
            'department_id')
        if department_id and department_id != duty_department:
            continue
        scoped_services = set(row.get('service_ids') or ())
        if not scoped_services or not services & scoped_services:
            continue
        duty_types = set(row.get('duty_type_ids') or ())
        if duty_types and assignment_type_id not in duty_types:
            continue
        scoped_locations = set(row.get('location_ids') or ())
        if scoped_locations and not locations & scoped_locations:
            continue
        if not valid_dates({**row, 'active': True}, a, b, zone):
            continue
        if _source_matches(data, row, person_id, shift, a, b):
            return True
    return False


def categories_for_requirement(data, person_id, shift, required_rank_ids, a, b, *,
                              for_duty=False, equivalence_policy=None):
    """Canonical rank check shared by validator and solver-facing callers."""
    held = categories_for(data, person_id, a, b, for_duty=for_duty)
    required = set(required_rank_ids or ())
    if required & held:
        return True
    if equivalence_policy is None:
        return False
    return any(role_equivalence_applies(data, person_id, shift, rank_id, a, b,
                                        parent_policy=equivalence_policy)
               for rank_id in required)


def effective_points(data):
    """Effective-date cut points used by caches that can read equivalence."""
    return {value for policy, row in _policy_rows(data)
            for value in (policy.get('starts_on'), policy.get('ends_on'),
                          row.get('starts_on'), row.get('ends_on')) if value}
