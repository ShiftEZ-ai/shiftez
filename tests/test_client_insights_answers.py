"""Insights › Fairness and Workload lead with their answer in words, worked out only from the figures the tab already shows
(the real compiled fairness.ts in Node). An unknown share is said, never judged. Synthetic people only."""
import json
import subprocess


def run(client_modules, call, *args):
    script = (f"const m=await import({json.dumps((client_modules / 'fairness.js').as_uri())});"
              f"const a=JSON.parse(process.argv[1]);console.log(JSON.stringify(m.{call}(...a)));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(args)], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def person(name, value, expected, status):
    return {'person_id': name, 'name': name, 'value': value, 'expected': expected, 'status': status}


def spread(*people, **extra):
    return {'metric': 'duties', 'unit': 'duties', 'basis': 'reference', 'people': list(people), **extra}


def test_everyone_within_range_is_one_sentence(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(person('Ana', 11, 11, 'within'), person('Bo', 12, 11, 'within')), True)
    assert got == {'tone': 'ok', 'text': 'All 2 people are within the expected range for duties.', 'more': 'Reference, not a goal'}


def test_people_outside_are_counted_by_side_and_the_furthest_is_named(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(
        person('Ana', 16, 11, 'above'), person('Bo', 8, 11, 'below'), person('Cy', 11, 11, 'within')), True)
    assert got['tone'] == 'out' and got['text'] == '2 of 3 people are outside the expected range for duties: 1 above, 1 below.'
    assert got['more'] == 'Reference, not a goal · Furthest: Ana, 16 duties of 11 expected'
    one = run(client_modules, 'fairnessAnswer', spread(person('Ana', 16, 11, 'above'), person('Cy', 11, 11, 'within')), True)
    assert one['text'].startswith('1 of 2 people is outside')


def test_people_without_an_expected_share_are_said_not_judged(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(person('Ana', 11, 11, 'within'), person('Bo', 11, 11, 'within'), person('Cy', 3, None, None)), True)
    assert got['text'] == 'All 2 people are within the expected range for duties.'
    assert got['more'] == 'Reference, not a goal · 1 person not compared (no expected share)'


def test_nothing_published_or_counted_has_no_answer(client_modules):
    assert run(client_modules, 'fairnessAnswer', spread(), True) is None
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 0, None, None)), True) is None
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 0, 0, 'within')), True) is None


def test_a_goal_answers_with_its_own_actual_and_range(client_modules):
    goal = spread({'person_id': 'a', 'name': 'Ana', 'actual': 5, 'value': 99, 'expected': 3, 'status': 'above'},
                  {'person_id': 'b', 'name': 'Bo', 'actual': 3, 'value': 99, 'expected': 3, 'status': 'within'}, basis='goal')
    got = run(client_modules, 'fairnessAnswer', goal, True)
    assert 'outside the goal’s range' in got['text'] and got['more'].startswith('Furthest: Ana, 5 duties of 3 expected')


def test_the_departments_goals_lead_in_their_own_words(client_modules):
    def goal(name, *statuses, **extra):
        return {'name': name, 'people': [{'person_id': str(n), 'status': x} for n, x in enumerate(statuses)], **extra}
    script = (f"const m=await import({json.dumps((client_modules / 'fairness.js').as_uri())});"
              "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(g=>m.goalsAnswer(g,x=>x.name))));")
    met, missed, worse, idle = goal('Nights', 'within', 'within'), goal('Weekends', 'above', 'within'), goal('Hours', 'below', 'above', 'within'), goal('Leads')
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([[], [met], [missed], [met, missed, worse], [met, idle], [idle]])],
                         capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    none, one_met, one_missed, several, with_idle, only_idle = json.loads(out.stdout)
    assert none is None
    assert one_met == {'tone': 'ok', 'text': 'Everyone is within the band of Nights.', 'more': ''}
    assert one_missed['text'] == '1 of 2 people is outside the band of Weekends.'
    assert several['text'] == '2 of 3 balance goals have someone outside the band.' and several['more'] == 'Most: 2 of 3 people outside the band of Hours'
    # A goal that applies to nobody is never counted as met.
    assert with_idle['text'] == 'Everyone is within the band of Nights.' and with_idle['more'] == '1 goal applies to nobody'
    assert only_idle == {'tone': 'none', 'text': 'The balance goal applies to nobody.', 'more': ''}


def test_staff_read_their_own_figure(client_modules):
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 1, 1.2, 'within')), False) == {
        'tone': 'ok', 'text': 'You have 1 duty, within the expected range.', 'more': '1.2 expected · Reference, not a goal'}


def test_workload_says_the_spread_and_that_it_is_not_adjusted(client_modules):
    rows = [{'person_id': 'a', 'scheduled_hours': '52.5'}, {'person_id': 'b', 'scheduled_hours': 88}, {'person_id': 'c', 'scheduled_hours': 60}]
    got = run(client_modules, 'workloadAnswer', rows, '')
    assert got['text'] == '3 people have between 52.5 and 88 scheduled hours.' and got['more'].startswith('Not adjusted for leave')
    # A weekly breakdown has several rows per person: people are still counted once and the hours are said per week.
    weekly = run(client_modules, 'workloadAnswer', [*rows, {'person_id': 'a', 'scheduled_hours': 4}], 'week')
    assert weekly['text'] == '3 people have between 4 and 88 scheduled hours a week.'
    assert run(client_modules, 'workloadAnswer', rows[:1], '') is None
