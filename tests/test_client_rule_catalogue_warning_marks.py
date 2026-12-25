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
    out = run(client_modules, '[i.kinds.map(k=>m.issueMark(k)),m.otherLineOf(i.both,"a"),m.otherLineOf(i.both,"b")]',
              {'kinds': ['refused', 'same', 'both', 'inherits', 'weaker'],
               'both': {'kind': 'both', 'line_id': 'b', 'other_id': 'a'}})
    marks, from_other, from_own = out
    assert marks == [{'text': '⚠ Refused', 'tone': 'err'}, {'text': '⚠ Same line', 'tone': 'err'},
                     {'text': 'Both apply', 'tone': 'neutral'}, {'text': '⚠ Inherits a conflict', 'tone': 'err'},
                     {'text': '⊘ Covered by another line', 'tone': 'neutral'}]
    assert (from_other, from_own) == ('b', 'a')


def test_a_split_placement_order_is_a_warning_in_the_servers_words(client_modules):
    warning = {'kind': 'split_order', 'line': 0, 'line_id': 'a', 'message': 'Positions are only compared within one rule'}
    out = run(client_modules, '[m.issueMark(i.w.kind),m.otherLineOf(i.w,"a"),'
                              'm.checkWords(i.entry,()=>[{id:"a",numbers:{}}],names).warn(i.w)]',
              {'w': warning, 'entry': ENTRY})
    assert out == [{'text': '⚠ Split order', 'tone': 'warn'}, '', warning['message']]


def test_a_line_weaker_than_two_broader_ones_is_counted_once(client_modules):
    warnings = [{'kind': 'weaker', 'line_id': line, 'other_id': other} for line, other in (('a', 'c'), ('a', 'd'), ('b', 'c'))]
    warnings.append({'kind': 'both', 'line_id': 'e', 'other_id': 'c'})
    assert run(client_modules, '[m.warnedLines(i,k=>k==="weaker"),m.warnedLines(i,k=>k==="inherits")]', warnings) == [2, 0]


def test_a_covered_line_always_names_what_covers_it(client_modules):
    """"Covered" alone is the Schedule's word for a session that has all its people."""
    assert run(client_modules, "[m.issueMark('no_effect','≤ 4 and ≥ 1').text,m.issueMark('no_effect').text]", {}) == [
        '⊘ Covered by at most 4 and at least 1', '⊘ Covered by another line']
