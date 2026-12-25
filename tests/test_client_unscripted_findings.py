"""Client unit tests for unscripted smaller findings (issue 2137): secondary auto-schedule clash copy and score bar units."""
import json
import subprocess

from .test_client_autoschedule_live import FAKE_DOM, GLOBALS


def _run_node(client_modules, module_name, body, data=None):
    script = (
        GLOBALS + FAKE_DOM
        + "document.createElementNS=(ns,t)=>new N(t);"
        + "N.prototype.addEventListener=function(){};"
        + "N.prototype.replaceChildren=function(...ns){for(const k of this.children)k.remove();this._t=String();this.append(...ns);};"
        + f"const m=await import({json.dumps((client_modules / module_name).as_uri())});"
        + "const a=JSON.parse(process.argv[1]);" + body
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(data)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(out.stdout)


def test_secondary_clash_cause_never_shows_incomplete_total_jargon(client_modules):
    conflict = {
        'proven': True,
        'causes': [
            {
                'message': 'Minimum cover and maximum hours cannot both be met.',
                'requirements': [
                    {'kind': 'policy', 'rule_id': 'r1', 'name': 'Minimum cover'},
                    {'kind': 'policy', 'rule_id': 'r2', 'name': 'Max hours'},
                ],
                'evidence': {'complete': False, 'message': 'These named requirements conflict; a staffing total has not been established.'},
                'decisions': [],
            },
            {
                'message': '',
                'requirements': [{'kind': 'policy', 'rule_id': 'r1', 'name': 'Minimum cover'}],
                'evidence': {'complete': False, 'message': 'These named requirements conflict; a staffing total has not been established.'},
                'decisions': [],
            },
        ],
    }
    got = _run_node(
        client_modules,
        'autoschedule_result.js',
        """
        const h = {
          ruleName: id => id, person: id => id, clinic: () => '',
          openRule(){}, eligibility(){}, workspace: { id: 'w', revision: 1 }, done: async () => {},
        };
        const card = m.clashCard(a, h);
        console.log(JSON.stringify({ text: card.textContent }));
        """,
        conflict,
    )
    assert 'staffing total has not been established' not in got['text']
    assert 'These requirements cannot all be met together.' in got['text']


def test_score_why_labels_lost_points_with_pts_unit(client_modules):
    score = {
        'score': 0, 'uncapped_score': 0, 'publishable': False, 'blocking_count': 1,
        'components': {
            'coverage': {'value': 0, 'weight': 1, 'lost': 100},
            'fairness': {'value': 0.75, 'weight': 1, 'lost': 12.5},
        },
        'why': [], 'people': {},
    }
    got = _run_node(
        client_modules,
        'score.js',
        """
        const parts = m.scoreWhy(a, id => id);
        console.log(JSON.stringify({ bars: parts[1].textContent }));
        """,
        score,
    )
    assert '−100 pts' in got['bars']
    assert '−12.5 pts' in got['bars']
    assert '−100.0' not in got['bars']


def test_score_why_says_each_lost_point_and_each_person_once(client_modules):
    """A part's points stand beside its bar: a reason says its own only when the part has several. Someone whose every
    reason is in that list is not named again below it."""
    fair, cover, late = '8 h vs aim 4.0', '4 h uncovered', '9 h vs aim 4.0'
    score = {
        'score': 50, 'publishable': True, 'blocking_count': 0,
        'components': {'coverage': {'value': 0.5, 'weight': 1, 'lost': 20}, 'fairness': {'value': 0.5, 'weight': 1, 'lost': 30}},
        'why': [{'component': 'coverage', 'points': 20, 'text': cover}, {'component': 'fairness', 'points': 18, 'text': fair},
                {'component': 'fairness', 'points': 12, 'text': late}],
        'people': {'told': {'score': 10, 'issues': [{'points': 18, 'text': fair}]},
                   'more': {'score': 40, 'issues': [{'points': 1, 'text': 'A wish not met'}]}},
    }
    got = _run_node(client_modules, 'score.js', """
        const parts = m.scoreWhy(a, id => id);
        const named = [...parts[2].querySelectorAll('strong')].filter(n => n.tagName === 'STRONG').map(n => n.children[0].className === 'sr-only' ? 'read out' : 'seen');
        console.log(JSON.stringify({ why: parts[2].textContent, people: parts[3].textContent, named }));
        """, score)
    assert '20.0' not in got['why'] and '−18.0' in got['why'] and '−12.0' in got['why']
    # Two reasons of one part in a row name it once on the page, and each time to a screen reader.
    assert got['named'] == ['seen', 'seen', 'read out'] and got['why'].count('Fairness') == 2
    assert 'more' in got['people'] and 'told' not in got['people']
