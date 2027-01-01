"""A phone's Month and Week open at today: the days before it are one row, which says what must be fixed in them. Real
compiled client on the made-up rota of test_client_old_check.py: two sessions on 5 October, one on 6 October."""
import json
import subprocess

import pytest

from .test_client_old_check import OLD, SETUP
from .test_print_paper_layout_defects import PRINT_DOM

MONTH = [f'2026-10-{d:02}' for d in range(1, 32)]
READ = """
  const shown=root=>root.querySelector('.ag').children.filter(n=>/ag-day|ag-gap|empty-state/.test(n.className||'')).map(n=>[n.className.includes('ag-day')?n.getAttribute('aria-label'):n.querySelector('span').textContent,n.dataset.linked!==undefined]);
  if(input.linked)hooks.linkedDay=input.linked;if(input.badges===false)hooks.hidePlanningBadges=true;
  const draw=()=>{const box=dom.el('div',{},pw.dayAgenda(ctx,shifts,{unit:input.unit||'month',days:input.days,page:0,has_previous:false,has_next:false},()=>{},hooks,{data,...(input.add?{add(){}}:{})}));return box;};
  const root=draw(),row=root.querySelector('.ag-earlier'),out={rows:shown(root),says:row?.getAttribute('aria-label')||row?.textContent||'',marks:row?.querySelectorAll('.iss-mark').length||0,open:row?.querySelector('.ag-open')?.textContent||''};
  if(row){out.clock=row.querySelector('.wk-pending')?.getAttribute('aria-label')||'';row.click();out.opened=shown(root).map(r=>r[0]);out.again=shown(draw()).map(r=>r[0]);}
  return out;
"""


def drawn(client_modules, today, days=MONTH, **state):
    names = {'dom': 'dom', 'pl': 'person_label', 'pw': 'planner_week', 'sp': 'schedule_print', 'sg': 'schedule_grid', 'pt': 'planner_tools', 'pp': 'planner_people',
             'sch': 'schedule', 'pr': 'planner_logic', 'sc': 'schedule_compare', 'lay': 'schedule_layouts', 'wd': 'wb_dims', 'wv': 'wb_view', 'wb': 'wb_schedule'}
    clock = f"const Real=Date,NOW=Real.parse('{today}T09:00:00Z');globalThis.Date=class extends Real{{constructor(...a){{if(a.length)super(...a);else super(NOW);}}static now(){{return NOW;}}}};"
    imports = '\n'.join(f'const {name}=await import({json.dumps((client_modules / f"{file}.js").as_uri())});' for name, file in names.items())
    script = f'{clock}\n{PRINT_DOM}\n{imports}\nconst input=JSON.parse(process.argv[1]);const got=(()=>{{{SETUP}{READ}}})();console.log(JSON.stringify(got));'
    run = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps({'old': OLD, 'days': days, 'changed': False, 'ended': False, **state})],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout)


def test_the_month_opens_at_today_and_stays_open_once_opened(client_modules):
    got = drawn(client_modules, '2026-10-06')
    assert [r[0] for r in got['rows']] == ['Earlier · 5 days', '6 Oct 2026', '25 days without sessions']
    assert (got['says'], got['marks'], got['open']) == ('Earlier · 5 days · Must fix: Rest is 3 h short (Duty broke 08:00 · Staff A Example)', 1, '')
    everything = ['4 days without sessions', '5 Oct 2026', '6 Oct 2026', '25 days without sessions']
    assert got['opened'] == got['again'] == everything


def test_a_week_opens_at_today_too(client_modules):
    got = drawn(client_modules, '2026-10-06', [f'2026-10-{d:02}' for d in range(4, 11)], unit='week', add=True)
    assert [r[0] for r in got['rows']] == ['Earlier · 2 days', *[f'{d} Oct 2026' for d in range(6, 11)]]


def test_earlier_keeps_the_session_count_on_the_clock(client_modules):
    for ended, words in [(False, 'Checking'), (True, 'Not checked since the last change')]:
        got = drawn(client_modules, '2026-10-06', changed=True, ended=ended)
        assert got['clock'] == f'{words}: 2 sessions'
        assert got['says'].split(' · ')[2] == words.lower()


@pytest.mark.parametrize('today', ['2026-11-20', '2026-09-01', '2026-10-01'])
def test_another_month_opens_at_its_start(client_modules, today):
    assert [r[0] for r in drawn(client_modules, today)['rows']] == ['4 days without sessions', '5 Oct 2026', '6 Oct 2026', '25 days without sessions']


def test_earlier_days_that_are_all_empty_keep_their_own_row(client_modules):
    assert drawn(client_modules, '2026-10-05')['rows'][0][0] == '4 days without sessions'


def test_a_link_opens_its_day(client_modules):
    rows = drawn(client_modules, '2026-10-06', linked='2026-10-05')['rows']
    assert rows == [['4 days without sessions', False], ['5 Oct 2026', True], ['6 Oct 2026', False], ['25 days without sessions', False]]
    rows = drawn(client_modules, '2026-10-06', linked='2026-10-12')['rows']
    assert rows == [['Earlier · 5 days', False], ['6 Oct 2026', False], ['25 days without sessions', True]]


@pytest.mark.parametrize('state,says,marks,opened', [
    ({'short': True}, 'Earlier · 5 days · 1 open place · Must fix: Not enough supervisors for the trainees on this session (Duty broke 08:00)', 1, '1 open'),
    ({'short': True, 'badges': False}, 'Earlier · 5 days · 1 open place', 0, '1 open'),
    ({'role': True, 'badges': False}, 'Earlier · 5 days · Needs a skill or supervisor', 0, 'Needs a skill or supervisor'),
    ({'changed': True}, 'Earlier · 5 days · checking', 0, ''),
    ({'away': True}, 'Earlier · 5 days · 1 open place · Must fix: Staff A Example away (Duty broke 08:00)', 1, '1 open'),
    ({'short': 'and a rule'}, 'Earlier · 5 days · 1 open place · 2 issues. Must fix: ', 1, '1 open'),
])
def test_the_row_is_never_quieter_than_the_days_in_it(client_modules, state, says, marks, opened):
    got = drawn(client_modules, '2026-10-06', **state)
    assert (got['says'] == says or says.endswith(': ') and got['says'].startswith(says)) and (got['marks'], got['open']) == (marks, opened), got
