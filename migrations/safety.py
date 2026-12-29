"""Shared verified migration classes for CI and deployment; see docs/release/data-safety.md."""
import ast
import hashlib
import json
from pathlib import Path
from migrations.source_safety import CLASSES, analyze as _analyze, parse, read_json, read_source, scan_cache

VERSIONS = Path(__file__).resolve().parent / 'versions'
MIN_REASON = 40  # a sentence, not "ok"
ORDER = {name: index for index, name in enumerate(CLASSES)}

# Closed historical review inventory. Pending class-3 IDs still require owner confirmation:
#   0001_core                   downgrade drops every table (initial schema; never run by the pipeline)
#   0021..0024                  SQLite only: DROP TRIGGER + identical re-create of the publication contract triggers
#   0027_fixed_assignments      backfill UPDATE assignments SET fixed; downgrade drops the column
#   0028_job_progress           backfill UPDATE jobs SET heartbeat_at; downgrade drops the columns
#   0029..0033                  downgrade drops the added display/default columns
#   0034_duty_colour_automatic  rewrites the 'teal' colour default in assignment_types.definition
#   0036_planner_saved_views    copies planner_views into table_views, then DELETE FROM planner_views
#   0042_rate_limits            downgrade drops the rate_limits table (disposable counters)
GRANDFATHERED = frozenset({
    '0001_core', '0021_session_units', '0022_session_unit_basis', '0023_rolling_quotas', '0024_prorated_targets',
    '0027_fixed_assignments', '0028_job_progress', '0029_generation_defaults', '0030_clinic_closure',
    '0031_person_codes_tags', '0032_department_display', '0033_catalogue_colours', '0034_duty_colour_automatic',
    '0036_planner_saved_views', '0042_rate_limits'})


def _module(path):
    return parse(read_source(path))


def _assigned(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets) \
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    return None


def revision(path):
    return _assigned(_module(path), 'revision')


def marker(path):
    """The reviewed reason, or None when absent/too short to be a real review."""
    reason = (_assigned(_module(path), 'DESTRUCTIVE_REVIEWED') or '').strip()
    if not reason:
        _, record = declaration(path)
        reason = (record or {}).get('review', '').strip()
    return reason if len(reason) >= MIN_REASON else None


def declaration(path):
    """Module declarations for new revisions; source-bound declarations preserve delivered files."""
    source = read_source(path)
    tree = parse(source)
    catalogue = Path(__file__).with_name('safety_declarations.json')
    records = read_json(catalogue, json.loads)
    record = records.get(_assigned(tree, 'revision'))
    if record and record['sha256'] != hashlib.sha256(source.encode()).hexdigest():
        return None, None
    copy = dict(record) if record is not None else None
    assignments = [node for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
                   and any(isinstance(target, ast.Name) and target.id == 'SAFETY_CLASS'
                           for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    if assignments:
        if len(assignments) != 1 or not isinstance(assignments[0].value, ast.Constant):
            return None, None
        explicit = assignments[0].value.value
        return (explicit, copy) if not copy or explicit == copy['class'] else (None, None)
    if copy:
        return copy['class'], copy
    return None, None


def declaration_errors(path):
    declared, record = declaration(path)
    inferred = _analyze(path)['class']
    if declared not in CLASSES:
        return ['Missing or invalid SAFETY_CLASS declaration (delivered source may have changed)']
    if declared != inferred:
        # A landed migration may retain its published class after the source
        # proof becomes more precise. The declaration is accepted only when
        # its exact source hash is sealed in the catalogue, and the published
        # class is at least as strict as the current proof.
        if (record and record.get('class') == declared
                and ORDER[declared] >= ORDER[inferred]):
            return []
        return [f'SAFETY_CLASS {declared!r} contradicts source classification {inferred!r}']
    return []


def classification(path):
    """Invalid or contradictory declarations never turn unproved operations into automatic ones."""
    with scan_cache():
        errors = declaration_errors(path)
        if errors:
            return 'destructive'
        declared, record = declaration(path)
        # Preserve the published class of an exact-hash landed revision. New
        # revisions have no catalogue record and therefore use the proof result.
        if record and declared in CLASSES:
            inferred = _analyze(path)['class']
            return declared if ORDER[declared] >= ORDER[inferred] else inferred
        return _analyze(path)['class']


def analyze(path):
    """Return the published class for an exact-hash landed revision."""
    result = _analyze(path)
    declared, record = declaration(path)
    if record and declared in CLASSES:
        result = dict(result)
        inferred = result['class']
        result['class'] = declared if ORDER[declared] >= ORDER[inferred] else inferred
    return result


def findings(path):
    return _analyze(path)['findings']


def unreviewed(path):
    """Destructive findings that neither the grandfather list nor a DESTRUCTIVE_REVIEWED marker covers."""
    with scan_cache():
        errors = declaration_errors(path)
        if errors:
            return errors
        if classification(path) != 'destructive' or revision(path) in GRANDFATHERED or marker(path):
            return []
        _, record = declaration(path)
        return [] if record and len(record.get('review', '').strip()) >= MIN_REASON else analyze(path)['findings']


def needs_confirmation(path):
    """Every pending class-3 revision needs exact-ID production approval."""
    return classification(path) == 'destructive'


def compatibility_errors(script, revision):
    """Why a statement about the one other release or schema a revision is compatible with cannot be true.

    COMPATIBLE_RELEASE and COMPATIBLE_SCHEMA each name one exact earlier revision, and every migration after it, up to
    and including this one, must be proven additive. That is necessary, not sufficient: the reviewer confirms the rest
    of the contract (DELIVERY.md, Schema Compatibility Between Releases)."""
    module, errors = script.get_revision(revision).module, []
    for name in ('COMPATIBLE_RELEASE', 'COMPATIBLE_SCHEMA'):
        named = getattr(module, name, None)
        if named is None:
            continue
        earlier = {step.revision for step in script.iterate_revisions(revision, 'base')} - {revision}
        if not isinstance(named, str) or named not in earlier:
            errors.append(f'{name} {named!r} is not an earlier revision')
            continue
        with scan_cache():
            unproved = [step.revision for step in script.iterate_revisions(revision, named)
                        if classification(step.path) != 'additive']
        if unproved:
            errors.append(f'{name} {named!r}: {unproved} not proven additive')
    return errors


def reviewed_confirmations():
    """Reviewed revision IDs for disposable fixtures/rehearsals, never production approval."""
    with scan_cache():
        return tuple(sorted(revision(path) for path in VERSIONS.glob('*.py')
                            if needs_confirmation(path) and not unreviewed(path)))


if __name__ == '__main__':
    print(','.join(reviewed_confirmations()))
