"""Staff Home › Coming up (the real compiled home_weeks.ts in Node): the reader's own duties and time away on
their own days, and a day no published rota covers for them is unknown, never free. Synthetic data only."""
import json
import subprocess

ZONE = 'Europe/Berlin'
TODAY = '2026-12-22'  # a Tuesday


def model(client_modules, events, publications, week_start=0):
    script = (f"const m=await import({json.dumps((client_modules / 'home_weeks.js').as_uri())});const a=JSON.parse(process.argv[1]);"
              "const r=m.weeksModel(...a,e=>e.place);"
              "console.log(JSON.stringify({...r,days:r.days.map(d=>({...d,items:d.items.map(x=>[x.kind,x.time,x.label,x.cont])}))}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([events, publications, TODAY, ZONE, week_start])],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    return got, {d['day']: d for d in got['days']}


def words(client_modules, turnaround, which):
    script = (f"const m=await import({json.dumps((client_modules / 'home_weeks.js').as_uri())});"
              "console.log(JSON.stringify(m.restWords(...JSON.parse(process.argv[1]))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([turnaround, which])], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def rota(starts, ends, current=True):
    return {'id': starts, 'current': current, 'starts_on': starts, 'ends_on': ends}


def event(start, end, **extra):
    return {'kind': 'duty', 'start': start, 'end': end, 'place': 'Ward A', **extra}


def test_this_week_and_the_four_after_it_start_on_the_organisations_first_day(client_modules):
    got, _ = model(client_modules, [], [])
    assert len(got['days']) == 35 and got['days'][0]['day'] == '2026-12-21' and got['days'][-1]['day'] == '2027-01-24'
    sunday, _ = model(client_modules, [], [], week_start=6)
    assert sunday['days'][0]['day'] == '2026-12-20'


def test_a_day_no_published_rota_covers_is_unknown_never_free(client_modules):
    got, days = model(client_modules, [], [rota('2026-12-01', '2027-01-04'), rota('2027-01-04', '2027-02-01', current=False)])
    assert days['2027-01-03']['known'] and not days['2027-01-04']['known']  # the last day is not included; a replaced version does not count
    assert got['until'] == '2027-01-03' and got['duties'] == 0
    nothing, _ = model(client_modules, [], [])
    assert nothing['until'] == '' and not any(d['known'] for d in nothing['days'])


def test_the_first_duty_after_the_weeks_shown_is_named_and_time_away_is_not(client_modules):
    late = [event('2027-02-09T08:00:00+01:00', '2027-02-09T13:00:00+01:00', id='second'), event('2027-01-26T08:00:00+01:00', '2027-01-26T13:00:00+01:00', id='first'),
            {'kind': 'leave', 'start': '2027-01-25T00:00:00+01:00', 'end': '2027-01-26T00:00:00+01:00', 'leave_type_name': 'Annual leave'},
            event('2027-01-24T08:00:00+01:00', '2027-01-24T13:00:00+01:00', id='last day')]
    got, days = model(client_modules, late, [rota('2026-12-01', '2027-02-28')])
    assert got['later']['id'] == 'first' and got['duties'] == 1 and days['2027-01-24']['items']
    assert model(client_modules, late[3:], [])[0]['later'] is None
    assert model(client_modules, [{**late[1], 'cancelled': True}], [])[0]['later'] is None


def test_a_night_shows_on_both_days_and_counts_once(client_modules):
    got, days = model(client_modules, [event('2026-12-24T20:00:00+01:00', '2026-12-25T08:00:00+01:00')], [rota('2026-12-01', '2027-01-04')])
    assert days['2026-12-24']['items'] == [['duty', '20:00 →', 'Ward A', False]]
    assert days['2026-12-25']['items'] == [['duty', '→ 08:00', 'Ward A', True]]
    assert got['duties'] == 1


def test_only_duties_still_to_come_are_counted_and_cancelled_ones_are_left_out(client_modules):
    got, days = model(client_modules, [event('2026-12-21T08:00:00+01:00', '2026-12-21T13:00:00+01:00'),
                                       event('2026-12-23T08:00:00+01:00', '2026-12-23T13:00:00+01:00'),
                                       event('2026-12-28T08:00:00+01:00', '2026-12-28T13:00:00+01:00', cancelled=True)], [rota('2026-12-01', '2027-01-04')])
    assert got['duties'] == 1 and days['2026-12-21']['items'] and days['2026-12-28']['items'] == []


def test_whole_days_away_have_no_hours_and_end_on_their_last_day(client_modules):
    _, days = model(client_modules, [{'kind': 'leave', 'start': '2026-12-29T00:00:00+01:00', 'end': '2026-12-31T00:00:00+01:00', 'leave_type_name': 'Annual leave'},
                                     {'kind': 'leave', 'start': '2027-01-02T00:00:00+01:00', 'end': '2027-01-03T00:00:00+01:00', 'counts_as_unavailable': False}],
                    [rota('2026-12-01', '2027-01-04')])
    assert days['2026-12-29']['items'] == days['2026-12-30']['items'][:0] + [['away', '', 'Annual leave', False]]
    assert days['2026-12-30']['items'] == [['away', '', 'Annual leave', True]] and days['2026-12-31']['items'] == []
    assert days['2027-01-02']['items'] == []


def test_rest_is_said_in_a_few_words(client_modules):
    base = {'rest_before_hours': 43, 'rest_after_hours': 11.5, 'consecutive_duty_days': 1, 'tight_turnaround': True}
    assert words(client_modules, base, 'before') == {'text': '43 h rest before', 'tight': False}
    assert words(client_modules, base, 'after') == {'text': '11.5 h rest after', 'tight': True}
    assert words(client_modules, {**base, 'rest_before_hours': None, 'consecutive_duty_days': 4}, 'before') == {'text': '4 days in a row', 'tight': False}
    assert words(client_modules, {**base, 'rest_before_hours': None}, 'before') is None
    assert words(client_modules, None, 'before') is None
