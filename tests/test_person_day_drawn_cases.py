"""Small fixed-seed parity proof for the person-day drawing.

The full review draws 300 cases against the rota check. This keeps a deterministic 40-case
sample in the repository so a renderer regression turns red quickly.
"""
import json
import random
import subprocess


def cases():
    rng = random.Random(4671)
    out = []
    kinds = ('max_duties', 'max_hours', 'min_rest')
    for case in range(40):
        rows = []
        expected = {}
        seen_kinds = set()
        for line in range(rng.randint(5, 20)):
            kind = rng.choice(kinds)
            group = kind
            value = rng.randint(1, 12)
            state = 'holds' if kind not in seen_kinds or rng.random() < .55 else rng.choice(('replaced', 'no_effect'))
            seen_kinds.add(kind)
            if kind == 'min_rest':
                rule = {'kind': kind, 'hours': value}
            elif kind == 'max_hours':
                rule = {'kind': kind, 'hours': value, 'window': 'month'}
            else:
                rule = {'kind': kind, 'maximum': value, 'window': 'week'}
            scope = {}
            if rng.random() < .3:
                scope['category_ids'] = ['rank']
            if rng.random() < .25:
                scope['service_ids'] = [f'clinic-{rng.randint(1, 3)}']
            if rng.random() < .2:
                scope['weekdays'] = [rng.randrange(7)]
            row = {'policy_id': kind, 'name': kind.replace('_', ' '), 'line_id': f'{case}-{line}', 'line': line,
                   'rule': rule, 'scope': scope, 'severity': 'mandatory' if rng.random() < .7 else 'advisory',
                   'strength': 'medium', 'state': state, 'behind': [], 'group': group}
            rows.append(row)
            if state == 'holds':
                expected.setdefault(group, []).append((row['line_id'], value))
        out.append({'rows': rows, 'expected': expected})
    return out


def _check(result, data):
    assert len(result) == len(data)
    for got, case in zip(result, data):
        by_group = {topic['group']: topic for topic in got}
        for group, held in case['expected'].items():
            topic = by_group[group]
            hold_ids = {line for shown in topic['holds'] for line in shown['lines']}
            idle_ids = {line for shown in topic['idle'] + topic['replaced'] for line in shown['lines']}
            assert {line for line, _ in held} <= hold_ids
            assert not hold_ids & idle_ids
            values = [value for _, value in held]
            strict = min(values) if group != 'min_rest' else max(values)
            assert strict in [shown['value'] for shown in topic['most']]


def test_fixed_seed_drawn_cases_keep_the_rota_check_number(client_modules):
    data = cases()
    script = f"""
await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});
const m=await import({json.dumps((client_modules/'person_day.js').as_uri())});
const fs=await import('node:fs');const cases=JSON.parse(fs.readFileSync(0,'utf8'));
const name=(k,id)=>id;
const out=cases.map(c=>m.dayTopics(c.rows,'me',name).map(t=>({{group:(t.holds[0]||t.replaced[0]||t.idle[0]).lines[0].group,title:t.title,holds:t.holds.flatMap(s=>s.lines.map(l=>l.line_id)),idle:t.idle.flatMap(s=>s.lines.map(l=>l.line_id)),replaced:t.replaced.flatMap(s=>s.lines.map(l=>l.line_id)),most:t.most.map(s=>({{value:s.lines[0].rule.kind==='min_rest'||s.lines[0].rule.kind==='max_hours'?s.lines[0].rule.hours:s.lines[0].rule.maximum,lines:s.lines.map(l=>l.line_id)}}))}})));
console.log(JSON.stringify(out));
"""
    result = json.loads(subprocess.run(['node', '--input-type=module', '-e', script], input=json.dumps(data), capture_output=True, text=True, check=True, timeout=30).stdout)
    # Rehydrate the compact line ids used by the JS output for the assertions above.
    expanded = []
    for got in result:
        expanded.append([{'group': t['group'], 'title': t['title'], 'holds': [{'lines': [x]} for x in t['holds']],
                          'idle': [{'lines': [x]} for x in t['idle']], 'replaced': [{'lines': [x]} for x in t['replaced']],
                          'most': [{'value': x['value'], 'lines': x['lines']} for x in t['most']]} for t in got])
    _check(expanded, data)
    # A planted wrong state is caught by the same proof.
    broken = json.loads(json.dumps(expanded))
    broken[0][0]['idle'].append(broken[0][0]['holds'].pop())
    try:
        _check(broken, data)
    except AssertionError:
        pass
    else:
        raise AssertionError('the planted holding fault did not turn the proof red')
