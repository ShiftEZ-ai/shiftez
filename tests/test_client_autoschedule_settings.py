"""Configuration › Auto-schedule & scoring in the client: what the current choices lead to is said in plain words that
follow the numbers, a save sends only what changed (so an untouched setting keeps following its own default), and Used by
on the record lists counts people once and never guesses from a list that is not held."""
import json
import os
import subprocess

from tests.test_client_settings_sections import DEPT_DOM


def run(client_modules, body, locale='en_GB.UTF-8'):
    script = DEPT_DOM + f"""
const auto = await import({json.dumps((client_modules / 'autoschedule_settings.js').as_uri())});
const use = await import({json.dumps((client_modules / 'record_use.js').as_uri())});
""" + body
    env = {**os.environ, 'LC_ALL': locale}
    done = subprocess.run(['node', '--input-type=module', '-'], input=script, capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_what_matters_is_said_in_the_order_of_the_weights(client_modules):
    got = run(client_modules, """
const say = (coverage, rules, fairness, preferences, stability) => auto.prioritiesInWords({coverage, rules, fairness, preferences, stability});
console.log(JSON.stringify([say(35, 25, 20, 15, 5), say(30, 10, 30, 10, 0), say(1, 0, 0, 0, 0), say(0, 0, 0, 0, 0)]));process.exit(0);
""")
    assert got == [
        'Coverage matters most, then rules & targets, then fairness, then preferences, then stability.',
        'Coverage and fairness matter most equally, then rules & targets and preferences equally. Stability does not count.',
        'Coverage matters most. Rules & targets, fairness, preferences and stability do not count.', '']


def test_how_long_a_run_takes_names_every_way_it_stops(client_modules):
    got = run(client_modules, """
const base = {search: 5, max: 60, stall: 10, fairness: 15, gap: '', score: ''}, say = o => auto.timeInWords({...base, ...o});
console.log(JSON.stringify([say({}), say({gap: 2, score: 90, fairness: 10}), say({stall: 0}), say({search: NaN})]));process.exit(0);
""")
    assert got == [
        'A run searches for up to 5 min, and stops sooner after 10 s without a better schedule (15 s while fair shares still improve). Add time can extend it to 1 h in all.',
        'A run searches for up to 5 min, and stops sooner after 10 s without a better schedule, within 2% of the best possible or at score 90. Add time can extend it to 1 h in all.',
        'A run searches for up to 5 min, and uses all of it unless the best possible schedule is found. Add time can extend it to 1 h in all.', '']


def test_list_formatting_follows_runtime_locale(client_modules):
    body = """
console.log(JSON.stringify({
  priorities: auto.prioritiesInWords({coverage: 1, rules: 0, fairness: 0, preferences: 0, stability: 0}),
  time: auto.timeInWords({search: 5, max: 60, stall: 10, fairness: 10, gap: 2, score: 90}),
}));process.exit(0);
"""
    gb = run(client_modules, body, locale='en_GB.UTF-8')
    us = run(client_modules, body, locale='en_US.UTF-8')
    assert gb['priorities'] == 'Coverage matters most. Rules & targets, fairness, preferences and stability do not count.'
    assert us['priorities'] == 'Coverage matters most. Rules & targets, fairness, preferences, and stability do not count.'
    assert 'best possible or at score 90' in gb['time']
    assert 'best possible, or at score 90' in us['time']


def test_a_save_sends_only_what_changed(client_modules):
    got = run(client_modules, """
const was = {mode: 'fill_gaps', search_minutes: 5, target_score: 90, extension_minutes: 5, 'scoring.weights': {coverage: 35, rules: 25}, 'scoring.preferences_blend': {mean: 7, worst: 3}};
const sent = o => auto.changedOptions(was, {...was, ...o});
console.log(JSON.stringify([sent({}), sent({extension_minutes: 9}), sent({search_minutes: 8, target_score: ''}), sent({'scoring.preferences_blend': {mean: 5, worst: 3}}),
  sent({'scoring.weights': {coverage: 40, rules: 25}})]));process.exit(0);
""")
    assert got == [None, None, {'search_minutes': 8, 'target_score': None},
                   {'scoring': {'preferences_mean_weight': 5, 'preferences_worst_weight': 3}}, {'scoring': {'weights': {'coverage': 40, 'rules': 25}}}]


def test_used_by_counts_each_person_once_and_never_guesses(client_modules):
    got = run(client_modules, """
const people = [{id: 'a', current_category_ids: ['r1']}, {id: 'b', current_category_ids: ['r1', 'r2']}, {id: 'gone', active: false, current_category_ids: ['r2']}];
const grants = [{id: 'g1', person_id: 'a', capability_id: 'c', starts_on: '2026-01-01'}, {id: 'g2', person_id: 'a', capability_id: 'c', starts_on: '2026-02-01'},
  {id: 'g3', person_id: 'b', capability_id: 'c', starts_on: '2026-01-01', ends_on: '2026-03-01'}, {id: 'g4', person_id: 'gone', capability_id: 'c', starts_on: '2026-01-01'},
  {id: 'g5', person_id: 'b', capability_id: 'd', starts_on: '2027-01-01'}, {id: 'g6', person_id: 'b', capability_id: 'd', starts_on: '2026-01-01', revoked: true}];
const lists = {people, grants}, held = {people: '1', grants: '1'}, day = '2026-10-05';
const ranks = use.recordUse('categories', lists, held, day), skills = use.recordUse('capabilities', lists, held, day);
console.log(JSON.stringify({r1: ranks.words('r1'), r2: ranks.words('r2'), none: ranks.words('r3'), c: skills.words('c'), d: skills.words('d'),
  notHeld: use.recordUse('capabilities', lists, {people: '1'}, day), notCounted: use.recordUse('tags', lists, held, day)}));process.exit(0);
""")
    assert got == {'r1': '2 people', 'r2': '1 person', 'none': 'Not used', 'c': '1 person', 'd': 'Not used', 'notHeld': None, 'notCounted': None}
