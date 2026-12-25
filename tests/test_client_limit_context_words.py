"""A limit's finding says what this rota does not show (issue 4633), from the real compiled client in Node: work elsewhere, by
its amount only, and a day of 25 or 23 hours."""
import json
import subprocess

import pytest


@pytest.mark.parametrize('code,detail,said', [
    ('MAX_HOURS', {'actual': 50, 'maximum': 48}, 'would be 50 h (max 48)'),
    ('MAX_HOURS', {'actual': 50, 'maximum': 48, 'elsewhere': 10}, 'would be 50 h (max 48; 10 h of it outside this department’s rota)'),
    ('MAX_DUTIES', {'actual': 6, 'maximum': 5, 'elsewhere': 1}, 'would be 6 duties (max 5; 1 of them outside this department’s rota)'),
    ('MAX_HOURS', {'actual': 9, 'maximum': 8, 'clock_change': -1}, 'would be 9 h (max 8; the clocks change, one day has 23 h)'),
])
def test_the_numbers_of_a_limit_say_where_they_come_from(client_modules, code, detail, said):
    script = (f"const m=await import({json.dumps((client_modules/'findings.js').as_uri())});"
              "console.log(JSON.stringify(m.findingNumbers(JSON.parse(process.argv[1]))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps({'code': code, 'detail': detail})],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == said
