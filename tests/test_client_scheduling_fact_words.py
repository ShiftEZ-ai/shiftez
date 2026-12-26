"""D-094 from the real compiled client in Node: a person-fact approval's Dates read its requested days (ends_on is
exclusive) through the shared date formatter, and its Details read the weekdays in the department's week order —
never the server's ISO dates, Monday-first weekday words or "Proposed <date>". Title, times and numbers come from the
structured fields (title, start_time/end_time, numbers in the Rules' one style), never the legacy `summary`."""
import json
import re
import subprocess

import pytest

from packages.domain.rule_lines import fair_share_goal_settings
from .test_client_staff_states import SHIM


def words(client_modules, week_start, row):
    return row_words(client_modules, week_start, [row])[0]


def row_words(client_modules, week_start, rows):
    base = {'source': 'scheduling_fact', 'kind': 'protected_time', 'proposer_name': 'Coordinator · Demo',
            'proposed_at': '2026-11-05T08:00:00Z', 'weekdays': [], 'starts_on': None, 'ends_on': None,
            'calendar_entry_name': None, 'start_time': None, 'end_time': None, 'numbers': {},
            'summary': 'LEGACY SUMMARY · Maximum 9 · 2026-01-01'}  # never read (D-094)
    script = (SHIM + f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
              f"const m=await import({json.dumps((client_modules / 'requests.js').as_uri())});"
              f"d.setWeekStart({week_start},'UTC');const rows={json.dumps([{**base, **row} for row in rows])};"
              "console.log(JSON.stringify(rows.map(r=>[m.requestWhen(r,'Etc/GMT-2'),m.factWords(r).join(' · '),m.requestTitle(r)])));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert not any('LEGACY' in text or 'Maximum 9' in text for row in got for text in row), got
    return got


PROTECTION = {'title': 'Calendar protection', 'catalogue_id': 'protected_time', 'weekdays': [0, 6], 'start_time': '09:00',
              'end_time': '11:00', 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}, 'calendar_entry_name': 'Block'}
TARGET = {'kind': 'target', 'title': 'Personal target', 'catalogue_id': 'fair_share',
          'numbers': {'target': {'value': 4, 'level': 'medium'}}}


def test_dates_show_the_requested_days_with_an_exclusive_end(client_modules):
    assert words(client_modules, 0, {**PROTECTION, 'starts_on': '2026-12-20', 'ends_on': '2026-12-22'})[0] == '20–21 Dec 2026'
    assert words(client_modules, 0, {**PROTECTION, 'starts_on': '2026-12-20', 'ends_on': '2026-12-21'})[0] == '20 Dec 2026'
    assert words(client_modules, 0, {**PROTECTION, 'starts_on': '2026-12-31', 'ends_on': '2027-01-02'})[0] == '31 Dec 2026 – 1 Jan 2027'
    assert words(client_modules, 0, {**PROTECTION, 'starts_on': '2026-12-28', 'ends_on': '2027-01-04'})[0] == '28 Dec 2026 – 3 Jan 2027'
    assert words(client_modules, 0, {**PROTECTION, 'starts_on': '2026-09-28', 'ends_on': '2026-10-04'})[0] == '28 Sep 2026 – 3 Oct 2026'


def test_open_ended_dates(client_modules):
    assert words(client_modules, 0, {**PROTECTION, 'starts_on': '2026-12-20'})[0] == 'From 20 Dec 2026'
    assert words(client_modules, 0, {**PROTECTION, 'ends_on': '2027-03-01'})[0] == 'Until 28 Feb 2027'
    assert words(client_modules, 0, PROTECTION)[0] == ''   # no dates: an empty cell, as other undated rows


def test_details_follow_the_departments_week_order_and_never_show_iso(client_modules):
    row = {**PROTECTION, 'starts_on': '2026-12-20', 'ends_on': '2026-12-22'}
    when, detail, _ = words(client_modules, 6, row)
    assert detail == 'Sun, Mon 09:00–11:00'          # Sunday-first department; the entry name is the Person column's
    assert words(client_modules, 0, row)[1] == 'Mon, Sun 09:00–11:00'
    for text in (when, detail):
        assert not re.search(r'\d{4}-\d{2}-\d{2}', text) and 'Proposed' not in text and 'before' not in text


def test_title_is_the_structured_title(client_modules):
    assert words(client_modules, 0, PROTECTION)[2] == 'Calendar protection'
    assert words(client_modules, 0, {**PROTECTION, 'title': 'Stop calendar protection'})[2] == 'Stop calendar protection'


def test_times_are_omitted_when_the_line_has_none(client_modules):
    assert words(client_modules, 0, {**PROTECTION, 'start_time': None, 'end_time': None})[1] == 'Mon, Sun'
    offer = {**PROTECTION, 'kind': 'overtime_offer', 'title': 'Overtime offer', 'weekdays': [1, 2, 3], 'start_time': '16:00', 'end_time': '20:00'}
    assert words(client_modules, 0, offer)[1:] == ['Tue–Thu 16:00–20:00 · No offer cap', 'Overtime offer']
    assert words(client_modules, 0, {**offer, 'overtime_duty_cap': 0})[1] == (
        'Tue–Thu 16:00–20:00 · No overtime duties in this period')
    assert words(client_modules, 0, {**offer, 'overtime_duty_cap': 1})[1] == (
        'Tue–Thu 16:00–20:00 · At most 1 overtime duty in this period')


def test_workload_and_target_numbers_use_the_rules_line_sentence(client_modules):
    """A quota reads as the Rules' line sentence, in words a screen reader says (never "≤"/"→"): numbers, measure,
    period and strength (the old summary said "Maximum 3 duties per calendar week"); a cleared number reads as the
    Rules' None, never "Maximum None"."""
    quota = {'kind': 'workload', 'title': 'Personal workload', 'catalogue_id': 'workload_limit', 'measure': 'duties',
             'period': {'kind': 'calendar_week'}}
    said = lambda row: words(client_modules, 0, row)[1]  # noqa: E731
    assert words(client_modules, 0, {**quota, 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}}) ==         ['', 'At most 3 duties per calendar week · Mandatory', 'Personal workload']
    assert said({**quota, 'numbers': {'min': {'value': 2, 'level': 'mandatory'}}}) == 'At least 2 duties per calendar week · Mandatory'
    hours = {**quota, 'measure': 'hours', 'period': {'kind': 'rolling', 'days': 14}}
    assert said({**hours, 'numbers': {'target': {'value': 4, 'level': 'medium'}}}) == 'About 4 hours in any 14 calendar days · Advisory · medium'
    assert said({**hours, 'numbers': TARGET['numbers'], 'goal_measure': 'duties', 'goal_period': {'kind': 'month'}}) == (
        'About 4 hours in any 14 calendar days · Advisory · medium')
    assert said({**quota, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}}}) ==         'Between 1 and 3 duties per calendar week · Mandatory'
    # Cleared (was "Remove personal maximum"): the Rules' chip says "No limit for this line".
    assert said({**quota, 'numbers': {'max': {'value': None, 'level': None}}}) == 'No limit'
    target = {**TARGET, 'goal_measure': 'hours', 'goal_period': {'kind': 'rolling', 'months': 12, 'days': None},
              'measure': 'hours', 'period': None}
    assert words(client_modules, 0, target) == [
        '', 'About 4 hours over the last 12 months · Advisory · medium', 'Personal target']
    assert said(TARGET) == 'Target 4 · Advisory · medium'
    assert said({**quota, 'measure': None, 'period': None, 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}}) ==         'No duties · Mandatory'
    for row in (TARGET, target, {**hours, 'numbers': {'target': {'value': 4, 'level': 'medium'}}}):
        assert not any(sign in said(row) for sign in '≤≥→')


def test_target_uses_the_resolved_goal_window_independently_of_fact_dates(client_modules):
    cases = [
        ('duties', {'kind': 'rolling', 'days': 14}, 'duties over the last 14 days'),
        ('supervision', {'kind': 'month'}, 'trainee sessions supervised over the calendar month'),
        ('weekends', {'kind': 'quarter'}, 'weekends worked over the quarter'),
        ('session_units', {'kind': 'year'}, 'session units over the year'),
        ('overtime_hours', {'kind': 'rota'}, 'overtime hours over this rota'),
        ('lead_turns', {'kind': 'block'}, 'team lead turns over each person’s rotation block'),
        ('pair_exposure', {'kind': 'all_history'}, 'duties shared with a partner over all history'),
        ('overtime_duties', {'kind': 'since', 'starts_on': '2026-09-01'}, 'overtime duties since 1 Sep 2026'),
        ('hours', {'kind': 'custom', 'starts_on': '2026-12-01', 'ends_on': '2027-01-01'}, 'hours over 1–31 Dec 2026'),
    ]
    rows = [{**TARGET, 'goal_measure': metric, 'goal_period': period, 'starts_on': '2026-12-20',
             'ends_on': '2026-12-22', 'measure': 'duties', 'period': {'kind': 'calendar_week'}}
            for metric, period, _ in cases]
    assert row_words(client_modules, 0, rows) == [
        ['20–21 Dec 2026', f'About 4 {expected} · Advisory · medium', 'Personal target'] for _, _, expected in cases]


@pytest.mark.parametrize('parent, own, measure, over, cadence', [
    # The Rules filter builder's Fair share seed has only a number on the line.
    ({'metric': 'duties', 'period': 'rota'}, {}, 'Duties', 'over this rota', 'This rota'),
    ({'metric': 'duties', 'period': 'rota'}, {'metric': 'hours'}, 'Hours', 'over this rota', 'This rota'),
    ({'metric': 'hours'}, {}, 'Hours', 'over the last 12 months', 'Last 12 months'),
    ({}, {'metric': 'hours', 'period_days': 14}, 'Hours', 'over the last 14 days', 'Last 14 days'),
    ({'metric': 'session_units', 'period': 'rolling', 'period_months': 3},
     {'period_months': 1}, 'Session units', 'over the last month', 'Last month'),
    ({'metric': 'duties', 'period': 'rota'}, {'period': 'all_history'}, 'Duties', 'over all history', 'All history'),
    ({'metric': 'duties'}, {'period': 'since', 'starts_on': '2026-09-01'}, 'Duties', 'since 1 Sep 2026', 'Since 1 Sep 2026'),
    ({'metric': 'duties', 'period': 'rota'},
     {'metric': 'hours', 'period': 'custom', 'starts_on': '2026-12-01', 'ends_on': '2027-01-01'},
     'Hours', 'over 1–31 Dec 2026', '1 Dec 2026 – 31 Dec 2026'),
])
def test_personal_target_agrees_with_rules_and_fairness(client_modules, parent, own, measure, over, cadence):
    words = f'{measure.lower()} {over}'
    rule = {'id': 'fair_share', 'settings': {'balance_goal': {'aim': 'target', **parent}}}
    line = {'id': 'l1', 'numbers': {'target': {'value': 2, 'level': 'medium'}}}
    if own:
        line['settings'] = {'balance_goal': own}
    goal = fair_share_goal_settings(rule, line)
    period = dict(kind=goal['period'], days=goal['period_days'], months=goal['period_months'],
                  starts_on=goal['starts_on'], ends_on=goal['ends_on'])
    fact = {**TARGET, 'numbers': line['numbers'], 'goal_measure': goal['metric'], 'goal_period': period,
            'starts_on': '2026-12-20', 'ends_on': '2026-12-22'}
    assert row_words(client_modules, 0, [fact])[0][:2] == ['20–21 Dec 2026', f'About 2 {words} · Advisory · medium']
    script = (SHIM + f"const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
              f"const g=await import({json.dumps((client_modules / 'generated_tables.js').as_uri())});"
              f"const f=await import({json.dumps((client_modules / 'fairness.js').as_uri())});"
              "const {rule,line,goal}=JSON.parse(process.argv[1]),names={label:(_,v)=>v,tag:()=>undefined};"
              "const e={...g.RULE_CATALOGUE_V2.find(x=>x.id===rule.id),rule:{definition:{rule}}},s=m.settingsOf(e);"
              "const report={...goal,name:'Fair share',period_start:goal.starts_on,period_end:goal.ends_on};"
              "delete report.starts_on;delete report.ends_on;"
              "const all=[report,{...report,period:'month',period_days:null,period_months:null}];"
              "const label=f.goalLabels(all,undefined,'UTC').get(report);"
              "console.log(JSON.stringify([m.unitText(e,line,s),m.amountWords(e,line,undefined,s).text,"
              "m.changeWords(e,{kind:'added',line},names,s)[1],f.goalOptionLabel(report,label,all)]));")
    data = json.dumps(dict(rule=rule, line=line, goal=goal))
    out = subprocess.run(['node', '--input-type=module', '-e', script, data], capture_output=True, text=True, check=True, timeout=15)
    unit, amount, change, option = json.loads(out.stdout)
    assert unit == words
    assert amount == f'about 2 {words}'
    assert f'→ 2 {words} · Advisory · medium' in change
    assert option == f'Fair share · {cadence} · {measure}'


def test_target_keeps_known_fields_without_guessing_missing_goal_data(client_modules):
    def detail(**fields):
        return words(client_modules, 0, {**TARGET, **fields})[1]

    assert detail(goal_measure=None, goal_period=None) == 'Target 4 · Advisory · medium'
    assert detail(goal_period={'kind': 'month'}) == 'Target 4 · Advisory · medium'
    incomplete = [None, {'kind': 'rolling'}, {'kind': 'rolling', 'days': 14, 'months': 1},
                  {'kind': 'custom', 'starts_on': '2026-12-01'}, {'kind': 'since'}]
    rows = [{**TARGET, 'goal_measure': 'hours', 'goal_period': p} for p in incomplete]
    assert row_words(client_modules, 0, rows) == [['', 'About 4 hours · Advisory · medium', 'Personal target']] * len(rows)
    assert detail(goal_measure='duties', goal_period={'kind': 'rolling', 'months': 1},
                  numbers={'target': {'value': 1, 'level': 'high'}}) == 'About 1 duty over the last month · Advisory · high'
    assert detail(goal_measure='hours', goal_period={'kind': 'rota'},
                  numbers={'target': {'value': 0, 'level': 'low'}}) == 'About 0 hours over this rota · Advisory · low'
    assert detail(goal_measure='hours', numbers={'target': {'value': None, 'level': None}}) == 'No target'
    assert detail(catalogue_id='workload_limit', measure='duties', period={'kind': 'calendar_week'}) == (
        'About 4 duties per calendar week · Advisory · medium')


def test_dates_filter_and_sort_never_act_on_the_proposed_day(client_modules):
    """Dates · Start / End and the Dates sort read the requested days (as the server's filter does), never proposed_at."""
    rows = [{**PROTECTION, 'starts_on': '2026-12-20', 'ends_on': '2026-12-22'}, {**PROTECTION, 'starts_on': '2026-12-20'},
            {**PROTECTION, 'ends_on': '2027-03-01'}, PROTECTION]
    script = (SHIM + f"const m=await import({json.dumps((client_modules / 'requests.js').as_uri())});"
              f"const rows={json.dumps(rows)}.map(r=>({{source:'scheduling_fact',proposed_at:'2026-11-05T08:00:00Z',...r}}));"
              "console.log(JSON.stringify(rows.map(r=>[m.requestFirstDay(r,'Etc/GMT-2'),m.requestLastDay(r,'Etc/GMT-2'),m.requestSortKey(r)])));")
    got = json.loads(subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True,
                                    check=True, timeout=15).stdout)
    assert got == [['2026-12-20', '2026-12-21', '2026-12-20'], ['2026-12-20', '', '2026-12-20'],
                   ['', '2027-02-28', ''], ['', '', '']]


def test_requests_empty_state_matches_role(client_modules):
    """All requests empty copy reflects each role's scope: auditors see neutral empty-requests copy (never
    "No person facts waiting" or "Ask for leave"), programme leads see review copy, and linked staff see New request."""
    script = (
        SHIM + f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        f"const m=await import({json.dumps((client_modules / 'requests.js').as_uri())});"
        "const make=(roles,person_id)=>({me:{roles,person_id},permits:(...ks)=>ks.some(k=>d.hasAccess(roles,k))});"
        "console.log(JSON.stringify({"
        "auditor:m.requestsEmptyState(make(['auditor'],null),false),"
        "programme_lead:m.requestsEmptyState(make(['programme_lead'],null),false),"
        "coordinator:m.requestsEmptyState(make(['coordinator'],null),true),"
        "approver:m.requestsEmptyState(make(['approver'],null),false),"
        "staff:m.requestsEmptyState(make(['staff'],'p1'),true),"
        "unlinked_staff:m.requestsEmptyState(make(['staff'],null),false),"
        "}));"
    )
    got = json.loads(subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True,
                                    check=True, timeout=15).stdout)
    assert got['auditor'] == ['No requests yet', 'Proposed and decided scheduling facts appear here.']
    assert got['programme_lead'] == ['Nothing to review', 'Requests from your trainees and scheduling facts appear here.']
    assert got['coordinator'][0] == 'Nothing to review'
    assert got['approver'][0] == 'Nothing to review'
    assert got['staff'] == ['No requests yet', 'Ask for leave, a wish or a swap.']
    assert got['unlinked_staff'][0] == 'Your sign-in isn’t linked to a staff profile'
