"""The new Rules page lists lines of one rule that apply together. A pair that a finding of the rule already names is left out."""
import json
import subprocess

import pytest

from .test_client_rules_checkbox_reason import PREAMBLE

SCRIPT = """
const M = await import(new URL('wb_rules_model.js', BASE).href);
console.log(JSON.stringify(CASES.map(c => M.ownClashes({changes: () => 0, data: {attention: c.findings.map(([kind, ...line_ids]) => ({kind, line_ids, catalogue_id: c.of || 'rest'}))},
  conflicts: () => c.pairs.map(ids => ({sentence: 'They apply together.', others: [], lines: ids.map(id => ({id, n: Number(id)}))}))}, {id: 'rest'}).flatMap(x => x.lines.map(l => l.n)))));
process.exit(0);
"""
PAIR, THREE = [['1', '2']], [['1', '2'], ['1', '3'], ['2', '3']]


@pytest.fixture(scope='module')
def listed(client_modules):
    def run(*cases):
        script = PREAMBLE + f'const BASE = {json.dumps(client_modules.as_uri() + "/")}, CASES = {json.dumps(cases)};' + SCRIPT
        proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
        return json.loads(proc.stdout.strip().splitlines()[-1])
    return run


def test_a_pair_that_a_finding_names_is_not_listed_again(listed):
    kinds = ('both', 'duplicate', 'impossible', 'weaker')
    assert listed(*({'pairs': PAIR, 'findings': [[kind, '2', '1']]} for kind in kinds)) == [[]] * len(kinds)
    # Line 3 stands against both others. That those two apply together is said by nothing else.
    assert listed(*({'pairs': THREE, 'findings': [[kind, '3', '1', '2']]} for kind in ('impossible', 'weaker'))) == [[1, 2]] * 2
    # A 3-line impossible finding (two disjoint minimums + one maximum) suppresses the matching 3-line explained conflict.
    assert listed({'pairs': [['1', '2', '3']], 'findings': [['impossible', '1', '2', '3']]}) == [[]]


def test_what_no_finding_of_this_rule_names_is_still_listed(listed):
    assert listed({'pairs': PAIR, 'findings': []}, {'pairs': PAIR, 'findings': [['ending', '1']]}, {'pairs': PAIR, 'findings': [['weaker', '1', '3']]},
                  {'pairs': PAIR, 'findings': [['weaker', '2', '1']], 'of': 'another rule'}) == [[1, 2]] * 4
