"""The opening hours form: "Copy … hours to …" starts from the first day that is not weekend, whatever the weekend and
the first day of the week are, and leaves the weekend alone. From the real compiled module."""
import json
import subprocess

import pytest

from tests.test_client_settings_footer import FOOTER_DOM

DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def copied(client_modules, weekend, first_day):
    """The button's words and the days whose hours changed, after a press; every day starts with hours of its own."""
    script = FOOTER_DOM + (
        f"const dom=await import({json.dumps((client_modules/'dom.js').as_uri())});"
        f"const {{operatingCalendarFields}}=await import({json.dumps((client_modules/'resource_forms.js').as_uri())});"
        f"dom.setWeekStart({first_day},'UTC');dom.setWeekend({json.dumps(weekend)});"
        "const week=[0,1,2,3,4,5,6].map(d=>({weekday:d,windows:[{start_time:`0${d}:00`,end_time:'20:00'}]}));"
        "const form=operatingCalendarFields({me:{organisation:{timezone:'UTC'}},catalogues:{date_sets:[]}},"
        "{definition:{schema_version:1,timezone:'UTC',week,overrides:[],date_set_rules:[]}});"
        "const press=form.wrap.querySelectorAll('button').find(b=>b.textContent.startsWith('Copy '));press.click();"
        "console.log(JSON.stringify({words:press.textContent,hours:Object.fromEntries(form.read().week.map(d=>[d.weekday,d.windows[0].start_time]))}));process.exit(0);")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize('weekend, first_day, source', [
    ([5, 6], 0, 0), ([5, 6], 6, 0), ([4, 5], 6, 6), ([4, 5], 0, 0), ([6], 6, 0)])
def test_the_copy_button_starts_from_a_working_day_and_leaves_the_weekend(client_modules, weekend, first_day, source):
    got = copied(client_modules, weekend, first_day)
    assert got['words'].startswith(f'Copy {DAYS[source]} hours to ')
    assert got['hours'] == {str(d): f'0{d if d in weekend else source}:00' for d in range(7)}
