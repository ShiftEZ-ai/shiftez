"""Home › Today works out who is on now, what is next and where the gaps are from one day's published sessions: the real
compiled home_today.ts in Node (its model has no DOM, its clock uses window_page.mjs). Synthetic clinics and people only."""
import json
from pathlib import Path
import subprocess

DAY = '2026-12-22'


def session(sid, clinic, start, end, people=('p1',), open_places=0, **extra):
    return {'id': sid, 'service_ids': [clinic], 'location_id': 'l1', 'assignment_type_id': 't1', 'start': start, 'end': end,
            'type_snapshot': {'name': 'Duty ' + sid}, 'cancelled': False, 'auto_closed': False,
            'participants': [p if isinstance(p, dict) else {'person_id': p, 'start': start, 'end': end} for p in people],
            'staffing': {'on_duty': len(people), 'places_open': open_places}, **extra}


def today(client_modules, shifts, at, zone='UTC', day=DAY, coverage=None, findings=()):
    data = {'shifts': shifts, 'people': {}, 'locations': {'l1': {'name': 'Main building'}},
            'services': {s: {'name': s} for x in shifts for s in x['service_ids']}, 'findings': list(findings),
            'coverage': [{'shift_id': s['id'], 'status': 'covered', 'required': 1, 'scheduled': 1} for s in shifts] if coverage is None else coverage}
    script = (f"const m=await import({json.dumps((client_modules / 'home_today.js').as_uri())});"
              "const [data,day,zone,at]=JSON.parse(process.argv[1]);const before=JSON.stringify(data);"
              "const t=m.todayModel(data,day,zone,Date.parse(at)),iso=x=>new Date(x).toISOString().slice(0,16);"
              "console.log(JSON.stringify({words:m.todayWords(t),onNow:t.onNow,open:t.open,other:t.otherGaps,from:iso(t.from),to:iso(t.to),"
              "ticks:t.ticks.map(x=>x.label),view:m.clinicsInView(t,false).map(c=>c.name),act:t.clinics.flatMap(c=>m.openGaps(c).map(g=>c.name+' '+g.label)),same:JSON.stringify(data)===before,"
              "away:t.awayIds,clinics:t.clinics.map(c=>({name:c.name,state:c.state,gap:c.gap,away:c.awayIds,lanes:c.lanes,people:c.people.map(x=>x.p.person_id),"
              "groups:c.groups.map(g=>({label:g.label,on:g.on,open:g.open,away:g.awayIds,named:g.named,state:g.state,lane:g.lane}))}))}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([data, day, zone, at])],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['same'], 'the read is never changed'
    return got


def test_a_day_says_who_is_on_what_is_next_and_where_the_gap_is(client_modules):
    got = today(client_modules, [
        session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1',)),
        session('b', 'Imaging', f'{DAY}T07:30:00Z', f'{DAY}T15:30:00Z', ('p2', 'p3')),
        session('c', 'Recovery', f'{DAY}T13:30:00Z', f'{DAY}T17:30:00Z', ('p4',), open_places=1),
        session('d', 'Assessment', f'{DAY}T06:00:00Z', f'{DAY}T08:30:00Z', ('p5',)),
    ], f'{DAY}T09:00:00Z')
    assert got['words'] == {'now': '3 people on duty now', 'gaps': '1 open place', 'short': True}
    # The clinic with a gap still to come leads; then who is on now; a finished clinic is last.
    assert [(c['name'], c['state'], c['gap']) for c in got['clinics']] == [
        ('Recovery', 'next', True), ('ENT', 'now', False), ('Imaging', 'now', False), ('Assessment', 'done', False)]


def test_an_overnight_duty_from_yesterday_is_on_now_and_keeps_its_day(client_modules):
    night = session('n', 'Emergency', '2026-12-21T20:00:00Z', f'{DAY}T08:00:00Z', ('p1', 'p2'))
    tonight = session('m', 'Emergency', f'{DAY}T20:00:00Z', '2026-12-23T08:00:00Z', ('p3',))
    early = today(client_modules, [night, tonight], f'{DAY}T06:15:00Z')
    row, = early['clinics']
    assert row['people'] == ['p1', 'p2'] and [g['label'] for g in row['groups']] == ['Mon 20:00–08:00', '20:00–08:00']
    assert (early['from'], early['to']) == (f'{DAY}T05:00', '2026-12-23T00:00')  # the strip ends at midnight
    later = today(client_modules, [night, tonight], f'{DAY}T09:00:00Z')
    assert later['onNow'] == 0 and later['words']['now'] == 'Nobody is on duty now'
    assert later['clinics'][0]['state'] == 'next' and later['from'] <= f'{DAY}T07:00'  # the ended night still shows its end
    after = today(client_modules, [night, tonight], f'{DAY}T23:30:00Z')
    assert after['onNow'] == 1


def test_people_are_counted_once_and_only_while_their_own_part_runs(client_modules):
    part = {'person_id': 'p2', 'start': f'{DAY}T10:00:00Z', 'end': f'{DAY}T12:00:00Z'}
    got = today(client_modules, [
        session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1', part)),
        session('b', 'Imaging', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1',)),
    ], f'{DAY}T09:00:00Z')
    assert got['onNow'] == 1 and got['words']['now'] == '1 person on duty now'
    # A session's own count stays the server's (people on it), whatever the time.
    assert [c['groups'][0]['on'] for c in got['clinics']] == [2, 1]


def test_no_open_places_is_said_only_when_the_check_covers_every_session_ahead(client_modules):
    shifts = [session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z'), session('b', 'ENT', f'{DAY}T13:00:00Z', f'{DAY}T17:00:00Z')]
    assert today(client_modules, shifts, f'{DAY}T09:00:00Z')['words']['gaps'] == 'No open places'
    unknown = today(client_modules, shifts, f'{DAY}T09:00:00Z', coverage=[{'shift_id': 'a', 'status': 'covered', 'required': 1, 'scheduled': 1}])
    assert unknown['words']['gaps'] == '' and unknown['words']['short'] is False


def test_a_published_duty_with_somebody_recorded_away_says_away_and_never_no_open_places(client_modules):
    shift = session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1',))
    shift['absence_reports'] = [{'person_id': 'p1', 'assignment_id': 'a1', 'request_id': 'r1', 'status': 'approved'}]
    got = today(client_modules, [shift], f'{DAY}T09:00:00Z')
    assert got['words']['gaps'] == '1 away' and got['away'] == ['p1']
    assert got['act'] == ['ENT 08:00–12:00']
    assert got['onNow'] == 0 and got['words']['now'] == 'Nobody is on duty now'
    assert got['clinics'][0]['people'] == [] and got['clinics'][0]['groups'][0]['on'] == 0
    assert got['clinics'][0]['away'] == ['p1'] and got['clinics'][0]['groups'][0]['away'] == ['p1']

    # Two simultaneous sessions in one group sharing an away person deduplicate awayIds and never double-subtract on_duty.
    first = session('b1', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1', 'p2'))
    first['absence_reports'] = [{'person_id': 'p1', 'assignment_id': 'a1', 'request_id': 'r1', 'status': 'approved'}]
    second = session('b2', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1', 'p3'))
    second['staffing'] = {'on_duty': 1, 'places_open': 0}  # already excludes p1
    second['absence_reports'] = [{'person_id': 'p1', 'assignment_id': 'a2', 'request_id': 'r1', 'status': 'approved'}]
    grouped = today(client_modules, [first, second], f'{DAY}T09:00:00Z')
    assert grouped['away'] == ['p1'] and grouped['onNow'] == 2
    assert grouped['clinics'][0]['people'] == ['p2', 'p3']
    assert grouped['clinics'][0]['groups'][0]['away'] == ['p1'] and grouped['clinics'][0]['groups'][0]['on'] == 2


def test_a_finished_away_duty_does_not_keep_away_in_the_live_headline(client_modules):
    finished = session('done', 'ENT', f'{DAY}T06:00:00Z', f'{DAY}T08:00:00Z', ('p1',))
    finished['absence_reports'] = [{'person_id': 'p1', 'assignment_id': 'a1', 'request_id': 'r1', 'status': 'approved'}]
    current = session('current', 'Recovery', f'{DAY}T09:00:00Z', f'{DAY}T12:00:00Z', ('p2',))
    got = today(client_modules, [finished, current], f'{DAY}T10:00:00Z')
    by_name = {c['name']: c for c in got['clinics']}
    assert got['away'] == [] and got['act'] == [] and got['words']['gaps'] == 'No open places'
    assert by_name['ENT']['away'] == [] and by_name['ENT']['gap'] is False and by_name['ENT']['groups'][0]['away'] == []
    assert by_name['Recovery']['away'] == [] and by_name['Recovery']['groups'][0]['away'] == []


def test_a_gap_that_is_not_headcount_is_named_never_counted_as_a_place(client_modules):
    got = today(client_modules, [session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z')], f'{DAY}T09:00:00Z',
                coverage=[{'shift_id': 'a', 'status': 'gap', 'required': 1, 'scheduled': 1}],
                findings=[{'shift_id': 'a', 'severity': 'error', 'message': 'This session needs a team lead'}])
    assert (got['open'], got['other']) == (0, 1) and got['words']['gaps'] == '1 gap'
    assert got['clinics'][0]['groups'][0]['named'] == ['This session needs a team lead']


def test_a_gap_that_is_over_no_longer_leads_or_counts(client_modules):
    got = today(client_modules, [
        session('a', 'Recovery', f'{DAY}T06:00:00Z', f'{DAY}T08:00:00Z', ('p1',), open_places=2),
        session('b', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p2',)),
    ], f'{DAY}T09:00:00Z')
    assert got['open'] == 0 and [c['name'] for c in got['clinics']] == ['ENT', 'Recovery']
    assert got['clinics'][1]['groups'][0]['open'] == 2  # its own block still says so


def test_only_a_gap_still_ahead_is_offered_and_none_is_behind_show_all(client_modules):
    """Last night's gap is a fact about a duty that is over, not an open place, also while tonight's duty is on and full."""
    night = session('n', 'Emergency', '2026-12-21T20:00:00Z', f'{DAY}T08:00:00Z', ('p1',), open_places=1)
    tonight = session('m', 'Emergency', f'{DAY}T20:00:00Z', '2026-12-23T08:00:00Z', ('p2',))
    day = [session(f'd{n}', f'Clinic {n:02}', f'{DAY}T09:00:00Z', f'{DAY}T21:00:00Z') for n in range(12)]
    assert today(client_modules, [night, tonight], f'{DAY}T07:00:00Z')['act'] == ['Emergency Mon 20:00–08:00']
    for at in ('10:00', '20:30'):
        got = today(client_modules, [night, tonight, *day], f'{DAY}T{at}:00Z')
        assert got['act'] == [] and got['words']['gaps'] == 'No open places', at
    only_night = today(client_modules, [night, *day], f'{DAY}T10:00:00Z')
    assert only_night['clinics'][-1]['name'] == 'Emergency' and len(only_night['view']) == 11
    assert only_night['view'][-1] == 'Emergency'


def test_overlapping_sessions_of_one_clinic_take_lanes_and_equal_times_share_a_block(client_modules):
    got = today(client_modules, [
        session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p1',)),
        session('b', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p2', 'p3')),
        session('c', 'ENT', f'{DAY}T10:00:00Z', f'{DAY}T14:00:00Z', ('p4',)),
        session('d', 'ENT', f'{DAY}T15:00:00Z', f'{DAY}T17:00:00Z', ('p5',)),
    ], f'{DAY}T09:00:00Z')
    row, = got['clinics']
    assert row['lanes'] == 2 and [(g['on'], g['lane']) for g in row['groups']] == [(3, 0), (1, 1), (1, 0)]


def test_a_cancelled_session_is_not_on_duty(client_modules):
    got = today(client_modules, [
        session('a', 'ENT', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z'),
        session('b', 'Imaging', f'{DAY}T08:00:00Z', f'{DAY}T12:00:00Z', ('p2',), cancelled=True),
    ], f'{DAY}T09:00:00Z')
    assert [c['name'] for c in got['clinics']] == ['ENT'] and got['onNow'] == 1


def test_the_strip_follows_the_department_clock_across_a_clock_change(client_modules):
    # Clocks go back at 03:00 in Berlin on 25 Oct 2026: that day has 25 hours, and its hours are still named locally.
    got = today(client_modules, [
        session('a', 'ENT', '2026-10-25T00:00:00+02:00', '2026-10-25T23:00:00+01:00'),
    ], '2026-10-25T12:00:00+01:00', zone='Europe/Berlin', day='2026-10-25')
    assert got['from'] == '2026-10-24T22:00' and got['to'] == '2026-10-25T22:00'
    assert got['ticks'][0] == '00:00' and got['ticks'][-1] in ('20:00', '21:00') and len(got['ticks']) <= 9


def test_hidden_today_skips_session_scans_but_keeps_midnight_and_wakes_immediately(client_modules):
    shift = session('a', 'ENT', f'{DAY}T23:59:30+05:30', '2026-12-23T01:00:00+05:30')
    script = """
import assert from 'node:assert/strict';
import {mock} from 'node:test';
import {body} from './window_page.mjs';
const [root,day,shift]=JSON.parse(process.argv[1]),zone='Asia/Kolkata';
const {todayView}=await import(root+'/home_today.js'),{setWeekStart}=await import(root+'/dom.js'),{leavePage}=await import(root+'/api.js');
setWeekStart(1,zone);
for(const wake of ['visibilitychange','focus','pageshow']){
  mock.timers.enable({apis:['Date','setInterval'],now:Date.parse(shift.start)-30000});
  document.hidden=true;
  let scans=0,days=0;
  const data={get shifts(){scans++;return [shift];},services:{ENT:{name:'ENT'}},people:{}};
  const card=document.createElement('section');
  card.className='home-today';
  card.addEventListener('new-day',()=>days++);
  body.replaceChildren(card);
  card.append(...todayView(data,day,zone,()=>{},true,{all:false,hold:run=>run()}));
  const headline=()=>card.querySelector('.home-today-now').textContent;
  assert.equal(headline(),'Nobody is on duty now');
  scans=0;
  mock.timers.tick(30000);  // duty starts in the background
  assert.equal(scans,0);
  document.hidden=false;
  (wake==='visibilitychange'?document:window).dispatchEvent(new Event(wake));
  assert.equal(headline(),'1 person on duty now',wake);
  assert.equal(days,0);
  document.hidden=true;
  mock.timers.tick(30000);  // department midnight, still yesterday in UTC
  assert.equal(days,1);
  leavePage();
  mock.timers.reset();
}
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([client_modules.as_uri(), DAY, shift])],
                         cwd=Path(__file__).parent, capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
