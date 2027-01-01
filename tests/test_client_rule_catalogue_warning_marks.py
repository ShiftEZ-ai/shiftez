"""A line's row mark in the rule editor (rule_catalogue.ts `issueMark`, `otherLineOf`, `checkWords().warn`), from the real
compiled client in Node: a Companion cover line that adds no cover yet is a warning with its own words (issue 2197)."""
import json
import subprocess

ENTRY = {'id': 'companion_cover', 'name': 'Companion cover', 'numbers': {'min': []}, 'levels': ['mandatory']}


def run(client_modules, expr, data):
    script = (f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              "const names={label:(f,v)=>v,tag:()=>undefined};"
              f"console.log(JSON.stringify({expr}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_a_line_that_adds_no_cover_yet_is_marked_as_a_warning_without_another_line(client_modules):
    warnings = [{'kind': kind, 'line': 0, 'line_id': 'a', 'message': 'Adds no cover yet: ' + kind}
                for kind in ('companion_no_supervised_duty', 'companion_no_qualified_supervisor')]
    out = run(client_modules, 'i.w.map(w=>[m.issueMark(w.kind),m.otherLineOf(w,"a"),'
                              'm.checkWords(i.entry,()=>[{id:"a",numbers:{}}],names).warn(w)])',
              {'w': warnings, 'entry': ENTRY})
    for (mark, other, words), warning in zip(out, warnings):
        assert mark == {'text': '⚠ No cover yet', 'tone': 'warn'}
        assert other == ''  # no "Show the other line" button
        assert words == warning['message']


def test_other_marks_keep_their_words_and_tones(client_modules):
    out = run(client_modules, '[i.kinds.map(m.issueMark),m.otherLineOf(i.both,"a"),m.otherLineOf(i.both,"b")]',
              {'kinds': ['refused', 'same', 'both', 'inherits', 'weaker'],
               'both': {'kind': 'both', 'line_id': 'b', 'other_id': 'a'}})
    marks, from_other, from_own = out
    assert marks == [{'text': '⚠ Refused', 'tone': 'err'}, {'text': '⚠ Same line', 'tone': 'err'},
                     {'text': '⚠ Both apply', 'tone': 'warn'}, {'text': '⚠ Inherits a conflict', 'tone': 'err'},
                     {'text': '⚠ Weaker', 'tone': 'warn'}]
    assert (from_other, from_own) == ('b', 'a')


def test_both_apply_warning_names_future_start_day_when_not_today(client_modules):
    lines = [{'id': 'a', 'numbers': {'max': {'value': 4}}}, {'id': 'b', 'numbers': {'max': {'value': 3}}}]
    warnings = [
        {'kind': 'both', 'line_id': 'b', 'other_id': 'a', 'people': 1},
        {'kind': 'both', 'line_id': 'b', 'other_id': 'a', 'people': 2, 'from': '2027-02-03'},
    ]
    out = run(client_modules, 'i.w.map(w=>m.checkWords(i.entry,()=>i.lines,names).warn(w))',
              {'w': warnings, 'lines': lines, 'entry': ENTRY})
    assert 'both apply to 1 person today:' in out[0]
    assert 'both apply to 2 people from 3 Feb 2027:' in out[1]
    assert 'today' not in out[1]


def test_the_reasons_of_several_refused_lines_stand_beside_their_count(client_modules):
    most, order = 'change the maximum. It must be less than or equal to {}', 'The maximum is below the minimum: no session could meet it.'
    said = lambda n, limit=500: f'Line {n}: ' + most.format(limit)  # noqa: E731
    out = run(client_modules, 'i.map(m.refusedWhy)', [
        [], [[], [said(2)]], [['Choose a reason'], [], ['Choose a reason']], [[said(1)], [], [said(3)]], [[order], [said(2)]],
        [[said(1)], [said(2)], [], [said(4)], [said(5, 100)]], [[said(n, n)] for n in range(1, 6)]])
    assert out == ['', said(2), 'Lines 1 and 3: Choose a reason', 'Lines 1 and 3: ' + most.format(500), f'Line 1: {order[:-1]}; {said(2)}',
                   f'Lines 1, 2 and 4: {most.format(500)}; {said(5, 100)}', '; '.join(said(n, n) for n in (1, 2, 3)) + '; and 2 more']


def test_a_covered_line_is_said_in_the_servers_words_and_names_the_tighter_one(client_modules):
    warning = {'kind': 'no_effect', 'line': 1, 'line_id': 'b', 'other': 0, 'other_id': 'a', 'numbers': ['max'], 'message': 'Covered by line 1: at most 2 is always reached first'}
    mark, other, words = run(client_modules, '[m.issueMark(i.w.kind,"≤ 2"),m.otherLineOf(i.w,"b"),m.checkWords(i.entry,()=>[{id:"a",numbers:{}},{id:"b",numbers:{}}],names).warn(i.w)]',
                             {'w': warning, 'entry': ENTRY})
    assert (mark, other) == ({'text': '⚠ Covered by ≤ 2', 'tone': 'warn'}, 'a')
    assert words == warning['message']


def test_a_covered_line_always_names_what_covers_it(client_modules):
    """"Covered" alone is the Schedule's word for a session that has all its people."""
    assert run(client_modules, "[m.issueMark('no_effect','≤ 4 and ≥ 1').text,m.issueMark('no_effect').text,m.issueMark('no_effect','Not allowed').text]", {}) == [
        '⚠ Covered by ≤ 4 and ≥ 1', '⚠ Covered by another line', '⚠ Covered by “Not allowed”']


def test_a_split_placement_order_is_a_warning_in_the_servers_words(client_modules):
    warning = {'kind': 'split_order', 'line': 0, 'line_id': 'a', 'message': 'Positions are only compared within one rule'}
    out = run(client_modules, '[m.issueMark(i.w.kind),m.otherLineOf(i.w,"a"),'
                              'm.checkWords(i.entry,()=>[{id:"a",numbers:{}}],names).warn(i.w)]',
              {'w': warning, 'entry': ENTRY})
    assert out == [{'text': '⚠ Split order', 'tone': 'warn'}, '', warning['message']]


def test_lines_that_cannot_be_met_are_an_error_at_each_of_them_in_the_servers_words(client_modules):
    warning = {'kind': 'impossible', 'line': 0, 'line_id': 'a', 'other_id': 'b', 'others': [{'line_id': 'b', 'limit': 2}, {'line_id': 'c', 'limit': 2}],
               'message': 'Cannot be met: line 1 at least 3; lines 2, 3 at most 2'}
    out = run(client_modules, '[m.issueMark(i.w.kind),["a","b","c","d"].map(id=>m.warnsOf(i.w,id)),m.otherLineOf(i.w,"a"),m.otherLineOf(i.w,"c"),'
                              'm.checkWords(i.entry,()=>[{id:"a",numbers:{}},{id:"b",numbers:{}}],names).warn(i.w)]',
              {'w': warning, 'entry': ENTRY})
    assert out == [{'text': '⚠ Cannot be met', 'tone': 'err'}, [True, True, True, False], 'b', 'a', warning['message']]


def test_many_lines_are_listed_shortly_in_needs_attention(client_modules):
    script = (f"const m=await import({json.dumps((client_modules/'rules_tree.js').as_uri())});"
              "console.log(JSON.stringify([1,2,6,8].map(n=>m.lineList(Array.from({length:n},(_,i)=>`line ${i+3}`)))));")
    out = json.loads(subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15).stdout)
    assert out == ['line 3', 'lines 3, 4', 'lines 3, 4, 5, 6, 7, 8', 'lines 3, 4, 5, 6, 7, 8 and 2 more']


def test_disjoint_minimums_exceeding_a_maximum_mark_every_line_and_format_in_needs_attention(client_modules):
    warning = {'kind': 'impossible', 'line': 0, 'line_id': 'a', 'other_id': 'c',
               'needs': [{'line': 0, 'line_id': 'a', 'number': 'min', 'need': 2},
                         {'line': 1, 'line_id': 'b', 'number': 'min', 'need': 2}],
               'others': [{'line_id': 'c', 'limit': 3}],
               'message': 'Cannot be met: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3'}
    out = run(client_modules, '[m.issueMark(i.w.kind),["a","b","c","d"].map(id=>m.warnsOf(i.w,id)),'
                              'm.otherLineOf(i.w,"a"),m.otherLineOf(i.w,"b"),m.otherLineOf(i.w,"c"),'
                              'm.checkWords(i.entry,()=>[{id:"a",numbers:{}},{id:"b",numbers:{}},{id:"c",numbers:{}}],names).warn(i.w)]',
              {'w': warning, 'entry': ENTRY})
    assert out == [{'text': '⚠ Cannot be met', 'tone': 'err'}, [True, True, True, False], 'c', 'a', 'a', warning['message']]

    script = (f"const m=await import({json.dumps((client_modules/'rules_tree.js').as_uri())});"
              "const ids=['a','b','c','d','e','f','g','h'];"
              "const L=id=>`line ${ids.indexOf(id)+1}`;"
              "console.log(JSON.stringify(["
              "m.impossibleNeeds({number:'min',need:3},['a','b'],L),"
              "m.impossibleNeeds({number:'min',need:4,needs:[{number:'min',need:2},{number:'min',need:2}]},['a','b','c'],L),"
              "m.impossibleNeeds({number:'min',need:6,needs:[{number:'min',need:2},{number:'target',need:2},{number:'min',need:2}]},['a','b','c','d'],L),"
              "m.impossibleNeeds({number:'min',need:8,needs:Array.from({length:8},()=>({number:'min',need:1}))},[...ids,'m'],L)"
              "]));")
    formatted = json.loads(subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15).stdout)
    assert formatted == [
        'line 1 at least 3',
        'line 1 at least 2 and line 2 at least 2 need 4',
        'line 1 at least 2, line 2 prefers 2 and line 3 at least 2 need 6',
        'line 1 at least 1, line 2 at least 1, line 3 at least 1, line 4 at least 1, line 5 at least 1, line 6 at least 1 and 2 more need 8',
    ]
