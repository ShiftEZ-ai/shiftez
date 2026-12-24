"""Record lists as one short line: the usual answer is silent, what is set stands out, two chips at most, and what is
missing is said once with how many records miss it."""
import json
import subprocess

from tests.test_client_settings_footer import FOOTER_DOM


def node(client_modules, body):
    script = FOOTER_DOM + f"""
const {{factsOf,factChips,missingOf,gapsOf,needsMark,numberCell,saidOnce,usualHours}} = await import({json.dumps((client_modules / 'record_list.js').as_uri())});
const nameOf=(kind,id)=>id.toUpperCase(),words=(kind,row)=>factsOf(kind,row,nameOf).map(f=>f.text);let out;
{body}
console.log(JSON.stringify(out));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_only_what_differs_from_the_usual_is_said(client_modules):
    out = node(client_modules, """
out={usual:words('services',{mode:'physical',calendar_id:null}),set:words('services',{mode:'virtual',calendar_id:'weekdays'}),
  any:words('assignment_types',{definition:{}}),own:words('assignment_types',{definition:{default_timing:{start_time:'08:00',end_time:'16:00'},allowed_location_type_ids:['ward']}}),
  top:words('locations',{}),inside:words('locations',{parent_id:'main'}),leave:words('leave_types',{counts_as_unavailable:true})};
""")
    assert out == {'usual': [], 'set': ['Virtual', 'WEEKDAYS'], 'any': [], 'own': ['08:00–16:00', 'WARD'], 'top': [], 'inside': ['MAIN'], 'leave': []}


def test_two_chips_then_a_count_that_names_the_rest(client_modules):
    out = node(client_modules, """
const box=factChips(factsOf('assignment_types',{definition:{default_timing:{start_time:'08:00',end_time:'16:00'},allowed_location_type_ids:['a','b','c']}},nameOf));
out={chips:box.querySelectorAll('.rec-chip').length,more:box.querySelector('.rec-more').textContent};
""")
    assert out == {'chips': 2, 'more': '+2 more: B, C'}


def test_a_gap_is_said_once_with_how_many_and_an_inactive_record_has_none(client_modules):
    out = node(client_modules, """
const rows=[{mode:null,calendar_id:null,active:true},{mode:'virtual',calendar_id:null,active:true},{mode:null,calendar_id:null,active:false}];
out=gapsOf('services',rows).map(g=>[g.text,g.count,g.most,g.filter]);
""")
    assert out == [['Mode not set', 1, False, ['c0', 'Not specified']], ['Opening hours not set', 2, True, ['c1', 'Not set']]]


def test_a_mode_nobody_chose_is_missing_and_said_once_when_most_have_none(client_modules):
    """The contract stores 'unspecified', not nothing: it is no mode, and never passes for one."""
    out = node(client_modules, """
const row=mode=>({mode,calendar_id:'day',active:true}),rows=[row('unspecified'),row('unspecified'),row('unspecified'),row('virtual'),row('physical')],gaps=gapsOf('services',rows);
out={missing:rows.map(r=>missingOf('services',r).map(m=>m.text)),gaps:gaps.map(g=>[g.text,g.count,g.most]),
  chips:rows.map(r=>factsOf('services',r,nameOf,'day',true).map(f=>f.text)),few:gapsOf('services',[row('unspecified'),row('physical')]).map(g=>g.most)};
""")
    assert out['missing'] == [['Mode not set'], ['Mode not set'], ['Mode not set'], [], []]
    assert out['gaps'] == [['Mode not set', 3, True]] and out['few'] == [False]
    assert out['chips'] == [[], [], [], ['Virtual'], ['In person']]  # the ones that have a mode say it


def test_what_many_miss_is_a_button_with_its_count_that_lists_them(client_modules):
    out = node(client_modules, """
let asked=null;const gaps=gapsOf('services',[{mode:'unspecified',calendar_id:'day'},{mode:'unspecified',calendar_id:'day'},{mode:'virtual',calendar_id:'day'}]);
const said=saidOnce(gaps,m=>{asked=m.filter;}),pressable=said.querySelectorAll('button');pressable[0].click();
out={buttons:pressable.map(b=>b.textContent),asked};
""")
    assert out == {'buttons': ['Mode not set · 2'], 'asked': ['c0', 'Not specified']}


def test_the_hours_most_services_keep_are_said_once_and_a_row_names_only_other_hours(client_modules):
    out = node(client_modules, """
const row=(calendar_id,active=true)=>({mode:'physical',calendar_id,active}),rows=[row('day'),row('day'),row('late'),row(null)],usual=usualHours('services',rows);
out={usual,rows:rows.map(r=>factsOf('services',r,nameOf,usual).map(f=>f.text)),said:saidOnce([],()=>{},nameOf('',usual)).textContent,
  alone:usualHours('services',[row('day'),row('late')]),other:usualHours('locations',rows),none:saidOnce([],()=>{})};
""")
    # Hours that are not set stay marked, so a silent row always means the usual hours.
    assert out == {'usual': 'day', 'rows': [[], [], ['LATE'], []], 'said': 'Usual hours: DAY', 'alone': '', 'other': '', 'none': None}


def test_a_mark_says_what_is_missing_in_a_word_and_in_full_to_a_screen_reader(client_modules):
    out = node(client_modules, """
const mark=needsMark(missingOf('services',{mode:null,calendar_id:null}));
out={seen:[...mark.children][1].textContent,read:mark.querySelector('.sr-only').textContent,tip:mark.getAttribute('data-tip'),none:needsMark([])};
""")
    assert out == {'seen': 'Mode, Hours', 'read': 'Mode not set, Opening hours not set', 'tip': 'Mode not set · Opening hours not set', 'none': None}


def test_the_number_of_staff_keeps_its_words_for_a_screen_reader(client_modules):
    out = node(client_modules, """
const cell=numberCell('assignment_types',{definition:{requirements:[{minimum:2,capabilities:['x']}]}});
out={read:cell.querySelector('.sr-only').textContent,none:numberCell('assignment_types',{definition:{}}).textContent};
""")
    assert out['read'] == '2 people · with skills' and 'No minimum' in out['none']
