"""What the Rules page says of a maximum in a day (issue 4624), from the real compiled client in Node: "any 24 hours" only where
it is true, "per calendar day" beside a minimum or a target, and that maximum on a line of its own."""
import json
import subprocess

DAY, ANY = {'kind': 'day'}, {'kind': 'rolling', 'days': 1}


def run(client_modules, expr, data):
    script = (f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify({expr}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def line(period, measure='scheduled_hours', **numbers):
    return {'id': 'a', 'measure': measure, 'period': period, 'numbers': {key: {'value': value, 'level': 'mandatory'} for key, value in numbers.items()}}


def test_the_period_is_said_as_it_is_counted(client_modules):
    lines = [line(DAY, max=8), line(ANY, max=8), line(ANY, 'duties', max=1), line(ANY, min=0, max=8), line(ANY, target=6, max=8),
             line({'kind': 'rolling', 'days': 7}, max=48), line({'kind': 'rolling', 'days': 7}, min=0, max=48), line(ANY, 'weekends', max=1)]
    assert run(client_modules, 'i.map(m.periodText)', lines) == [
        'per calendar day', 'in any 24 hours', 'in any 24 hours', 'per calendar day', 'per calendar day',
        'in any 7 days', 'in any 7 calendar days', 'per calendar day']


def test_an_older_line_says_the_period_of_its_quota_not_of_a_limit_it_does_not_use(client_modules):
    entry = {'id': 'hours_per_period', 'unit': 'hours', 'numbers': {'max': [{'kind': 'max_hours'}]}, 'default_settings': {'max_hours': {'window': 'day'}}}
    quota = {'block_quota': {'metric': 'scheduled_hours', 'window_alignment': 'rolling', 'window_days': 7}}
    number = {'value': 8, 'level': 'mandatory'}
    assert run(client_modules, 'i.lines.map(l=>m.windowText(i.entry,l))', {'entry': entry, 'lines': [
        {'numbers': {'max': number}}, {'numbers': {'max': number}, 'settings': {'max_hours': {'window': 'rolling', 'window_days': 1}}},
        {'numbers': {'min': number, 'max': number}, 'settings': quota}]}) == ['per calendar day', 'in any 24 hours', 'in any 7 calendar days']


def test_the_maximum_goes_on_a_line_of_its_own_where_it_counts_any_24_hours(client_modules):
    both = {**line({**ANY, 'starts_on': '2027-01-11', 'ends_on': '2027-02-08'}, min=0, max=8), 'starts_on': '2027-01-20', 'note': 'Synthetic',
            'settings': {'block_quota': {'metric': 'scheduled_hours', 'window_days': 1, 'overtime': 'exclude'}}}
    [split] = run(client_modules, 'i.map(l=>({...m.splitMaximum(l),text:m.periodText(m.splitMaximum(l).own)}))', [both])
    rest, own = split['rest'], split['own']
    assert rest == {**both, 'numbers': {'min': both['numbers']['min']}}
    assert own['id'] != 'a' and own['numbers'] == {'max': both['numbers']['max']} and split['text'] == 'in any 24 hours'
    # The counting dates become the new line's own, and overtime stays out of the count.
    assert (own['period'], own['settings'], own['starts_on'], own['ends_on']) == (ANY, {'max_hours': {'include_overtime': False}}, '2027-01-20', '2027-02-08')


def test_no_split_is_offered_where_it_would_change_what_counts(client_modules):
    counted = {**ANY, 'starts_on': '2027-01-11', 'ends_on': '2027-02-08'}
    kept = [line(ANY, max=8), line(counted, min=2), line(DAY, min=0, max=8), line({'kind': 'rolling', 'days': 60}, min=0, max=200), line(counted, 'weekends', min=0, max=1),
            {**line(counted, min=0, max=8), 'settings': {'block_quota': {'overtime': 'only'}}},
            {**line(counted, min=0, max=8), 'settings': {'block_quota': {'prorate_department_days': True}}},
            {**line(counted, min=0, max=8), 'source_bindings': {'max': {'primitive_kind': 'block_quota', 'revision': 1}}}]
    assert run(client_modules, 'i.map(m.splitMaximum)', kept) == [None] * len(kept)
