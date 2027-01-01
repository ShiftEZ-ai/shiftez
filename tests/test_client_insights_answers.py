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
    assert got == {'tone': 'ok', 'text': 'Everyone is within the expected range', 'more': ''}


def test_people_outside_are_counted_once(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(
        person('Ana', 16, 11, 'above'), person('Bo', 8, 11, 'below'), person('Cy', 11, 11, 'within')), True)
    # A general guide is never raised as the department's own problem; the rows say who and by how much.
    assert got == {'tone': 'none', 'text': '2 of 3 outside the expected range', 'more': ''}


def test_people_without_an_expected_share_are_said_not_judged(client_modules):
    got = run(client_modules, 'fairnessAnswer', spread(person('Ana', 11, 11, 'within'), person('Bo', 11, 11, 'within'), person('Cy', 3, None, None)), True)
    assert got['text'] == 'Everyone is within the expected range'
    assert got['more'] == '1 person not compared (no expected share)'


def test_nothing_published_or_counted_has_no_answer(client_modules):
    assert run(client_modules, 'fairnessAnswer', spread(), True) is None
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 0, None, None)), True) is None
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 0, 0, 'within')), True) is None


def test_a_goal_answers_with_its_own_actual_and_range(client_modules):
    goal = spread({'person_id': 'a', 'name': 'Ana', 'actual': 5, 'value': 99, 'expected': 3, 'status': 'above'},
                  {'person_id': 'b', 'name': 'Bo', 'actual': 3, 'value': 99, 'expected': 3, 'status': 'within'}, basis='goal')
    got = run(client_modules, 'fairnessAnswer', goal, True)
    assert got == {'tone': 'out', 'text': '1 of 2 outside the goal’s range', 'more': ''}


def share(name, actual, status, expected=72.22, low=0, high=72.5):
    return {'person_id': name, 'name': name, 'actual': actual, 'expected': expected, 'low': low, 'high': high, 'status': status}


def goal(*people, metric='workload', unit='h'):
    return {'metric': metric, 'unit': unit, 'people': list(people)}


def test_the_goal_answers_how_many_are_over_and_leaves_the_figures_to_its_chart(client_modules):
    """The limit is what a goal allows (72.5 h), not the equal share (72.2 h): someone at 74 h is 1.5 h over it."""
    got = run(client_modules, 'goalVerdict', goal(share('Ana', 74, 'above'), share('Bo', 102, 'above'), share('Cy', 31.5, 'within')), 'Fair share', True)
    assert got == {'tone': 'out', 'text': '2 of 3 over the limit', 'more': ''}
    assert run(client_modules, 'goalExcess', share('Ana', 74, 'above')) == 1.5
    # With one person there is no chart: their figure and what the goal allows are said.
    one = run(client_modules, 'goalVerdict', goal(share('Ana', 74, 'above')), 'Fair share', True)
    assert one == {'tone': 'out', 'text': '1 of 1 over the limit', 'more': '74 h · Up to 72.5 h'}


def test_two_reads_of_a_goal_are_one_fact_only_with_the_same_figures(client_modules):
    said = goal(share('Ana', 74, 'above'), share('Bo', 31.5, 'within'))
    assert run(client_modules, 'sameFigures', said, goal(share('Bo', 31.5, 'within'), share('Ana', 74, 'above'))) is True
    assert run(client_modules, 'sameFigures', said, goal(share('Ana', 80, 'above'), share('Bo', 31.5, 'within'))) is False
    assert run(client_modules, 'sameFigures', said, goal(share('Ana', 74, 'above'))) is False


def test_a_goal_with_both_limits_counts_each_side(client_modules):
    duty = {'expected': 3, 'low': 2, 'high': 4}
    got = run(client_modules, 'goalVerdict', goal(share('Ana', 6, 'above', **duty), share('Bo', 1, 'below', **duty), share('Cy', 3, 'within', **duty),
                                                  metric='duties', unit='duties'), 'Even duties', True)
    assert got['text'] == '2 of 3 outside the goal: 1 over, 1 under'
    under = run(client_modules, 'goalVerdict', goal(share('Bo', 1, 'below', **duty), share('Cy', 3, 'within', **duty), metric='duties', unit='duties'), 'Even duties', True)
    assert under['text'] == '1 of 2 under the minimum'


def test_a_met_goal_and_one_for_nobody_are_said_apart(client_modules):
    met = run(client_modules, 'goalVerdict', goal(share('Ana', 70, 'within'), share('Bo', 72, 'within')), 'Fair share', True)
    assert met['tone'] == 'ok' and met['text'] == 'Everyone is within the goal'
    assert run(client_modules, 'goalVerdict', goal(), 'Fair share', True) == {'tone': 'none', 'text': 'Fair share applies to nobody in this rota', 'more': ''}


def test_a_goal_says_how_it_shares_in_one_line(client_modules):
    """An equal share takes no account of time away; shares that differ under it already carry a person's own adjustment."""
    def basis(share_by, *people, aim='workload_spread'):
        return run(client_modules, 'goalBasis', {**goal(*people), 'aim': aim, **({'share_by': share_by} if share_by else {})})
    same, own = (share('Ana', 74, 'above'), share('Bo', 40, 'within')), (share('Ana', 74, 'above'), share('Bo', 40, 'within', 36.1))
    assert basis('equal', *same) == 'Equal shares: no allowance for leave, days away or part-time work'
    assert basis('equal', *own) == basis('equal', same[0]) == 'Equal shares: no allowance for leave or days away'
    assert basis('available_days', *own, aim='equal_share') == 'Shared by days each person is available'
    # Nothing is claimed when the server did not say, or when each person has a target instead of a share.
    assert basis(None, *same) == basis('equal', *same, aim='target') == basis('equal') == ''


def test_own_limits_are_never_given_as_one_range(client_modules):
    """Shared by days available, each person has their own limit: no single range is claimed."""
    rows = [share('Ana', 5, 'above', 3, 2, 4), share('Bo', 5, 'within', 5, 4, 6)]
    assert run(client_modules, 'goalRange', rows, 'duties') == ''
    got = run(client_modules, 'goalVerdict', goal(*rows, metric='duties', unit='duties'), 'Even duties', True)
    assert got['text'] == '1 of 2 over the limit' and got['more'] == ''
    assert run(client_modules, 'goalRange', [share('Ana', 5, 'within', 3, 2, None)], 'duties') == 'at least 2 duties'


def test_staff_read_only_their_own_side_of_the_goal(client_modules):
    over = run(client_modules, 'goalVerdict', goal(share('Ana', 74, 'above')), 'Fair share', False)
    assert over == {'tone': 'out', 'text': '74 h, 1.5 h over the limit', 'more': ''}
    under = run(client_modules, 'goalVerdict', {**goal(share('Ana', 7, 'below', 11, 9.8, 12)), 'unit': 'duties'}, 'Fair share', False)
    assert under['text'] == '7 duties, 2.8 under the minimum'  # the unit once
    within = run(client_modules, 'goalVerdict', goal(share('Ana', 60, 'within')), 'Fair share', False)
    assert within == {'tone': 'ok', 'text': '60 h, within the goal', 'more': ''}


def test_staff_read_their_own_figure(client_modules):
    assert run(client_modules, 'fairnessAnswer', spread(person('Ana', 1, 1.2, 'within')), False) == {
        'tone': 'ok', 'text': '1 duty, within the expected range', 'more': ''}
    none = run(client_modules, 'fairnessAnswer', spread(person('Ana', 1, None, None)), False)
    assert none is None or 'No expected share' in none['more']


def test_workload_says_the_spread_and_that_it_is_not_adjusted(client_modules):
    rows = [{'person_id': 'a', 'scheduled_hours': '52.5'}, {'person_id': 'b', 'scheduled_hours': 88}, {'person_id': 'c', 'scheduled_hours': 60}]
    got = run(client_modules, 'workloadAnswer', rows, '')
    assert got['text'] == '3 people, 52.5 to 88 hours' and got['more'] == '' and got['tip'].startswith('Not adjusted for leave')
    # A weekly breakdown has several rows per person: people are still counted once and the hours are said per week.
    weekly = run(client_modules, 'workloadAnswer', [*rows, {'person_id': 'a', 'scheduled_hours': 4}], 'week')
    assert weekly['text'] == '3 people, 4 to 88 hours a week'
    assert run(client_modules, 'workloadAnswer', rows[:1], '') is None
