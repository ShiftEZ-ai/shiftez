"""The Python and TypeScript condition evaluators agree on generated trees. Profiles: tests/rota_strategies.py.

Absolute values only: a relative value ("Me", "this week") reaches the client already resolved by the server, and
tests/test_condition_cases_client.py covers that exchange.
"""
from datetime import date
import json
import shutil
import subprocess

from hypothesis import given
from hypothesis import strategies as st
import pytest

from packages.contracts.schemas import CONDITION_OPERATORS, condition_line_definition
from packages.domain.conditions import EvaluationContext, evaluate
from tests.rota_strategies import profile

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=(
    'tests/rota_strategies.py', 'tests/conftest.py', 'requirements/', 'packages/contracts/',
    'packages/domain/conditions.py', 'apps/web/src/'))]

RUNNER = r"""
import {createInterface} from 'node:readline';
const [dir] = process.argv.slice(1);
await import(new URL('dom.js', dir));
const table = await import(new URL('table_view.js', dir));
globalThis.document = {cookie: ''};
for await (const text of createInterface({input: process.stdin})) {
  const c = JSON.parse(text), have = f => { const v = c.held[f]; return Array.isArray(v) ? v : v === null || v === undefined ? [] : [v]; };
  let answer;
  try { answer = c.trees.map(tree => table.holds(tree, have, f => c.kinds[f], {context: 'filter'})); } catch (error) { answer = String(error); }
  console.log(JSON.stringify(answer));
}
"""

# Few enough that text often matches, including letters whose lower case is longer or has no single upper case.
NAMES = st.sampled_from(['a', 'A', 'Ab', 'ab ', 'b', 'aB-ab', 'é', 'É', 'ß', 'ẞ', 'ss', 'SS', 'İ', 'i', 'I', 'aéßİb'])
CHOICES = st.sampled_from(['a', 'b', 'c'])
TAGS = st.sampled_from(['night', 'Night', 'senior', 'É', 'é'])
DATES = st.dates(min_value=date(2026, 12, 28), max_value=date(2027, 1, 4)).map(str)
NUMBERS = st.integers(-3, 3) | st.sampled_from([0.5, -0.5, 2.5])
FIELDS = {'name': NAMES, 'number': NUMBERS, 'last_day': DATES, 'tags': TAGS, 'category_ids': CHOICES,
          'service_ids': CHOICES, 'person_ids': CHOICES}
SETS = {'tags', 'category_ids', 'service_ids', 'person_ids'}


KINDS = {field: condition_line_definition(field)['value_kind'] for field in FIELDS}


def lines(operands):
    """Every operator on every field, in each stored form, with this example's operands."""
    out = []
    for field, values in operands.items():
        for op in CONDITION_OPERATORS[KINDS[field]]:
            line = {'field': field, 'op': op}
            if op in {'empty', 'not_empty'}:
                out.append(line)
            elif op == 'between':
                out.append({**line, 'value': values[:2]})
            elif field in SETS:
                out.append({**line, 'value': {'kind': 'absolute', 'value': values}})
                if op in {'any', 'all', 'none'}:
                    out.append({**line, 'values': values})
            elif op != 'within':  # a date is within a relative period only
                out += [{**line, 'value': values[0]}, {**line, 'value': {'kind': 'absolute', 'value': values[0]}}]
    return out


def groups(children):
    return st.fixed_dictionaries({'match': st.sampled_from(['all', 'any']), 'conditions': st.lists(children, min_size=1, max_size=3)})


def filled(shape, available):
    """A drawn tree shape with each number replaced by one of the lines."""
    if isinstance(shape, int):
        return available[shape % len(available)]
    return {**shape, 'conditions': [filled(child, available) for child in shape['conditions']]}


SHAPES = groups(st.recursive(st.integers(0, 99), groups, max_leaves=5))
OPERANDS = st.fixed_dictionaries({field: st.lists(values, min_size=2, max_size=3, unique=True) for field, values in FIELDS.items()})
HELD = st.fixed_dictionaries({field: st.lists(values, max_size=3, unique=True) if field in SETS else st.none() | values
                              for field, values in FIELDS.items()})

@pytest.fixture(scope='module')
def client(client_modules):
    with subprocess.Popen([shutil.which('node'), '--input-type=module', '-e', RUNNER, client_modules.as_uri() + '/'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8') as process:
        def ask(case):
            process.stdin.write(json.dumps(case) + '\n')
            process.stdin.flush()
            return json.loads(process.stdout.readline())
        yield ask
        process.stdin.close()


@profile(50)
@given(OPERANDS, HELD, SHAPES)
def test_python_and_typescript_agree_on_generated_conditions(client, operands, held, shape):
    def holds(field):
        value = held[field]
        if field == 'tags':  # every server reader projects held tags to lower case; the client is sent them as written
            value = [tag.lower() for tag in value]
        return set(value) if isinstance(value, list) else value
    available = lines(operands)
    trees = [*({'conditions': [line]} for line in available), filled(shape, available)]
    context = EvaluationContext(timezone='Etc/UTC', week_start=0)
    python = [evaluate(tree, holds, context, row=held) for tree in trees]
    typescript = client({'trees': trees, 'held': held, 'kinds': KINDS})
    assert len(typescript) == len(python), typescript
    assert [{'tree': tree, 'python': a, 'typescript': b}
            for tree, a, b in zip(trees, python, typescript) if a is not b] == []
