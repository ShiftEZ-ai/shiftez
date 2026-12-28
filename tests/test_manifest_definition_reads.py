"""A manifest reads each distinct duty definition once, however many duties repeat it."""
import copy
import json

from packages.domain import input_manifest, validation
from tests.test_schedule_score_scale import department


def test_manifest_reads_each_distinct_duty_definition_once():
    data = department()
    before = copy.deepcopy(data)
    shifts = [copy.deepcopy(shift) for shift in data['shifts']]  # as decoded from the database: equal, never shared
    changed = copy.deepcopy(shifts[0])
    changed['type_snapshot']['definition']['requirements'] = [{'capability_ids': ['only-here']}]
    found = list(input_manifest.duty_definitions(data, [*shifts, changed]))
    everything = [validation.effective_type_definition(data, shift) for shift in [*shifts, changed]]
    assert all(definition in found for definition in everything) and all(definition in everything for definition in found)
    assert len(found) == len({json.dumps(definition, sort_keys=True) for definition in everything}) < len(shifts)
    granted = {'only-here', 'elsewhere'}
    assert input_manifest.skill_dependencies(found, granted) == input_manifest.skill_dependencies(everything, granted) == {'only-here'}
    assert data == before
