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
    assert got == {'tone': 'ok', 'text': 'All 2 people are within the expected range for duties.', 'more': 'A general guide, not your goal'}


def test_people_outside_are_counted_by_side_and_the_furthest_is_named(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(
        person('Ana', 16, 11, 'above'), person('Bo', 8, 11, 'below'), person('Cy', 11, 11, 'within')), True)
    # A general guide is never raised as the department's own problem.
    assert got['tone'] == 'none' and got['text'] == '2 of 3 people are outside the expected range for duties: 1 above, 1 below.'
    assert got['more'] == 'A general guide, not your goal · Furthest: Ana, 16 duties of 11 expected'
    one = run(client_modules, 'fairnessAnswer', spread(person('Ana', 16, 11, 'above'), person('Cy', 11, 11, 'within')), True)
    assert one['text'].startswith('1 of 2 people is outside')


def test_people_without_an_expected_share_are_said_not_judged(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(person('Ana', 11, 11, 'within'), person('Bo', 11, 11, 'within'), person('Cy', 3, None, None)), True)
    assert got['text'] == 'All 2 people are within the expected range for duties.'
    assert got['more'] == 'A general guide, not your goal · 1 person not compared (no expected share)'


def test_nothing_published_or_counted_has_no_answer(client_modules):
    assert run(client_modules, 'fairnessAnswer', spread(), True) is None
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 0, None, None)), True) is None
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 0, 0, 'within')), True) is None


def test_a_goal_answers_with_its_own_actual_and_range(client_modules):
    goal = spread({'person_id': 'a', 'name': 'Ana', 'actual': 5, 'value': 99, 'expected': 3, 'status': 'above'},
                  {'person_id': 'b', 'name': 'Bo', 'actual': 3, 'value': 99, 'expected': 3, 'status': 'within'}, basis='goal')
    got = run(client_modules, 'fairnessAnswer', goal, True)
    assert 'outside the goal’s range' in got['text'] and got['more'].startswith('Furthest: Ana, 5 duties of 3 expected')


def share(name, actual, status, expected=72.22, low=0, high=72.5):
    return {'person_id': name, 'name': name, 'actual': actual, 'expected': expected, 'low': low, 'high': high, 'status': status}


def goal(*people, metric='workload', unit='h'):
    return {'metric': metric, 'unit': unit, 'people': list(people)}


def test_the_goal_answers_who_is_over_and_what_it_allows(client_modules):
    """The limit is what a goal allows (72.5 h), not the equal share (72.2 h): someone at 74 h is 1.5 h over it."""
    got = run(client_modules, 'goalVerdict', goal(share('Ana', 74, 'above'), share('Bo', 102, 'above'), share('Cy', 31.5, 'within')), 'Fair share', True)
    assert got == {'tone': 'out', 'text': '2 of 3 people have more hours than Fair share allows.',
                   'more': 'An equal share is 72.2 h; the goal allows up to 72.5 h. The furthest is 29.5 h over.'}
    one = run(client_modules, 'goalVerdict', goal(share('Ana', 74, 'above'), share('Cy', 31.5, 'within')), 'Fair share', True)
    assert one['text'] == '1 of 2 people has more hours than Fair share allows.' and one['more'].endswith('The furthest is 1.5 h over.')


def test_a_goal_with_both_limits_counts_each_side(client_modules):
    duty = {'expected': 3, 'low': 2, 'high': 4}
    got = run(client_modules, 'goalVerdict', goal(share('Ana', 6, 'above', **duty), share('Bo', 1, 'below', **duty), share('Cy', 3, 'within', **duty),
                                                  metric='duties', unit='duties'), 'Even duties', True)
    assert got['text'] == '2 of 3 people are outside what Even duties allows: 1 over, 1 under.'
    assert got['more'] == 'An equal share is 3 duties; the goal allows 2–4 duties. The furthest is 2 duties over.'


def test_a_met_goal_and_one_for_nobody_are_said_apart(client_modules):
    met = run(client_modules, 'goalVerdict', goal(share('Ana', 70, 'within'), share('Bo', 72, 'within')), 'Fair share', True)
    assert met['tone'] == 'ok' and met['text'] == 'Everyone is within Fair share.'
    assert run(client_modules, 'goalVerdict', goal(), 'Fair share', True) == {'tone': 'none', 'text': 'Fair share applies to nobody in this rota.', 'more': ''}


def test_a_goal_says_how_it_shares_in_one_line(client_modules):
    """An equal share takes no account of time away; shares that differ under it already carry a person's own adjustment."""
    def basis(share_by, *people, aim='workload_spread'):
        return run(client_modules, 'goalBasis', {**goal(*people), 'aim': aim, **({'share_by': share_by} if share_by else {})})
    same, own = (share('Ana', 74, 'above'), share('Bo', 40, 'within')), (share('Ana', 74, 'above'), share('Bo', 40, 'within', 36.1))
    assert basis('equal', *same) == 'Shared equally: not adjusted for leave, days away or part-time work.'
    assert basis('equal', *own) == basis('equal', same[0]) == 'Shared equally: not adjusted for leave or days away.'
    assert basis('available_days', *own, aim='equal_share') == 'Shared by days each person is available.'
    # Nothing is claimed when the server did not say, or when each person has a target instead of a share.
    assert basis(None, *same) == basis('equal', *same, aim='target') == basis('equal') == ''


def test_own_limits_are_never_given_as_one_range(client_modules):
    """Shared by days available, each person has their own limit: no single range is claimed."""
    rows = [share('Ana', 5, 'above', 3, 2, 4), share('Bo', 5, 'within', 5, 4, 6)]
    assert run(client_modules, 'goalRange', rows, 'duties') == ''
    got = run(client_modules, 'goalVerdict', goal(*rows, metric='duties', unit='duties'), 'Even duties', True)
    assert got['more'] == 'Each person has their own share and limit. The furthest is 1 duty over.'
    assert run(client_modules, 'goalRange', [share('Ana', 5, 'within', 3, 2, None)], 'duties') == 'at least 2 duties'


def test_staff_read_only_their_own_side_of_the_goal(client_modules):
    over = run(client_modules, 'goalVerdict', goal(share('Ana', 74, 'above')), 'Fair share', False)
    assert over['text'] == 'You have more hours than Fair share allows.' and over['more'] == 'You have 74 h, 1.5 h over; the goal allows up to 72.5 h.'
    within = run(client_modules, 'goalVerdict', goal(share('Ana', 60, 'within')), 'Fair share', False)
    assert within == {'tone': 'ok', 'text': 'You are within Fair share.', 'more': 'You have 60 h; the goal allows up to 72.5 h.'}


def test_staff_read_their_own_figure(client_modules):
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 1, 1.2, 'within')), False) == {
        'tone': 'ok', 'text': 'You have 1 duty, within the expected range.', 'more': '1.2 expected · A general guide, not your goal'}


def test_workload_says_the_spread_and_that_it_is_not_adjusted(client_modules):
    rows = [{'person_id': 'a', 'scheduled_hours': '52.5'}, {'person_id': 'b', 'scheduled_hours': 88}, {'person_id': 'c', 'scheduled_hours': 60}]
    got = run(client_modules, 'workloadAnswer', rows, '')
    assert got['text'] == '3 people have between 52.5 and 88 scheduled hours.' and got['more'].startswith('Not adjusted for leave')
    # A weekly breakdown has several rows per person: people are still counted once and the hours are said per week.
    weekly = run(client_modules, 'workloadAnswer', [*rows, {'person_id': 'a', 'scheduled_hours': 4}], 'week')
    assert weekly['text'] == '3 people have between 4 and 88 scheduled hours a week.'
    assert run(client_modules, 'workloadAnswer', rows[:1], '') is None
