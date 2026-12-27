"""Staff Home › Coming up (the real compiled home_weeks.ts in Node): the reader's own duties and time away on
their own days, and a day no published rota covers for them is unknown, never free. Synthetic data only."""
import json
import subprocess

ZONE = 'Europe/Berlin'
TODAY = '2026-12-22'  # a Tuesday


def model(client_modules, events, publications, week_start=0, card=None):
    script = (f"const m=await import({json.dumps((client_modules / 'home_weeks.js').as_uri())});const a=JSON.parse(process.argv[1]);"
              "const card=a.pop(),r=m.weeksModel(...a,e=>e.place,card);"
              "console.log(JSON.stringify({...r,empty:m.weeksEmpty(r),days:r.days.map(d=>({...d,items:d.items.map(x=>[x.kind,x.time,x.label,x.cont])}))}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([events, publications, TODAY, ZONE, week_start, card])],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    return got, {d['day']: d for d in got['days']}


def words(client_modules, turnaround):
    script = (f"const m=await import({json.dumps((client_modules / 'home_weeks.js').as_uri())});"
              "console.log(JSON.stringify(m.restWords(...JSON.parse(process.argv[1]))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([turnaround])], capture_output=True, text=True, timeout=15)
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


def test_a_later_duty_is_named_once_and_never_denied(client_modules):
    """The next duty's card names 9 Feb: the line under the weeks goes on to the one after it, and nothing says there is no rota."""
    card = event('2027-02-09T08:00:00+01:00', '2027-02-09T13:00:00+01:00', id='card', source_id='p')
    after = event('2027-02-15T08:00:00+01:00', '2027-02-15T13:00:00+01:00', id='after', source_id='p')
    far = [rota('2027-02-01', '2027-03-01')]
    got, _ = model(client_modules, [after, card], far, card=card)
    assert got['later']['id'] == 'after' and got['empty'] == ''
    alone, _ = model(client_modules, [card], far, card=card)
    assert alone['later'] is None and alone['empty'] == 'No other duties found.'
    # Nobody above names it (a planner's Home): the line does.
    assert model(client_modules, [after, card], far)[0]['later']['id'] == 'card'
    assert model(client_modules, [], far)[0]['empty'] == 'You have no duties coming up.'
    assert model(client_modules, [], [])[0]['empty'] == 'No published rota includes you yet.'


def test_short_rest_is_the_servers_answer_and_both_sides_are_said(client_modules):
    """The server's limit is the department's own (at least 12 h): 12.75 h is short where 11 h is the minimum, and 11.5 h
    is not short unless the server says so."""
    base = {'rest_before_hours': 12.75, 'rest_after_hours': 40, 'consecutive_duty_days': 1, 'tight_turnaround': True}
    assert words(client_modules, base) == {'text': 'Short rest · 12.75 h before · 40 h after', 'tight': True, 'least': '12.75 h'}
    after = words(client_modules, {**base, 'rest_before_hours': None, 'rest_after_hours': 11, 'consecutive_duty_days': 2})
    assert after == {'text': 'Short rest · 11 h after · 2 days in a row', 'tight': True, 'least': '11 h'}
    enough = words(client_modules, {**base, 'rest_before_hours': 11.5, 'tight_turnaround': False})
    assert enough == {'text': '11.5 h rest before · 40 h after', 'tight': False, 'least': '11.5 h'}
    alone = {'rest_before_hours': None, 'rest_after_hours': None, 'consecutive_duty_days': 1, 'tight_turnaround': False}
    assert words(client_modules, {**alone, 'rest_after_hours': 43})['text'] == '43 h rest after'
    assert words(client_modules, {**alone, 'consecutive_duty_days': 2})['text'] == '2 days in a row'
    assert words(client_modules, alone) is None and words(client_modules, None) is None


def test_a_list_says_both_ends_of_a_night_and_the_last_day_away(client_modules):
    """What a week's neighbouring days show, one row has to say; a duty of one day says nothing twice."""
    night = event('2026-12-23T22:00:00+01:00', '2026-12-24T06:00:00+01:00')
    leave = {'kind': 'leave', 'start': '2026-12-28T00:00:00+01:00', 'end': '2026-12-31T00:00:00+01:00', 'leave_type_name': 'Annual leave'}
    noon = {**leave, 'start': '2027-01-04T12:00:00+01:00', 'end': '2027-01-06T00:00:00+01:00'}
    script = (f"const m=await import({json.dumps((client_modules / 'home_weeks.js').as_uri())});const [events,today,zone]=JSON.parse(process.argv[1]);"
              "const r=m.weeksModel(events,[],today,zone,0,e=>e.place);"
              "console.log(JSON.stringify(Object.fromEntries(r.days.filter(d=>d.items.length).map(d=>[d.day,m.spanWords(d.items[0],d.day,zone)]))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([[event('2026-12-22T08:00:00+01:00', '2026-12-22T13:00:00+01:00'), night, leave, noon], TODAY, ZONE])],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'2026-12-22': '', '2026-12-23': '22:00–06:00', '2026-12-24': '', '2026-12-28': 'until Wed 30 Dec', '2026-12-29': 'until Wed 30 Dec',
                                      '2026-12-30': '', '2027-01-04': '12:00 → Tue 5 Jan', '2027-01-05': ''}
