"""A rule's check findings and the Rules list's issues are read a bounded number of times, however many overlap (counted,
not timed), from the real compiled client in Node."""
import json
import subprocess


def run(client_modules, module, body):
    out = subprocess.run(['node', '--input-type=module', '-e',
                          f"const m=await import({json.dumps((client_modules / module).as_uri())});" + body],
                         capture_output=True, text=True, check=True, timeout=30)
    return json.loads(out.stdout)


def test_every_line_asks_for_its_findings_and_each_warning_is_worded_once_per_line(client_modules):
    out = run(client_modules, 'rule_catalogue.js', """
const N=200,lines=Array.from({length:N},(_,n)=>({id:'l'+n,numbers:{max:{value:3}}}));
let reads=0,worded=0;
const warnings=[];for(let n=0;n<N;n++)for(let k=1;k<=10&&n+k<N;k++)warnings.push({kind:'both',line_id:'l'+n,other_id:'l'+(n+k)});
const counted=warnings.map(w=>new Proxy(w,{get(t,k){if(k==='kind')reads++;return t[k];}}));
const found={issues:[],duplicates:[],overlaps:[],warnings:counted},words={same:()=>'same',warn:()=>{worded++;return 'both';}};
const f=m.lineFindings({numbers:{max:[]}},lines,found,words);
let total=0;for(let pass=0;pass<5;pass++)for(const l of lines)total+=f.of(l.id).length;
console.log(JSON.stringify({W:warnings.length,reads,worded,total}));""")
    assert out['total'] == 5 * 2 * out['W']  # both lines of a pair say it, in every pass
    assert out['worded'] == 2 * out['W']
    assert out['reads'] <= 12 * out['W']  # was every warning per line per question


def test_findings_keep_their_order_words_and_other_line(client_modules):
    out = run(client_modules, 'rule_catalogue.js', """
const lines=['a','b','c'].map(id=>({id,numbers:{max:{value:1}}}));
const found={overlaps:[],issues:[{field:'definition.rule.lines.0',message:'No'},{field:'',message:'Whole rule'}],duplicates:[{line_ids:['a','b']}],
  warnings:[{kind:'both',line_id:'b',other_id:'a'},{kind:'weaker',line_id:'c',other_id:'a'},{kind:'odd',line_id:'a'}]};
const words={same:()=>'twice',warn:w=>w.kind};const of=(e,f=found)=>{const r=m.lineFindings(e,lines,f,words);return {a:r.of('a'),c:r.of('c'),gone:r.of('gone'),kinds:r.warnings.map(w=>w.kind)};};
const slot=kind=>({max:[{kind}]});
console.log(JSON.stringify([of({numbers:slot('max_duties')}),of({safety:true,numbers:slot('min_rest')}),of({safety:true,mixed_safety:true,numbers:slot('max_duties')}),
  of({safety:true,mixed_safety:true,numbers:slot('min_rest')}).kinds,of({numbers:{}},null)]));""")
    plain, safety, mixed, mixed_safe, unchecked = out
    assert [(x['kind'], x['title'], x['message'], x['other']) for x in plain['a']] == [
        ('refused', 'This line is refused', 'No', ''), ('same', 'The same line twice', 'twice', 'b'),
        ('both', 'Both apply', 'both', 'b'), ('odd', 'Narrower but weaker', 'odd', '')]
    assert [x['kind'] for x in plain['c']] == ['weaker']  # the broader line of a weaker pair is not marked
    assert [x['message'] for x in plain['gone']] == ['Whole rule']  # a line not in the draft: the rule's own problems, as before
    assert safety['kinds'] == mixed_safe == ['weaker', 'odd']  # safety lines all apply: not a warning
    assert mixed['kinds'] == ['both', 'weaker', 'odd']
    assert unchecked == {'a': [], 'c': [], 'gone': [], 'kinds': []}


def test_the_rules_list_reads_a_rules_lines_once_for_all_its_issues(client_modules):
    out = run(client_modules, 'rules_tree.js', """
const lines=Array.from({length:100},(_,n)=>({id:'l'+n,numbers:{}}));let reads=0;
const rule={id:'p',definition:{rule:{on:true,get lines(){reads++;return lines;}}}},entry={id:'e',rule,reach:{},numbers:{}};
const attention=Array.from({length:500},(_,n)=>({id:'i'+n,kind:'both',rule_id:'p',catalogue_id:'e',people:n%5,line_ids:['l'+n%100,n%7?'l'+(n+1)%100:'gone']}));
const kept=m.actionableIssues({entries:[entry],attention,day:'2026-10-03'});
console.log(JSON.stringify({reads,kept:kept.length,want:attention.filter((x,n)=>x.people&&n%7).length}));""")
    assert out['kept'] == out['want'] > 0
    assert out['reads'] <= 2  # was once per issue
