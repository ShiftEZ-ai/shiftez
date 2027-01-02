"""Two people edit one record (two_editors.ts, issue 4626): what the other person changed is taken over or asked about,
field by field, and what this person typed is never dropped."""
import json
import re
import subprocess

import pytest

from tests.test_client_form_answers import FORM_DOM

ROW = {'id': 'r1', 'revision': 3, 'name': 'North clinic', 'description': 'Old words', 'mode': 'physical', 'colour': '',
       'short_code': 'NC', 'starts_on': '2026-01-01', 'ends_on': None, 'active': True, 'calendar_id': None}
FORM = {k: v for k, v in ROW.items() if k not in ('id', 'revision')}


def run(client_modules, body, payload):
    script = (FORM_DOM + 'const p=JSON.parse(process.argv[1]);const mod=f=>import({}+f);'.format(json.dumps(client_modules.as_uri() + '/'))
              + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


MERGE = """const m=await mod('two_editors.js');console.log(JSON.stringify(p.map(c=>{const d=m.differences(c.kind,c.was,c.latest,c.opened,c.now,c.meant||[]);
return {asks:Object.fromEntries(d.map(x=>[x.path,x.asks])),mine:m.merged(c.kind,c.was,c.latest,c.opened,c.now,d,()=>'mine'),theirs:m.merged(c.kind,c.was,c.latest,c.opened,c.now,d,()=>'theirs')};})));process.exit(0);"""


def case(kind='services', was=ROW, latest=None, opened=FORM, now=None, meant=()):
    return {'kind': kind, 'was': was, 'latest': {**was, 'revision': 4, **(latest or {})}, 'opened': opened, 'now': {**opened, **(now or {})}, 'meant': list(meant)}


def test_only_the_fields_both_changed_are_asked_about(client_modules):
    got, = run(client_modules, MERGE, [case(latest={'name': 'North and east', 'mode': 'virtual', 'colour': 'teal'},
                                            now={'name': 'Clinic N', 'description': 'New words', 'colour': 'teal'})])
    assert got['asks'] == {'name': True, 'mode': False}  # the same new colour is no difference
    assert got['theirs'] == {**FORM, 'name': 'North and east', 'mode': 'virtual', 'description': 'New words', 'colour': 'teal'}
    assert got['mine']['name'] == 'Clinic N' and got['mine']['mode'] == 'physical' and got['mine']['description'] == 'New words'


def test_settings_that_belong_together_are_never_mixed_by_themselves(client_modules):
    duty = {**ROW, 'definition': {'colour': 'teal', 'minimum': 2, 'supervision': {'trainees_per_supervisor': 2}}}
    opened = {'name': duty['name'], 'definition': duty['definition']}
    dates, staff, colour, preset, today = run(client_modules, MERGE, [
        case(latest={'ends_on': '2026-07-01'}, now={'starts_on': '2026-03-01'}),
        case('assignment_types', duty, {'definition': {**duty['definition'], 'supervision': None}}, opened, {'definition': {**duty['definition'], 'minimum': 1}}),
        case('assignment_types', duty, {'definition': {**duty['definition'], 'minimum': 3}}, opened, {'definition': {**duty['definition'], 'colour': 'blue'}}),
        case(latest={'ends_on': '2026-07-01'}, opened={**FORM, 'ends_on': '2027-01-01'}, meant=['ends_on']),
        case(was={**ROW, 'active': False, 'configured_active': True}, latest={'active': True}),
    ])
    # One question for both dates: 1 March of one and 30 June of the other would be a time nobody chose.
    assert dates['asks'] == {'starts_on': True, 'ends_on': True}
    assert (dates['mine']['starts_on'], dates['mine']['ends_on']) == ('2026-03-01', None)
    assert (dates['theirs']['starts_on'], dates['theirs']['ends_on']) == ('2026-01-01', '2026-07-01')
    assert staff['asks'] == {'definition.minimum': True, 'definition.supervision': True} and staff['theirs']['definition'] == {**duty['definition'], 'supervision': None}
    assert staff['mine']['definition']['supervision'] == {'trainees_per_supervisor': 2}
    assert colour['asks'] == {'definition.minimum': False} and colour['theirs']['definition'] == {**duty['definition'], 'colour': 'blue', 'minimum': 3}
    assert preset['asks'] == {'ends_on': True}  # opened from "extend": those dates are this person's change
    assert today['asks'] == {}  # only today's state of a dated record moved, not its switch


@pytest.mark.parametrize('kind, before, mine, theirs, apart', [
    ('event_types', {'default_start_time': '09:00', 'default_length_minutes': 60}, {'default_start_time': '20:00'}, {'default_length_minutes': 300}, {'colour': 'teal'}),
    ('event_types', {'calendar': 'everyone', 'rsvp': False, 'default_audience': {'everyone': True}, 'default_tag_ids': []}, {'calendar': 'going_only', 'rsvp': True},
     {'default_audience': {'roles': ['staff']}, 'default_tag_ids': ['t1']}, {'default_length_minutes': 45}),
    ('contact_types', {'kind': 'phone', 'dial': {'line': '', 'join': 'wait'}, 'format': {'pattern': None, 'max_length': 254}, 'visibility': {'mode': 'everyone', 'roles': []}},
     {'kind': 'pager', 'dial': {'line': '+15550100', 'join': 'wait'}}, {'format': {'pattern': '^[0-9]{10}$', 'max_length': 10}, 'visibility': {'mode': 'self_and_admins', 'roles': []}}, {'sort_order': 3}),
    ('resource_pools', {'capacity': 2, 'location_id': 'l1'}, {'capacity': 9}, {'location_id': 'l2'}, {'description': 'x'}),
    ('locations', {'location_type_id': 'room', 'parent_id': 'l1'}, {'location_type_id': 'site'}, {'parent_id': 'l2'}, {'capacity': 3}),
    ('department_content', {'description': 'Old text', 'url': ''}, {'description': 'New text'}, {'url': 'https://example.test/policy'}, {'audience': {'everyone': True}}),
    ('rotation_templates', {'programme_id': 'g1', 'blocks': [{'rotation_type_id': 'a', 'length': 4, 'unit': 'weeks'}]}, {'programme_id': 'g2'}, {'blocks': []}, {'description': 'x'}),
    ('programme_memberships', {'person_id': 'p1', 'training_years': []}, {'person_id': 'p2'},
     {'training_years': [{'year': 1, 'starts_on': '2026-02-01', 'ends_on': '2026-06-01'}]}, {}),
    ('programme_memberships', {'ends_on': '2026-07-01', 'training_years': []},
     {'training_years': [{'year': 2, 'starts_on': '2026-03-01', 'ends_on': '2026-07-01'}]}, {'ends_on': '2026-05-01'}, {}),
    ('cohorts', {'programme_id': 'g1'}, {'programme_id': 'g2'}, {'ends_on': '2027-01-01'}, {'name': 'x'}),
    ('people', {'work_phone': '100', 'work_extension': '1'}, {'work_phone': '200'}, {'work_extension': '2'}, {'pager': '7'}),
])
def test_fields_of_one_group_are_one_question_with_one_answer(client_modules, kind, before, mine, theirs, apart):
    was = {**dict.fromkeys(apart), **ROW, **before}
    opened = {k: v for k, v in was.items() if k not in ('id', 'revision')}
    got, other = run(client_modules, MERGE, [case(kind, was, theirs, opened, mine), case(kind, was, apart, opened, mine)])
    assert got['asks'] == dict.fromkeys([*mine, *theirs], True)
    assert got['mine'] == {**opened, **mine}  # all of one side, never half of each
    assert got['theirs'] == {**opened, **theirs}
    assert other['asks'] == dict.fromkeys(apart, False) and other['theirs'] == {**opened, **mine, **apart}  # what stands on its own is not asked


def test_both_lists_are_written_out(client_modules):
    """"2 items" beside "2 items" would leave the choice to chance."""
    got = run(client_modules, """document.getElementById=()=>null;globalThis.window=globalThis;const {bulkWords:w}=await mod('bulk_change.js');
console.log(JSON.stringify(p.map(([kind,key,v])=>w.value(kind,key,v))));process.exit(0);""", [
        ['operating_calendars', 'week', [{'weekday': 0, 'windows': [{'start_time': '08:00', 'end_time': '12:00'}, {'start_time': '13:00', 'end_time': '16:00'}]},
                                         {'weekday': 1, 'windows': []}]],
        ['date_sets', 'entries', [{'id': 'e1', 'name': 'Founding day', 'repeat': 'once', 'first_day': '2026-02-22', 'last_day': '2026-02-22'}, {'id': 'e2', 'name': 'Second day', 'repeat': 'once', 'first_day': '2026-02-23', 'last_day': '2026-02-24'}]],
        ['assignment_types', 'requirements', [{'from_minute': 0, 'to_minute': None, 'minimum': 2, 'maximum': 3}, {'from_minute': 60, 'minimum': 1}]],
        ['services', 'mode', 'virtual'], ['event_types', 'default_tag_ids', []]])
    week, dates, staff, mode, none = got
    assert week.split('\n') == ['Mondays · 08:00–12:00, 13:00–16:00', 'Tuesdays'] or week.split('\n')[0].endswith('08:00–12:00, 13:00–16:00'), week
    assert len(dates.split('\n')) == 2 and 'Founding day' in dates and '24' in dates.split('\n')[1], dates
    assert len(staff.split('\n')) == 2 and 'Minimum: 2' in staff and 'Maximum: 3' in staff, staff
    assert mode == 'Virtual' and none == '—'



def test_two_versions_list_the_same_items_in_the_same_order(client_modules):
    """What one version leaves out is said there, not left to be guessed; what both leave out is not listed."""
    def hours(*spans):
        return [{'start_time': a, 'end_time': b} for a, b in spans]
    def day(weekday, *spans):
        return {'weekday': weekday, 'windows': hours(*spans)}
    def pair(first, second=None):
        return {'trainee_category_ids': ['Junior'], 'require_pairing': first, 'trainees_per_supervisor': second}
    got = run(client_modules, """document.getElementById=()=>null;globalThis.window=globalThis;const {bulkWords:w}=await mod('bulk_change.js');
console.log(JSON.stringify(p.map(([kind,key,a,b])=>w.both(kind,key,a,b).map(t=>t.split('\\n')))));process.exit(0);""", [
        # The form names every day, the record only its open ones, and Wednesday is open in one version only.
        ['operating_calendars', 'week', [day(6), day(0, ('08:00', '15:00')), day(1, ('08:00', '16:00')), *map(day, (2, 3, 4, 5))],
         [day(2, ('10:00', '12:00'), ('13:00', '14:00')), day(1, ('08:00', '12:00')), day(0, ('09:00', '16:00'))]],
        ['operating_calendars', 'overrides', [{'on': '2026-12-26', 'label': 'Second holiday', 'windows': []}],
         [{'on': '2026-12-25', 'label': 'Holiday', 'windows': []}, {'on': '2026-12-26', 'label': 'Second holiday', 'windows': hours(('09:00', '11:00'))}]],
        ['date_sets', 'entries', [{'id': 'e1', 'name': 'First', 'repeat': 'once'}, {'id': 'e3', 'name': 'Third', 'repeat': 'once'}],
         [{'id': 'e1', 'name': 'First', 'repeat': 'yearly'}, {'id': 'e2', 'name': 'Second', 'repeat': 'once'}, {'id': 'e3', 'name': 'Third', 'repeat': 'once'}]],
        ['date_sets', 'entries', [{'id': 'e1', 'name': 'First'}, {'id': 'e2', 'name': 'Second'}], [{'id': 'e2', 'name': 'Second'}, {'id': 'e1', 'name': 'First'}]],
        ['assignment_types', 'requirements', [{'minimum': 2, 'target': None}], [{'minimum': 2, 'target': 3}, {'from_minute': 60, 'minimum': 1}]],
        ['assignment_types', 'supervision', pair(True), pair(False, 2)],
        ['assignment_types', 'supervision', None, pair(True)],
        ['services', 'mode', 'virtual', 'physical']])
    week, dates, entries, order, staff, named, added, mode = got
    assert week == [['Mon · 08:00–15:00', 'Tue · 08:00–16:00', 'Wed · Closed'], ['Mon · 09:00–16:00', 'Tue · 08:00–12:00', 'Wed · 10:00–12:00, 13:00–14:00']]
    assert [[line.split(' · ')[1:] for line in side] for side in dates] == [[['—'], ['Second holiday', 'Closed']], [['Holiday', 'Closed'], ['Second holiday', '09:00–11:00']]]
    assert dates[0][0].split(' · ')[0] == dates[1][0].split(' · ')[0] != '—'
    assert [[line.split(' · ')[0] for line in side] for side in entries] == [['First', 'Third', 'Second']] * 2 and entries[0][2] == 'Second · —'
    assert order == [['First', 'Second'], ['Second', 'First']]  # another order is the difference itself
    assert staff == [['Minimum: 2 · Target: —', '—'], ['Minimum: 2 · Target: 3', staff[1][1]]] and 'Minimum: 1' in staff[1][1]
    assert [text for text in named[0][0].split(' · ')[1:]] and 'Yes' in named[0][0] and ': No' in named[1][0] and named[0][0].endswith(': —')
    assert added[0] == ['—'] and 'Yes' in added[1][0]
    assert mode == [['Virtual'], ['In person']]


def test_the_same_opening_hours_are_no_difference_when_one_side_leaves_out_the_closed_days(client_modules):
    def day(weekday, end):
        return {'weekday': weekday, 'windows': [{'start_time': '08:00', 'end_time': end}] if end else []}
    def week(*days):
        return {'definition': {'timezone': 'UTC', 'week': list(days)}}
    was = {**ROW, **week(day(1, '16:00'))}
    opened = {**FORM, **week(day(0, ''), day(1, '16:00'), day(2, ''))}
    agreed, both = run(client_modules, MERGE, [
        case('operating_calendars', was, week(day(1, '15:00')), opened, week(day(0, ''), day(1, '15:00'), day(2, ''))),
        case('operating_calendars', was, week(day(1, '12:00')), opened, week(day(0, ''), day(1, '15:00'), day(2, '')))])
    assert agreed['asks'] == {} and both['asks'] == {'definition.week': True}

def test_a_contact_the_form_leaves_out_stays_with_the_server(client_modules):
    was = {'id': 'p1', 'revision': 1, 'display_name': 'Sam Example', 'work_phone': '100', 'active': True}
    opened = {'display_name': 'Sam Example', 'active': True}  # JSON leaves an undefined work_phone out
    taken, typed = run(client_modules, MERGE.replace('p.map(c=>{', "p.map(c=>{c.opened.work_phone??=undefined;c.now.work_phone??=undefined;"), [
        case('people', was, {'work_phone': '200'}, opened), case('people', was, {'work_phone': '200'}, opened, {'work_phone': '300'})])
    assert taken['asks'] == {'work_phone': False} and 'work_phone' not in taken['theirs'] and taken['mine']['work_phone'] == '100'
    assert typed['asks'] == {'work_phone': True} and 'work_phone' not in typed['theirs'] and typed['mine']['work_phone'] == '300'


def test_the_same_change_by_both_is_no_question(client_modules):
    """The form leaves out what is empty or off; the server names it."""
    where = {'match': 'all', 'conditions': [{'field': 'roles', 'op': 'any', 'values': ['staff']}]}
    lists = {key: [] for key in ('roles', 'person_ids', 'category_ids', 'service_ids', 'programme_ids', 'capability_ids', 'tags')}
    everyone, staff = {'everyone': True, 'where': None, **lists}, {'everyone': False, 'where': where, **lists}
    entry = {'id': 'e1', 'name': 'Feast', 'repeat': 'once', 'first_day': '2026-10-01', 'last_day': '2026-10-02', 'last_day_of_month': False}
    full = {**entry, 'start_year': None, 'fixed_duration': False, 'overrides': []}
    rows = [('department_content', 'audience', everyone, {'everyone': True}, staff, {'everyone': False, 'where': where}),
            ('event_types', 'default_audience', everyone, {'everyone': True}, staff, {'everyone': False, 'where': where}),
            ('date_sets', 'entries', [full], [entry], [{**full, 'last_day_of_month': True}], [{**entry, 'last_day_of_month': True}])]
    same = [case(kind, {'id': 'r1', 'revision': 1, key: was}, {key: stored}, {key: opened}, {key: typed})
            for kind, key, was, opened, stored, typed in rows]
    apart = [{**row, 'latest': {**row['latest'], key: other}} for row, (_, key, *_), other in zip(same, rows, (
        {**staff, 'where': {**where, 'conditions': [{**where['conditions'][0], 'values': ['admin']}]}}, everyone, [{**full, 'last_day': '2026-10-03'}]), strict=True)]
    got = run(client_modules, MERGE, same + apart)
    assert [row['asks'] for row in got] == [{}, {}, {}, {'audience': True}, {}, {'entries': True}]


def test_a_clock_choice_of_a_series_is_compared_when_only_one_has_it(client_modules):
    """The form sends its clock choices only when they were changed there."""
    days, later = [{'weekday': 0, 'start_time': '01:30', 'end_time': '04:00'}], [{'weekday': 0, 'start_time': '02:30', 'end_time': '04:00'}]
    first, second = {'2026-10-25': {'start': 'first', 'end': None}}, {'2026-10-25': {'start': 'second', 'end': None}}

    def series(days, choices=None):
        return {'definition': {'days': days, **({'time_overrides': choices} if choices else {})}}
    row, form = {'id': 's1', 'revision': 1, 'name': 'Weekly', **series(days)}, {'name': 'Weekly', **series(days)}
    chosen = {**row, **series(days, first)}
    mine = {'definition': {'days': later, 'time_overrides': second}}
    theirs_new, theirs_gone, only_theirs, both_new = run(client_modules, MERGE, [
        case('recurring_series', row, series(days, first), form, series(later)),
        case('recurring_series', chosen, series(days), form, series(later)),
        case('recurring_series', row, series(days, first), form, {'name': 'Weekly 2'}),
        case('recurring_series', row, series([*days, {**days[0], 'weekday': 1}]), form, mine)])
    clock = 'definition.time_overrides'
    assert theirs_new['asks'][clock] and theirs_gone['asks'][clock] and only_theirs['asks'] == {clock: False}
    # Mine: the choices as they were when the form opened, sent by name so that the server does not keep the others.
    assert theirs_new['mine']['definition'] == {'days': later, 'time_overrides': {}}
    assert theirs_gone['mine']['definition'] == {'days': later, 'time_overrides': first}
    # Theirs: left out, and the server keeps what is stored.
    assert all('time_overrides' not in got['theirs']['definition'] for got in (theirs_new, theirs_gone, only_theirs, both_new))
    assert both_new['asks'][clock] and both_new['mine']['definition'] == mine['definition']


def test_the_date_sets_of_a_series_are_one_question_with_its_other_settings(client_modules):
    """A stored series leaves out an empty list of date sets; its form always sends both lists."""
    def series(weeks, **sets):
        return {'definition': {'interval_weeks': weeks, **sets}}
    none = {'excluded_date_set_ids': [], 'suspend_default_date_set_ids': []}
    skips = {**none, 'excluded_date_set_ids': ['holidays']}
    suspends = {**none, 'suspend_default_date_set_ids': ['holidays']}
    plain = {'id': 's1', 'revision': 1, 'name': 'Weekly', **series(1)}
    skipping = {**plain, **series(1, excluded_date_set_ids=['holidays'])}
    suspending = {**plain, **series(1, suspend_default_date_set_ids=['holidays'])}
    form, form_skipping = {'name': 'Weekly', **series(1, **none)}, {'name': 'Weekly', **series(1, **skips)}
    form_suspending = {'name': 'Weekly', **series(1, **suspends)}
    (added, both, removed, removed_suspend, mine_skip_theirs_weeks, mine_suspend_theirs_weeks,
     cross_lists, both_same_skip, both_same_suspend, untouched) = run(client_modules, MERGE, [
        case('recurring_series', plain, series(1, excluded_date_set_ids=['holidays']), form, {'name': 'Weekly 2'}),
        case('recurring_series', plain, series(1, excluded_date_set_ids=['holidays']), form, series(2, **none)),
        case('recurring_series', skipping, series(1), form_skipping, series(2, **skips)),
        case('recurring_series', suspending, series(1), form_suspending, series(2, **suspends)),
        case('recurring_series', plain, series(2), form, series(1, **skips)),
        case('recurring_series', plain, series(2), form, series(1, **suspends)),
        case('recurring_series', plain, series(1, suspend_default_date_set_ids=['holidays']), form, series(1, **skips)),
        case('recurring_series', plain, series(1, excluded_date_set_ids=['winter']), form,
             series(1, **{**none, 'excluded_date_set_ids': ['summer']})),
        case('recurring_series', plain, series(1, suspend_default_date_set_ids=['winter']), form,
             series(1, **{**none, 'suspend_default_date_set_ids': ['summer']})),
        case('recurring_series', plain, {'name': 'Weekly 2'}, form, {'description': 'Note'})])
    skip_path, suspend_path = 'definition.excluded_date_set_ids', 'definition.suspend_default_date_set_ids'
    assert added['asks'] == {skip_path: False} and added['theirs'] == {'name': 'Weekly 2', **series(1, **skips)}
    assert both['asks'] == removed['asks'] == {skip_path: True, 'definition.interval_weeks': True}
    assert both['mine'] == {'name': 'Weekly', **series(2, **none)} and both['theirs'] == {'name': 'Weekly', **series(1, **skips)}
    # Taken away by the other person: sent as an explicit empty list.
    assert removed['mine'] == {'name': 'Weekly', **series(2, **skips)}
    assert removed['theirs'] == {'name': 'Weekly', **series(1, **none)}
    assert removed_suspend['asks'] == {suspend_path: True, 'definition.interval_weeks': True}
    assert removed_suspend['mine'] == {'name': 'Weekly', **series(2, **suspends)}
    assert removed_suspend['theirs'] == {'name': 'Weekly', **series(1, **none)}
    # Mine adds a date set while theirs changes the interval: each side stays whole, never mixed.
    assert mine_skip_theirs_weeks['asks'] == {skip_path: True, 'definition.interval_weeks': True}
    assert mine_skip_theirs_weeks['mine'] == {'name': 'Weekly', **series(1, **skips)}
    assert mine_skip_theirs_weeks['theirs'] == {'name': 'Weekly', **series(2, **none)}
    assert mine_suspend_theirs_weeks['asks'] == {suspend_path: True, 'definition.interval_weeks': True}
    assert mine_suspend_theirs_weeks['mine'] == {'name': 'Weekly', **series(1, **suspends)}
    assert mine_suspend_theirs_weeks['theirs'] == {'name': 'Weekly', **series(2, **none)}
    # Mine changes one list while theirs changes the other: one question, wholly one version.
    assert cross_lists['asks'] == {skip_path: True, suspend_path: True}
    assert cross_lists['mine'] == {'name': 'Weekly', **series(1, **skips)}
    assert cross_lists['theirs'] == {'name': 'Weekly', **series(1, **suspends)}
    # Both change the same list.
    assert both_same_skip['asks'] == {skip_path: True}
    assert both_same_skip['mine'] == {'name': 'Weekly', **series(1, **{**none, 'excluded_date_set_ids': ['summer']})}
    assert both_same_skip['theirs'] == {'name': 'Weekly', **series(1, **{**none, 'excluded_date_set_ids': ['winter']})}
    assert both_same_suspend['asks'] == {suspend_path: True}
    assert both_same_suspend['mine'] == {'name': 'Weekly', **series(1, **{**none, 'suspend_default_date_set_ids': ['summer']})}
    assert both_same_suspend['theirs'] == {'name': 'Weekly', **series(1, **{**none, 'suspend_default_date_set_ids': ['winter']})}
    # Healthy case: nobody touches either list, and no question appears.
    assert untouched['asks'] == {'name': False}
    assert untouched['theirs'] == {'name': 'Weekly 2', 'description': 'Note', **series(1, **none)}


@pytest.mark.parametrize('field', ['excluded_date_set_ids', 'suspend_default_date_set_ids'])
def test_a_series_date_set_added_then_removed_across_revisions_still_asks(client_modules, field):
    """The other person adds a date set on rev 2 and removes it on rev 3: rev 3 omits it again, yet still asks."""
    row = {'id': 's1', 'revision': 1, 'name': 'Weekly', 'definition': {'interval_weeks': 1}}
    none = {'excluded_date_set_ids': [], 'suspend_default_date_set_ids': []}
    got = run(client_modules, r"""
document.getElementById=()=>null;globalThis.window=globalThis;
const m=await mod('two_editors.js'),dom=await mod('dom.js'),api=await mod('api.js');
const {row,field,none}=p,stale=new api.ApiError('STALE_REVISION','x',409);
let record={...row,revision:2,definition:{interval_weeks:1,[field]:['holidays']}};
globalThis.fetch=async u=>json(String(u).includes('/api/catalogues')?{recurring_series:[record]}:{});
const form=dom.el('form',{}),typed={name:'Weekly',definition:{interval_weeks:1,...none}};document.body.append(form);
const both=m.twoEditors(form,'recurring_series',row,()=>structuredClone(typed),(await mod('bulk_change.js')).bulkWords);
const slot=form.querySelector('.two-editors'),radios=()=>slot.querySelectorAll('input');
const pick=r=>{for(const x of radios())x.checked=x===r;r.dispatchEvent(new Event('change',{bubbles:true}));};
typed.definition[field]=['summer'];
form.dispatchEvent(new Event('submit'));await both.refused(stale);
record={...row,revision:3,definition:{interval_weeks:1}};
form.dispatchEvent(new Event('submit'));await both.refused(stale);
let blocked=false;try{both.settled();}catch(e){blocked=e.message.includes('Choose');}
const out={revision:both.revision(),blocked,checked:radios().map(r=>!!r.checked)};
if(blocked){pick(radios()[1]);both.settled();out.theirs=both.value();pick(radios()[0]);out.mine=both.value();}
console.log(JSON.stringify(out));process.exit(0);""", {'row': row, 'field': field, 'none': none})
    assert got['revision'] == 3 and got['blocked'] is True and got['checked'] == [False, False]
    assert got['theirs'] == {'name': 'Weekly', 'definition': {'interval_weeks': 1, **none}}
    assert got['mine'] == {'name': 'Weekly', 'definition': {'interval_weeks': 1, **none, field: ['summer']}}


def test_omitted_optional_definition_settings_are_not_mixed_or_lost(client_modules):
    """Operating calendar date_set_rules and duty type mandatory_compensation are omitted by the server when empty/unset."""
    day_a = [{'weekday': 0, 'windows': [{'start_time': '08:00', 'end_time': '16:00'}]}]
    day_b = [{'weekday': 0, 'windows': [{'start_time': '09:00', 'end_time': '17:00'}]}]
    rule_a = [{'date_set_id': 'ds1', 'entry_names': [], 'windows': []}]
    cal_plain = {'id': 'c1', 'revision': 1, 'name': 'Main', 'definition': {'timezone': 'UTC', 'week': day_a, 'overrides': []}}
    cal_with_rule = {**cal_plain, 'definition': {**cal_plain['definition'], 'date_set_rules': rule_a}}
    cal_form = {'name': 'Main', 'definition': {'timezone': 'UTC', 'week': day_a, 'overrides': [], 'date_set_rules': []}}
    cal_form_rule = {'name': 'Main', 'definition': {'timezone': 'UTC', 'week': day_a, 'overrides': [], 'date_set_rules': rule_a}}

    terms_a = {'date_set_id': 'ds1', 'participation': 'staff', 'overtime_rate_bps': 15000}
    duty_plain = {'id': 'd1', 'revision': 1, 'name': 'Clinic', 'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 480}}
    duty_form = {'name': 'Clinic', 'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 480}}

    cal_mix, cal_removed, cal_clean, duty_mix, duty_clean = run(client_modules, MERGE, [
        case('operating_calendars', cal_plain, {'definition': {**cal_plain['definition'], 'week': day_b}},
             cal_form, {'definition': {**cal_form['definition'], 'date_set_rules': rule_a}}),
        case('operating_calendars', cal_with_rule, {'definition': cal_plain['definition']},
             cal_form_rule, {'definition': {**cal_form_rule['definition'], 'week': day_b}}),
        case('operating_calendars', cal_plain, {'name': 'Main 2'}, cal_form, {'description': 'Note'}),
        case('assignment_types', duty_plain, {'definition': {**duty_plain['definition'], 'maximum_duration_minutes': 600}},
             duty_form, {'definition': {**duty_form['definition'], 'mandatory_compensation': terms_a}}),
        case('assignment_types', duty_plain, {'name': 'Clinic 2'}, duty_form, {'description': 'Note'}),
    ])
    assert cal_mix['asks'] == {'definition.week': True, 'definition.date_set_rules': True}
    assert cal_mix['mine']['definition'] == {**cal_form['definition'], 'date_set_rules': rule_a}
    assert cal_mix['theirs']['definition'] == {**cal_form['definition'], 'week': day_b}
    assert cal_removed['asks'] == {'definition.week': True, 'definition.date_set_rules': True}
    assert cal_removed['theirs']['definition'] == {**cal_form['definition'], 'date_set_rules': []}
    assert cal_clean['asks'] == {'name': False}
    assert duty_mix['asks'] == {'definition.maximum_duration_minutes': True, 'definition.mandatory_compensation': True}
    assert duty_mix['mine']['definition'] == {**duty_form['definition'], 'mandatory_compensation': terms_a}
    assert duty_mix['theirs']['definition'] == {'purpose': 'staffed', 'maximum_duration_minutes': 600}
    assert duty_clean['asks'] == {'name': False} and 'mandatory_compensation' not in duty_clean['theirs']['definition']


def test_other_persons_compensation_change_asks_and_keeps_one_whole_version(client_modules):
    """The form omits mandatory_compensation while unchanged; another editor's change still asks and never mixes versions."""
    terms_a = {'date_set_id': 'ds1', 'participation': 'staff', 'overtime_rate_bps': 15000}
    terms_b = {'date_set_id': 'ds1', 'participation': 'supervisor', 'overtime_rate_bps': 20000}
    plain = {'id': 'd1', 'revision': 1, 'name': 'Clinic', 'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 480}}
    with_a = {**plain, 'definition': {**plain['definition'], 'mandatory_compensation': terms_a}}
    with_b = {**plain, 'definition': {**plain['definition'], 'mandatory_compensation': terms_b}}
    form = {'name': 'Clinic', 'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 480}}
    edited = {'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 600}}

    added, changed, removed, apart, unauthorised, healthy = run(client_modules, MERGE, [
        case('assignment_types', plain, {'definition': with_a['definition']}, form, edited),
        case('assignment_types', with_a, {'definition': with_b['definition']}, form, edited),
        case('assignment_types', with_a, {'definition': plain['definition']}, form, edited),
        case('assignment_types', plain, {'definition': with_a['definition']}, form, {'name': 'Clinic 2'}),
        # A reader without permission for compensation terms never sees the field in `was` or `latest`.
        case('assignment_types', plain, {}, form, edited),
        # Healthy case: nothing changed elsewhere.
        case('assignment_types', with_a, {}, form, edited),
    ])
    both = {'definition.maximum_duration_minutes': True, 'definition.mandatory_compensation': True}
    assert added['asks'] == changed['asks'] == removed['asks'] == both
    assert added['mine']['definition'] == {'purpose': 'staffed', 'maximum_duration_minutes': 600, 'mandatory_compensation': None}
    assert changed['mine']['definition'] == {'purpose': 'staffed', 'maximum_duration_minutes': 600, 'mandatory_compensation': terms_a}
    assert removed['mine']['definition'] == {'purpose': 'staffed', 'maximum_duration_minutes': 600, 'mandatory_compensation': terms_a}
    for got in (added, changed, removed):
        assert got['theirs']['definition'] == {'purpose': 'staffed', 'maximum_duration_minutes': 480}
    assert apart['asks'] == {'definition.mandatory_compensation': False}
    assert apart['theirs'] == {'name': 'Clinic 2', 'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 480}}
    assert unauthorised['asks'] == {} and 'mandatory_compensation' not in unauthorised['theirs']['definition']
    assert healthy['asks'] == {} and 'mandatory_compensation' not in healthy['theirs']['definition']


def test_unreadable_open_sends_changed_fields_on_use_theirs(client_modules):
    """When the form could not read the stored record on open (`opened={}`), Use theirs sends every changed visible field."""
    terms_a = {'date_set_id': 'ds1', 'participation': 'staff', 'overtime_rate_bps': 15000}
    sup_a = {'trainee_category_ids': ['c1'], 'capability_id': 'cap1', 'trainees_per_supervisor': 2, 'require_pairing': False}
    sup_b = {'trainee_category_ids': ['c1'], 'capability_id': 'cap1', 'trainees_per_supervisor': 3, 'require_pairing': True}
    duty_was = {'id': 'd1', 'revision': 1, 'name': 'Clinic', 'starts_on': '2026-01-01', 'ends_on': None, 'active': True,
                'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 480, 'supervision': sup_a}}
    duty_latest = {'name': 'Clinic 2', 'definition': {'purpose': 'staffed', 'maximum_duration_minutes': 600,
                                                      'supervision': sup_b, 'mandatory_compensation': terms_a}}
    duty_now = {k: v for k, v in duty_was.items() if k not in ('id', 'revision')}

    days = [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}]
    clock = {'2026-10-25': {'start': '2026-10-25T01:30:00Z', 'end': None}}
    series_was = {'id': 's1', 'revision': 1, 'name': 'Weekly', 'assignment_type_id': 't1', 'location_id': 'l1',
                  'starts_on': '2026-01-01', 'ends_on': None, 'active': True,
                  'definition': {'days': days, 'interval_weeks': 1, 'usual_assignees_fixed': True}}
    series_latest = {'name': 'Weekly 2', 'definition': {'days': days, 'interval_weeks': 2, 'usual_assignees_fixed': False,
                                                        'excluded_date_set_ids': ['holidays'], 'time_overrides': clock}}
    series_now = {k: v for k, v in series_was.items() if k not in ('id', 'revision')}
    series_now['definition'] = {**series_now['definition'], 'excluded_date_set_ids': [], 'suspend_default_date_set_ids': []}

    person_was = {'id': 'p1', 'revision': 1, 'display_name': 'Sam Example', 'title': 'Registrar',
                  'directory_section': 'General', 'work_phone': '100', 'active': True}
    person_latest = {'display_name': 'Dr Sam Example', 'title': 'Consultant', 'directory_section': 'Cardiology', 'work_phone': '200'}
    person_now = {'display_name': 'Sam Example', 'title': 'Registrar', 'directory_section': 'General', 'active': True}

    duty, series, person = run(client_modules, MERGE, [
        case('assignment_types', duty_was, duty_latest, {}, duty_now),
        case('recurring_series', series_was, series_latest, {}, series_now),
        case('people', person_was, person_latest, {}, person_now),
    ])
    assert duty['theirs']['name'] == 'Clinic 2'
    assert duty['theirs']['definition'] == {'purpose': 'staffed', 'maximum_duration_minutes': 600, 'supervision': sup_b}
    assert series['theirs']['name'] == 'Weekly 2'
    assert series['theirs']['definition'] == {
        'days': days, 'interval_weeks': 2, 'usual_assignees_fixed': False,
        'excluded_date_set_ids': ['holidays'], 'suspend_default_date_set_ids': [],
    }
    assert person['theirs'] == {'display_name': 'Dr Sam Example', 'title': 'Consultant', 'directory_section': 'Cardiology', 'active': True}
    assert 'work_extension' not in person['asks'] and 'pager' not in person['asks']


def test_hidden_contacts_stay_omitted_while_visible_omitted_contacts_are_compared(client_modules):
    """Hidden contacts are never shown or sent; visible contacts omitted by the form are still compared."""
    visible_was = {'id': 'p1', 'revision': 1, 'display_name': 'Sam Example', 'pager': '5', 'active': True}
    hidden_was = {'id': 'p2', 'revision': 1, 'display_name': 'Pat Example', 'active': True}
    form = {'display_name': 'Sam Example', 'active': True}
    hidden_form = {'display_name': 'Pat Example', 'active': True}

    changed_pager, hidden_only, healthy = run(client_modules, MERGE, [
        case('people', visible_was, {'pager': '6'}, {}, {**form, 'display_name': 'Sam Edited'}),
        case('people', hidden_was, {}, hidden_form, {'display_name': 'Pat Edited'}),
        case('people', visible_was, {}, form, {'display_name': 'Sam Edited'}),
    ])
    assert changed_pager['asks'] == {'pager': False}
    assert 'pager' not in changed_pager['theirs'] and changed_pager['mine']['pager'] == '5'
    assert 'work_phone' not in changed_pager['asks'] and 'work_extension' not in changed_pager['asks']
    assert hidden_only['asks'] == {}
    assert all(k not in hidden_only['theirs'] and k not in hidden_only['mine'] for k in ('work_phone', 'work_extension', 'pager'))
    assert healthy['asks'] == {}
    assert all(k not in healthy['theirs'] and k not in healthy['mine'] for k in ('work_phone', 'work_extension', 'pager'))


def test_what_the_form_does_not_show_never_asks_and_is_sent_as_stored_now(client_modules):
    """A rotation's mentor, a duty type's old lead cap and a date set's exceptions have no control in their forms."""
    rotation = {'id': 'r1', 'revision': 1, 'person_id': 'a', 'mentor_id': 'm1', 'service_id': 's1', 'starts_on': '2026-01-01', 'ends_on': '2026-03-01'}
    form = {k: v for k, v in rotation.items() if k not in ('id', 'revision')}
    lead = {'minimum': 1, 'maximum': 2, 'most_turns': 2, 'most_turns_per': 'month'}
    duty = {'id': 'd1', 'revision': 1, 'name': 'Clinic', 'definition': {'lead': lead, 'supervision': {'trainees_per_supervisor': 2, 'programme_required': True}}}
    duty_form = {'name': 'Clinic', 'definition': {'lead': lead, 'supervision': {'trainees_per_supervisor': 2}}}  # left to the server
    later = {**lead, 'most_turns': 5, 'most_turns_per': 'week'}
    limit = {'trainees_per_supervisor': 2}
    entry = {'id': 'e1', 'name': 'Feast', 'repeat': 'yearly_hijri', 'first_day': '1448-10-01', 'overrides': [{'year': 1448, 'first_day': 'old'}]}
    moved = {**entry, 'overrides': [{'year': 1448, 'first_day': 'new'}]}
    days = {'id': 'x1', 'revision': 1, 'name': 'Feasts', 'entries': [entry]}
    days_form = {'name': 'Feasts', 'entries': [entry]}

    def definition(**changed):
        return {'definition': {**duty_form['definition'], **changed}}
    alone, other_person, cap, both_leads, lead_gone, repeat, renamed = run(client_modules, MERGE.replace(
        'mine:m.merged', 'keys:JSON.stringify(d),mine:m.merged'), [
        case('rotations', rotation, {'mentor_id': 'm2'}, form, {'service_id': 's2'}),
        case('rotations', rotation, {'mentor_id': 'm2', 'person_id': 'b'}, form, {'service_id': 's2'}),
        case('assignment_types', duty, {'definition': {'lead': later, 'supervision': limit}}, duty_form, {'name': 'Clinic 2'}),
        case('assignment_types', duty, {'definition': {'lead': {**later, 'minimum': 2}, 'supervision': duty['definition']['supervision']}}, duty_form, definition(lead={**lead, 'maximum': 3})),
        case('assignment_types', duty, {'definition': {'lead': None, 'supervision': None}}, duty_form, definition(lead={**lead, 'maximum': 3})),
        case('date_sets', days, {'entries': [moved]}, days_form, {'entries': [{**entry, 'repeat': 'once', 'overrides': []}]}),
        case('date_sets', days, {'entries': [{**moved, 'first_day': '1448-10-02'}]}, days_form, {'entries': [{**entry, 'name': 'Feast day'}]})])
    # Only the mentor changed: nothing is shown or asked, and the new mentor is kept.
    assert alone['asks'] == {} and alone['mine'] == {**form, 'service_id': 's2', 'mentor_id': 'm2'}
    # Part of a question that is asked: the answer decides the person, not the mentor, who stays as stored now.
    assert other_person['asks'] == {'person_id': True, 'service_id': True}
    assert [(other_person[side]['person_id'], other_person[side]['mentor_id']) for side in ('mine', 'theirs')] == [('a', 'm2'), ('b', 'm2')]
    assert cap['asks'] == {} and cap['mine'] == {'name': 'Clinic 2', 'definition': {'lead': later, 'supervision': limit}}
    assert both_leads['asks'] == {'definition.lead': True}
    assert both_leads['mine']['definition']['lead'] == {**later, 'maximum': 3} and both_leads['theirs']['definition']['lead'] == {**later, 'minimum': 2}
    # A part that the other person took away and this one keeps is sent whole; the server decides (it refuses a team lead).
    assert lead_gone['mine']['definition'] == {'lead': {**lead, 'maximum': 3}, 'supervision': duty['definition']['supervision']}
    assert lead_gone['theirs']['definition'] == {'lead': None, 'supervision': None}
    # Exceptions belong to the way an entry repeats: once that changes there are none.
    assert repeat['asks'] == {} and repeat['mine']['entries'][0]['overrides'] == []
    assert renamed['asks'] == {'entries': True} and renamed['mine']['entries'] == [{**moved, 'name': 'Feast day'}]
    assert renamed['theirs']['entries'] == [{**moved, 'first_day': '1448-10-02'}]
    for got in (alone, other_person, cap, both_leads, lead_gone, repeat, renamed):
        assert not any(word in got['keys'] for word in ('mentor', 'most_turns', 'programme_required', 'overrides'))


def test_a_further_change_of_what_the_form_does_not_show_keeps_the_answer(client_modules):
    row = {'id': 'r1', 'revision': 1, 'name': 'Pager', 'kind': 'pager', 'icon': 'a'}
    got = run(client_modules, r"""
document.getElementById=()=>null;globalThis.window=globalThis;
const m=await mod('two_editors.js'),dom=await mod('dom.js'),api=await mod('api.js');
let record={...p,revision:2,name:'Bleep',icon:'b'};globalThis.fetch=async u=>json(String(u).includes('/api/catalogues')?{contact_types:[record]}:{});
const form=dom.el('form',{}),typed={name:'Pager',kind:'pager',icon:'a'};document.body.append(form);
const both=m.twoEditors(form,'contact_types',p,()=>({...typed}),(await mod('bulk_change.js')).bulkWords),stale=new api.ApiError('STALE_REVISION','x',409);
const radios=()=>form.querySelectorAll('.two-editors input'),state=()=>[radios().map(r=>!!r.checked),both.value()];
typed.name='Pager 2';await both.refused(stale);radios()[0].checked=true;radios()[0].dispatchEvent(new Event('change',{bubbles:true}));
const out=[state()];record={...record,revision:3,icon:'c'};await both.refused(stale);out.push(state());
console.log(JSON.stringify(out));process.exit(0);""", row)
    assert got == [[[True, False], {'name': 'Pager 2', 'kind': 'pager', 'icon': 'b'}], [[True, False], {'name': 'Pager 2', 'kind': 'pager', 'icon': 'c'}]]


def test_the_form_shows_both_versions_and_notices_a_further_change(client_modules):
    later = [{**ROW, 'revision': 4, 'name': 'North and east', 'mode': 'virtual'}, {**ROW, 'revision': 5, 'name': 'North and west', 'mode': 'virtual'}]
    got = run(client_modules, r"""
document.getElementById=()=>null;globalThis.window=globalThis;
const m=await mod('two_editors.js'),dom=await mod('dom.js'),api=await mod('api.js');
let record=p.later[0];globalThis.fetch=async u=>json(String(u).includes('/api/catalogues')?{people:[],services:[record]}:{});
const form=dom.el('form',{}),typed={...p.form};document.body.append(form);
const both=m.twoEditors(form,'services',p.row,()=>({...typed}),(await mod('bulk_change.js')).bulkWords),stale=new api.ApiError('STALE_REVISION','Another session changed this record',409);
const slot=form.querySelector('.two-editors'),radios=()=>slot.querySelectorAll('input'),pick=r=>{for(const x of radios())if(x.attrs.name===r.attrs.name)x.checked=x===r;r.dispatchEvent(new Event('change',{bubbles:true}));};
const lines=()=>slot.querySelectorAll('tr').map(x=>x.textContent),out={hidden:slot.hidden,other:await both.refused(new api.ApiError('NAME_TAKEN','x',409))};
typed.name='Clinic N';
out.shown=[await both.refused(stale),slot.hidden,both.revision(),lines(),radios().map(r=>!!r.checked)];
pick(radios()[0]);out.mine=both.value();
record=p.later[1];await both.refused(stale);
out.again=[both.revision(),lines(),radios().map(r=>!!r.checked)];
pick(radios()[1]);out.theirs=both.value();out.typed=typed;out.failures=failures;
record={...record,revision:6,name:p.row.name};form.dispatchEvent(new Event('submit'));await both.refused(stale);
let blocked=false;try{both.settled();}catch(e){blocked=e.message.includes('Choose');}
out.restored=[both.revision(),blocked,radios().map(r=>!!r.checked),lines()[1]];
if(blocked){pick(radios()[1]);both.settled();out.retry=both.value();}
console.log(JSON.stringify(out));process.exit(0);""", {'row': ROW, 'form': FORM, 'later': later})
    assert got['hidden'] is True and got['other'] is False
    shown, hidden, revision, lines, checked = got['shown']
    assert (shown, hidden, revision) == (True, False, 4)
    assert [re.sub(r'\s+', ' ', x) for x in lines][1:] == ['NameClinic NNorth and east', lines[2]] and 'Mode' in lines[2] or 'mode' in lines[2]
    assert checked == [False, False, False, True]  # the name waits for an answer, the mode is taken over
    assert got['mine']['name'] == 'Clinic N' and got['mine']['mode'] == 'virtual'
    assert got['again'][0] == 5 and 'North and west' in got['again'][1][1] and got['again'][2] == [False, False, False, True]
    assert got['restored'] == [6, True, [False, False, False, True], 'NameClinic NNorth clinic']
    assert got['retry'] == {**FORM, 'mode': 'virtual'}
    assert got['theirs']['name'] == 'North and west' and got['typed']['name'] == 'Clinic N' and got['failures'] == []


def test_a_group_is_one_row_and_typing_after_theirs_asks_again(client_modules):
    got = run(client_modules, r"""
document.getElementById=()=>null;globalThis.window=globalThis;
const m=await mod('two_editors.js'),dom=await mod('dom.js'),api=await mod('api.js');
globalThis.fetch=async u=>json(String(u).includes('/api/catalogues')?{people:[],services:[p.later]}:{});
const form=dom.el('form',{}),typed={...p.form};document.body.append(form);
const both=m.twoEditors(form,'services',p.row,()=>({...typed}),(await mod('bulk_change.js')).bulkWords);
const slot=form.querySelector('.two-editors'),radios=()=>slot.querySelectorAll('input'),pick=r=>{for(const x of radios())x.checked=x===r;r.dispatchEvent(new Event('change',{bubbles:true}));};
const open=()=>!radios().some(r=>r.checked),type=(k,v)=>{typed[k]=v;form.dispatchEvent(new Event('input',{bubbles:true}));};
typed.starts_on='2026-03-01';form.dispatchEvent(new Event('submit'));
await both.refused(new api.ApiError('STALE_REVISION','x',409));
const out={rows:slot.querySelectorAll('tr').map(r=>r.querySelectorAll('.two-editors-line').map(x=>x.textContent)).filter(r=>r.length),names:radios().map(r=>r.attrs['aria-label']),open:open()};
pick(radios()[1]);out.theirs=[open(),both.value().starts_on,both.value().ends_on];
type('starts_on','2026-04-01');out.typed=open();
pick(radios()[0]);type('starts_on','2026-05-01');out.mine=[open(),both.value().starts_on,both.value().ends_on];
console.log(JSON.stringify(out));process.exit(0);""", {'row': ROW, 'form': FORM, 'later': {**ROW, 'revision': 4, 'ends_on': '2026-03-01'}})
    (lines,) = got['rows']
    assert len(lines) == 4 and [x.split(':')[0] for x in lines[:2]] == [x.split(':')[0] for x in lines[2:]]  # both dates on both sides
    assert '28 Feb 2026' in lines[3] and '1 Mar 2026' in lines[0]  # the end as the last day included
    assert len(got['names']) == 2 and got['names'][0].endswith('Use mine') and '28 Feb 2026' in got['names'][1]
    assert got['open'] is True and got['theirs'] == [False, '2026-01-01', '2026-03-01']
    assert got['typed'] is True  # what is typed after "Use theirs" is not dropped
    assert got['mine'] == [False, '2026-05-01', None]
