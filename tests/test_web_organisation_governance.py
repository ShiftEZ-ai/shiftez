"""Small contract-level checks for the lazy organisation governance surface."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE = (Path(__file__).parents[1] / 'apps/web/src/organisation_governance.ts').read_text(encoding='utf-8')


@pytest.fixture(scope='module')
def governance_projection(client_modules):
    node = shutil.which('node')
    module = (client_modules / 'organisation_governance.js').as_uri()

    def call(expression, *args):
        script = (f"const m=await import({json.dumps(module)});"
                  f"const a=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));")
        result = subprocess.run([node, '--input-type=module', '-e', script, json.dumps(args)],
                                capture_output=True, text=True, check=True, timeout=30)
        return json.loads(result.stdout)

    return call


def test_governance_uses_the_canonical_lifecycle_contracts():
    for endpoint in (
        '/api/organisation/compliance-floors',
        '/api/organisation/policy-blueprints',
        '/activate',
        '/retire',
        '/restore',
        '/publish',
        '/archive',
    ):
        assert endpoint in SOURCE
    assert 'phoneQuery.matches' in SOURCE
    assert 'desktopNotice' in SOURCE
    assert 'data-governance-hierarchy' in SOURCE


def test_archived_blueprint_restore_is_explicitly_blocked_until_the_api_exists():
    assert 'Restore requires an API endpoint' in SOURCE
    assert 'policy-blueprints/${encodeURIComponent(blueprint.id)}/restore' not in SOURCE


def test_effective_view_keeps_server_inheritance_badges_available():
    assert "label:'Inherited'" in SOURCE
    assert "label:'Overridden'" in SOURCE
    assert "label:'Locked by floor'" in SOURCE
    assert 'effectiveValues' in SOURCE
    assert 'data-effective-values' in SOURCE


def test_effective_view_does_not_promote_configured_floor_rows_to_global_effective_state():
    assert "status:'unresolved'" in SOURCE
    assert 'No dated and scoped effective rows were returned.' in SOURCE
    assert 'Scope: organisation' in SOURCE
    assert 'Lifecycle:' in SOURCE
    assert 'mandatory for every department and person' not in SOURCE
    assert "floors.filter(f=>f.status==='active')).map" not in SOURCE


def test_effective_view_accepts_only_explicit_server_resolved_rows():
    assert 'effective_hierarchy' in SOURCE
    assert 'effective_values' in SOURCE
    assert 'resolvedHierarchy' in SOURCE
    assert 'resolvedValues' in SOURCE
    assert 'Server-resolved rows include the scope and lifecycle evidence' in SOURCE


def test_floor_defaults_are_canonical_for_every_supported_kind(governance_projection):
    expected = {
        'min_rest': {'kind': 'min_rest', 'hours': 11},
        'max_hours': {'kind': 'max_hours', 'hours': 48, 'window': 'week'},
        'max_duties': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
        'max_consecutive_days': {'kind': 'max_consecutive_days', 'maximum': 6},
        'max_consecutive_weekends': {'kind': 'max_consecutive_weekends', 'maximum': 1},
        'restriction': {'kind': 'restriction'},
    }
    for kind, rule in expected.items():
        value = governance_projection('m.floorDefinitionForKind(a[0])', kind)
        assert value['severity'] == 'mandatory'
        assert value['scope'] == {'everyone': True}
        assert value['rule'] == rule


def test_floor_kind_change_replaces_definition_payload_with_canonical_default():
    assert "kind.input.addEventListener('change'" in SOURCE
    assert 'JSON.stringify(floorDefinitionForKind(kind.input.value),null,2)' in SOURCE


def test_empty_effective_evidence_stays_unresolved(governance_projection):
    overview = {'departments': [], 'settings': {}}
    members = {'members': []}
    hierarchy = governance_projection('m.effectiveHierarchy(a[0],a[1],[],[],[])', overview, members)
    assert hierarchy[0]['status'] == 'unresolved'
    values = governance_projection('m.effectiveValues(a[0],[],[])', overview)
    assert values[0]['status'] == 'unresolved'
    assert values[0]['value'] == 'Unknown'


def test_malformed_scope_or_lifecycle_stays_unresolved(governance_projection):
    overview = {'departments': [], 'settings': {}}
    members = {'members': []}
    malformed = [{'id': 'setting:timezone', 'label': 'timezone', 'value': 'UTC', 'source': 'server',
                  'status': 'overridden', 'scope': 'not-a-scope', 'lifecycle': 'active; 2027-01-10'}]
    values = governance_projection('m.effectiveValues(a[0],[],a[1])', overview, malformed)
    assert values[0]['status'] == 'unresolved'
    invalid_date = [{**malformed[0], 'scope': 'organisation:org-1', 'lifecycle': 'active; 2027-02-30'}]
    values = governance_projection('m.effectiveValues(a[0],[],a[1])', overview, invalid_date)
    assert values[0]['status'] == 'unresolved'


def test_dated_scoped_server_rows_are_preserved(governance_projection):
    overview = {'departments': [], 'settings': {}}
    members = {'members': []}
    resolved = [{'id': 'floor:floor-1', 'label': 'Rest floor', 'level': 'organisation', 'source': 'server resolver',
                 'detail': 'Applies to synthetic ward', 'status': 'locked', 'scope': 'organisation:org-1',
                 'lifecycle': 'active; 2027-01-10'}]
    rows = governance_projection('m.effectiveHierarchy(a[0],a[1],[],[],a[2])', overview, members, resolved)
    assert rows == resolved


def test_projection_keeps_dated_floor_lifecycle_unresolved_without_server_evidence(governance_projection):
    overview = {'departments': [{'id': 'dept-1', 'name': 'Synthetic ward', 'people': 2}], 'settings': {'timezone': 'UTC'}}
    members = {'members': []}
    floor = {'id': 'floor-1', 'name': 'Rest floor', 'kind': 'min_rest', 'status': 'active',
             'starts_on': '2027-01-10', 'ends_on': '2027-02-10', 'revision': 2}
    rows = governance_projection('m.effectiveHierarchy(a[0],a[1],a[2],[],undefined)', overview, members, [floor])
    floor_row = next(row for row in rows if row['id'] == 'floor:floor-1')
    assert floor_row['status'] == 'unresolved'
    assert floor_row['scope'] == 'organisation'
    assert floor_row['lifecycle'] == 'active; 2027-01-10–2027-02-10'
    assert 'mandatory for every department and person' not in floor_row['detail']


def test_projection_uses_explicit_server_effective_rows(governance_projection):
    overview = {'departments': [], 'settings': {}}
    members = {'members': []}
    resolved = [{'id': 'floor:floor-1', 'label': 'Rest floor', 'level': 'organisation', 'source': 'server resolver',
                 'detail': 'Applies to synthetic ward', 'status': 'locked', 'scope': 'organisation:org-1',
                 'lifecycle': 'active; 2027-01-10'}]
    rows = governance_projection('m.effectiveHierarchy(a[0],a[1],a[2],[],a[3])', overview, members, [], resolved)
    assert rows == resolved
    values = governance_projection('m.effectiveValues(a[0],[],[{id:"setting:timezone",label:"timezone",value:"UTC",source:"server resolver",status:"overridden",scope:"organisation:org-1",lifecycle:"active; 2027-01-10"}])', overview)
    assert values[0]['scope'] == 'organisation:org-1'

