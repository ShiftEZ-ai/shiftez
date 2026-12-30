"""The Rules page's plain words: the department's rules explained (questions in their order, each rule's level, safety,
revision, sentence and lines, then the conflicts) as plain text, and the Print or export pack saved as TXT for a view's
scope. Real compiled rules_tree.ts and rules_pack.ts in Node."""
import json
import re
import subprocess

from packages.contracts import schemas as s


def test_rules_text_reads_every_question_in_order_with_its_rules_lines_and_conflicts(client_modules):
    rules = {
        'at': '2026-11-28',
        'groups': [{'key': 'b', 'letter': 'B', 'label': 'Who works when', 'order': 2},
                   {'key': 'a', 'letter': 'A', 'label': 'How many people', 'order': 1},
                   {'key': 'z', 'letter': 'Z', 'label': 'Nothing here', 'order': 3}],
        'rules': [{'rule_id': 'r1', 'catalogue_id': 'c1', 'question_group': 'b', 'safety': True, 'level': 'mandatory',
                   'summary_sentence': 'Rest 11 hours between duties.', 'line_ids': ['l1']},
                  {'rule_id': 'r2', 'catalogue_id': 'c2', 'question_group': 'a', 'safety': False, 'level': 'advisory',
                   'summary_sentence': '', 'unexplained': True},
                  {'rule_id': 'r3', 'question_group': 'later', 'safety': False, 'level': 'advisory',
                   'summary_sentence': 'A rule under a newer question.', 'summary_short': 'Newer'}],
        'conflicts': [{'conflict_id': 'k1', 'sentence': 'Two lines set different maximums.', 'line_ids': ['l1', 'l2'],
                       'rule_ids': ['r1'], 'line_refs': [1, 2], 'reach': {'sessions_count': 3}}],
    }
    script = f"""const tree=await import({json.dumps((client_modules / 'rules_tree.js').as_uri())});
const d={json.dumps(rules)};
const text=tree.rulesText(d,r=>r.summary_short||r.rule_id,r=>r.rule_id==='r1'?['Everyone in all clinics · every day']:[]);
console.log(JSON.stringify(text.split('\\n')));process.exit(0);"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        'Rules on 28 Nov 2026', '',
        # Questions in their order; one with no rules is left out.
        'A. How many people', '',
        # A rule the server cannot explain says so; its check still applies.
        'r2 · Advisory', 'Can’t explain this rule right now. Its check still applies.', '',
        'B. Who works when', '',
        'r1 · Mandatory · Safety', 'Rest 11 hours between duties.', '- Everyone in all clinics · every day', '',
        # A rule under a question this client does not know is still in the file.
        'Newer · Advisory', 'A rule under a newer question.', '',
        'Conflicts', '', '- Two lines set different maximums. Lines #1 and #2.', '',
    ]


def test_active_unplaced_rules_use_the_translated_fallback_label(client_modules):
    terms_url = json.dumps((client_modules / 'terms.js').as_uri())
    script = f"""globalThis.document={{documentElement:{{lang:'en',dir:''}}}};
const terms=await import({terms_url});
const english=terms.unplacedActiveRulesLabel();
document.documentElement.lang='ar';document.documentElement.dir='rtl';
const arabic=terms.unplacedActiveRulesLabel();
console.log(JSON.stringify({{english,arabic}}));process.exit(0);"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True,
                         encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {'english': 'Other active rules', 'arabic': 'قواعد نشطة أخرى'}


def test_question_group_partition_keeps_inactive_rows_only_in_not_in_force():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / 'apps/web/src/rules_tree.ts').read_text(encoding='utf-8')
    assert "rows:rows.filter(x=>inForce(x)&&summaries.get(x.e.id)?.question_group===g.key)" in source
    assert "const notInForce=rows.filter(x=>!inForce(x))" in source
    assert "ruleIsInForce(x.e,linesOf(x.e).map(({line})=>line as RuleLine),effective)" in source
    assert "const unplaced=rows.filter(x=>inForce(x)&&!asked.some" in source
    assert "const notInForce=rows.filter(x=>!inForce(x))" in source


def test_rule_in_force_uses_unfiltered_lines_and_never_treats_empty_on_as_active(client_modules):
    script = f"""const {{ruleIsInForce}}=await import({json.dumps((client_modules / 'rules_tree.js').as_uri())});
const line=(id,effective)=>({{id,effective}}),active=l=>l.effective;
const on={{rule:{{definition:{{rule:{{on:true}}}}}}}},off={{rule:{{definition:{{rule:{{on:false}}}}}}}};
console.log(JSON.stringify({{
  filteredFuture:ruleIsInForce(on,[line('active','active'),line('future','future')],active),
  filteredEnded:ruleIsInForce(on,[line('active','active'),line('ended','ended')],active),
  emptyOn:ruleIsInForce(on,[],active),
  endedOn:ruleIsInForce(on,[line('ended','ended')],active),
  switchedOffCachedQuestion:ruleIsInForce(off,[line('active','active')],active),
  unplacedActive:ruleIsInForce(on,[line('active','active')],active)
}}));process.exit(0);"""
    import subprocess
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True,
                         encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {
        'filteredFuture': True, 'filteredEnded': True, 'emptyOn': False, 'endedOn': False,
        'switchedOffCachedQuestion': False, 'unplacedActive': True,
    }


def _rank_line():
    return {'id': 'l1', 'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['k1']}]},
            'where': None, 'numbers': {'max': {'value': 5, 'level': 'mandatory'}}, 'measure': 'duties',
            'period': {'kind': 'calendar_week'}, 'weekdays': list(range(7)), 'settings': {}}


def _pack(client_modules, runs):
    """Saves the pack as TXT for each run ({entries in view order, preset, draft, all: an unfiltered view, many: more
    rules than the server's limit, exceptions: approved person exceptions in force}) through a fresh host; the server
    stub returns the in-force rules among the ids asked for (all of them when no scope is sent), with a fingerprint of
    exactly the rules returned."""
    script = f"""globalThis.document={{cookie:'',addEventListener(){{}}}};globalThis.window=globalThis;const asked=[];
globalThis.addEventListener=()=>{{}};globalThis.location={{hash:''}};globalThis.history={{pushState(){{}},replaceState(){{}}}};
globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});
let questions,run;
globalThis.fetch=async p=>{{const u=new URL(String(p),'http://x/'),scoped=u.searchParams.has('rule_ids'),ids=u.searchParams.getAll('rule_ids');
  asked.push({{ids:scoped?ids:null,workspace:u.searchParams.get('workspace_id')}});
  if(u.searchParams.get('at')!==questions.at||u.searchParams.get('baseline_id')!==(run.draft?'b1':null))throw Error('Wrong day or baseline');
  const reply=structuredClone(questions);
  if(scoped)reply.rules=reply.rules.filter(r=>ids.includes(r.rule_id));
  if(scoped&&ids.join('+')!=='r1+r9')reply.fingerprint='0c0c0c0c0c0c9999'.repeat(4);
  if(run.drop)reply.rules.pop();
  if(run.extra)reply.rules.push({{...reply.rules[0],rule_id:'unexpected'}});
  if(run.change)Object.assign(reply.rules[0],run.change);
  return new Response(JSON.stringify({{...reply,...run.reply}}),{{status:200}});}};
const m=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
const g={{...await import({json.dumps((client_modules / 'generated.js').as_uri())}),...await import({json.dumps((client_modules / 'generated_tables.js').as_uri())})}};
const v=await import({json.dumps((client_modules / 'rule_view.js').as_uri())});
const pk=await import({json.dumps((client_modules / 'rules_pack.js').as_uri())});
const p=JSON.parse(process.argv[1]),cat=g.RULE_CATALOGUE_V2,base=cat.find(e=>e.id==='workload_limit'),[o1,o2]=cat.filter(e=>e.id!=='workload_limit');
const ctx={{me:{{display_name:'Rota lead',department:{{name:'Department'}}}},catalogues:{{categories:[{{id:'k1',name:'Senior',description:'Senior staff on the rota'}}],tags:[]}}}};
const names=m.namer(ctx),wrap=(e,rule)=>({{...e,rule,proposed:null,reach:{{}},people:0,overlaps:0}});
const e1=wrap(base,{{id:'r1',revision:3,definition:{{rule:{{lines:[p.line],settings:{{}}}}}}}});
// A proposal (no rule yet) and an ended rule the server leaves out: the view lists both, the pack counts them.
const all={{e1,e2:wrap(o1,null),e3:wrap(o2,{{id:'r9',definition:{{rule:{{lines:[]}}}}}})}};
const out=[];
for(run of p.runs){{
  const summary={{rule_id:'r1',catalogue_id:'workload_limit',question_group:'a',safety:false,level:'mandatory',revision:3,
    summary_sentence:'Seniors work at most 5 duties a week.',line_ids:['l1'],person_exception_ids:Array.from({{length:run.exceptions||0}},(_,i)=>'ex'+i)}};
  const count=run.many?g.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT+1:run.count;
  const entries=count?Array.from({{length:count}},(_,i)=>({{...e1,id:'c'+i,name:'Rule '+i,rule:{{...e1.rule,id:'m'+i}}}})):run.entries.map(k=>all[k]);
  const rules=count?entries.map(e=>({{...summary,rule_id:e.rule.id,catalogue_id:e.id}})).reverse():[summary];
  if(run.folded)rules.push({{...summary,rule_id:'folded',summary_short:'Folded rule',summary_sentence:'Separate obligation.',line_ids:['other']}});
  if(run.bound){{
    const bound=(policy_id,line_id,value)=>({{...p.line,id:'new-'+line_id,numbers:{{max:{{value,level:'mandatory'}}}},
      source_bindings:{{max:{{policy_id,line_id}}}}}});
    entries[0]={{...e1,rule:{{id:'merged',revision:1,definition:{{rule:{{lines:[bound('r1','l1',5),bound('folded','other',3)]}}}}}}}};
    rules.push({{...summary,rule_id:'unrelated'}});
  }}
  questions={{at:'2026-11-28',groups:[{{key:'a',letter:'A',label:'How many people',order:1}}],rules,conflicts:[],
    fingerprint:'a1b2c3d4e5f6a7b8'.repeat(4),person_exception_count:run.exceptions??0}};
  const source=run.draft?{{kind:'snapshot',workspace_id:'w1',baseline_id:'b1',captured_at:'2026-11-20'}}:null;
  const host=pk.rulesPackHost({{ctx,data:{{day:'2026-11-28',source}},names,byQuestion:questions,views:[],sourceLabel:run.draft?'Winter draft, as captured 20 Nov 2026':undefined,
    scope:()=>({{name:'Workload',filters:run.all?[]:['Search: senior'],all:!!run.all,entries,sortRules:!!count,
      compareLines:(_,a,b)=>m.specificFirst(a)-m.specificFirst(b)}})}});
  const print={{...pk.RULE_PRESETS.find(x=>x.id===run.preset).print,format:run.format||'text',view_id:null}};
  out.push(await host.paged.pages(print).catch(e=>({{error:e.message}})));}}
const words=m.lineWords(e1,p.line,names,Infinity,m.settingsOf(e1));
console.log(JSON.stringify({{out,asked,words,name:base.name,description:base.description||'',
  level:m.ruleLevels(e1,[p.line]).map(v.levelWords).join(' and '),reading:[v.levelWords('mandatory'),v.levelTip('mandatory')],
  whoWins:m.whoWins({{safety:false,mixed_safety:false}}),fp:pk.ruleSet('a1b2c3d4e5f6a7b8'),limit:g.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT}}));process.exit(0);"""
    payload = json.dumps({'line': _rank_line(), 'runs': runs})
    out = subprocess.run(['node', '--input-type=module', '-e', script, payload], capture_output=True, text=True,
                         encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_sign_off_pack_saves_the_views_rules_in_force_with_revisions_definitions_and_a_review(client_modules):
    got = _pack(client_modules, [{'entries': ['e1', 'e2', 'e3'], 'preset': 'builtin:rules-signoff'}])
    (pack,) = got['out']
    # Only the view's rules are asked for, sorted, so a scope always reads the same way.
    assert got['asked'] == [{'ids': ['r1', 'r9'], 'workspace': None}]
    assert got['fp'] == 'A1B2 C3D4 E5F6'
    assert pack['name'] == 'Rules 2026-11-28 Workload.txt'
    assert pack['summary'] == ('1 rule · Rules 2026-11-28 Workload.txt'
                               ' · 2 rules in this view are not in force and are left out')
    lines = pack['text'].split('\n')
    printed = lines.pop()
    assert re.fullmatch(r'Printed \d{1,2} \w{3,4} \d{4},? \d{2}:\d{2} by Rota lead', printed), printed
    kind = f"- {got['name']}" + (f": {got['description']}" if got['description'] else '')
    assert lines == [
        'Workload', 'Department · Rules on 28 Nov 2026 · Live rules', 'Filtered: Search: senior',
        '1 rule · Rule set A1B2 C3D4 E5F6', '',
        'A. How many people', '',
        f"{got['name']} · {got['level']} · rev 3", 'Seniors work at most 5 duties a week.', f"- {got['words']}", '',
        # Definitions come only from what the printed rules use: their strengths, how their lines combine, their
        # kinds and the records their lines name (people never).
        'Definitions', '',
        'Reading these rules', f"- {got['reading'][0]}: {got['reading'][1]}", f"- Lines of other rules: {got['whoWins']}", '',
        'Rule kinds', kind, '',
        'Terms', '- Rank · Senior: Senior staff on the rota', '',
        'Review', 'This record does not approve, change or activate any rule.',
        'Reviewer: ________________  Role: ________________', 'Date: ________________  Signature: ________________',
        'Decision: [ ] Agree  [ ] Agree with comments  [ ] Do not agree',
        'Comments: ________________________________', '________________________________',
        'Reviewed rule set A1B2 C3D4 E5F6 · 1 rule · Rules on 28 Nov 2026', '',
    ]


def test_the_same_scope_gives_the_same_rule_set_and_a_draft_is_named_not_in_force(client_modules):
    got = _pack(client_modules, [
        {'entries': ['e1', 'e3'], 'preset': 'builtin:rules'},
        # The same rules listed in another order (another sort) are the same rule set.
        {'entries': ['e3', 'e1'], 'preset': 'builtin:rules'},
        # A different scope is a different rule set.
        {'entries': ['e1'], 'preset': 'builtin:rules'},
        {'entries': ['e1'], 'preset': 'builtin:rules', 'draft': True},
    ])
    same, reordered, other, draft = got['out']
    assert got['asked'] == [{'ids': ['r1', 'r9'], 'workspace': None}, {'ids': ['r1', 'r9'], 'workspace': None},
                            {'ids': ['r1'], 'workspace': None}, {'ids': ['r1'], 'workspace': 'w1'}]
    sets = [next(x for x in p['text'].split('\n') if 'Rule set' in x) for p in (same, reordered, other)]
    assert sets == ['1 rule · Rule set A1B2 C3D4 E5F6'] * 2 + ['1 rule · Rule set 0C0C 0C0C 0C0C']
    # Standard leaves the review block out; Definitions stay.
    assert 'Review' not in same['text'].split('\n') and 'Definitions' in same['text'].split('\n')
    assert draft['name'] == 'Rules 2026-11-28 Workload (draft, not in force).txt'
    assert draft['text'].split('\n')[1] == ('Department · Rules on 28 Nov 2026 · '
                                            'Winter draft, as captured 20 Nov 2026 · not in force')


def test_an_unfiltered_view_sends_no_scope_and_a_view_over_the_servers_limit_says_so(client_modules):
    got = _pack(client_modules, [{'entries': ['e1', 'e2', 'e3'], 'preset': 'builtin:rules', 'all': True},
                                 {'many': True, 'preset': 'builtin:rules'}])
    whole, over = got['out']
    # Every rule in force: the whole read, with no rule ids in the query (a full list would make it long).
    assert got['asked'] == [{'ids': None, 'workspace': None}]
    lines = whole['text'].split('\n')
    assert lines[:4] == ['Workload', 'Department · Rules on 28 Nov 2026 · Live rules', '1 rule · Rule set A1B2 C3D4 E5F6', '']
    assert whole['summary'] == ('1 rule · Rules 2026-11-28 Workload.txt'
                                ' · 2 rules in this view are not in force and are left out')
    # The limit comes from the contracts, and a view over it asks for nothing.
    assert got['limit'] == s.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT
    assert over == {'error': f'This view lists more than {s.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT} rules. '
                             'Narrow it with Search or Filter to print it.'}


def test_the_pack_counts_approved_person_exceptions_in_plain_words_one_and_several(client_modules):
    got = _pack(client_modules, [{'entries': ['e1', 'e3'], 'preset': 'builtin:rules-signoff', 'exceptions': n}
                                 for n in (0, 1, 2)])

    def said(pack):
        lines = pack['text'].split('\n')
        return lines[3], next(x for x in lines if x.startswith('Reviewed rule set '))

    # Approved person exceptions in force on the day are part of the rule set the reviewer signs; none, no words.
    assert [said(pack) for pack in got['out']] == [
        ('1 rule · Rule set A1B2 C3D4 E5F6', 'Reviewed rule set A1B2 C3D4 E5F6 · 1 rule · Rules on 28 Nov 2026'),
        ('1 rule · 1 person exception · Rule set A1B2 C3D4 E5F6',
         'Reviewed rule set A1B2 C3D4 E5F6 · 1 rule · 1 person exception · Rules on 28 Nov 2026'),
        ('1 rule · 2 person exceptions · Rule set A1B2 C3D4 E5F6',
         'Reviewed rule set A1B2 C3D4 E5F6 · 1 rule · 2 person exceptions · Rules on 28 Nov 2026'),
    ]


def test_scoped_pack_at_the_get_limit_keeps_every_rule_in_the_chosen_order(client_modules):
    limit = s.DEPARTMENT_EXPLAINED_RULE_ID_LIMIT
    got = _pack(client_modules, [{'count': limit, 'preset': 'builtin:rules-signoff', 'draft': True},
                                 {'count': limit + 1, 'preset': 'builtin:rules-signoff', 'draft': True}])
    full, over = got['out']
    assert got['asked'] == [{'ids': sorted(f'm{i}' for i in range(limit)), 'workspace': 'w1'}]
    assert re.findall(r'^Rule (\d+) · .* · rev 3$', full['text'], re.M) == [str(i) for i in range(limit)]
    assert f'Reviewed rule set 0C0C 0C0C 0C0C · {limit} rules' in full['text']
    assert list(over) == ['error'] and f'more than {limit} rules' in over['error']


def test_folded_rule_uses_its_own_sentence_and_never_borrows_another_rules_lines(client_modules):
    got = _pack(client_modules, [{'entries': ['e1'], 'preset': 'builtin:rules', 'all': True, 'folded': True}])
    lines = got['out'][0]['text'].splitlines()
    at = lines.index('Folded rule · Mandatory · rev 3')
    assert lines[at + 1:at + 3] == ['Separate obligation.', '']
    assert lines.count(f"- {got['words']}") == 1


def test_scoped_converted_entry_keeps_both_bound_sources_and_only_their_own_lines(client_modules):
    got = _pack(client_modules, [{'entries': ['e1'], 'preset': 'builtin:rules', 'folded': True, 'bound': True}])
    assert got['asked'] == [{'ids': ['folded', 'merged', 'r1'], 'workspace': None}]
    pack, = got['out']
    assert 'left out' not in pack['summary']
    lines = pack['text'].splitlines()
    headings = [i for i, text in enumerate(lines) if text.endswith(' · rev 3')]
    first, second = headings
    assert lines[first + 1] == 'Seniors work at most 5 duties a week.'
    assert lines[second + 1] == 'Separate obligation.'
    assert [row for row in lines[:lines.index('Definitions')] if row.startswith('- ')] == [
        f"- {got['words']}", f"- {got['words'].replace('≤ 5', '≤ 3')}"]


def test_empty_or_inconsistent_scopes_produce_neither_paper_nor_text(client_modules):
    cases = [{'entries': []}, {'entries': ['e2']}, {'entries': ['e3']}, {'count': 2, 'drop': True}, {'extra': True},
             {'change': {'rule_id': 'other'}}, {'reply': {'conflicts': [{'rule_ids': ['outside']}]}},
             {'reply': {'at': '2026-11-29'}}, {'reply': {'fingerprint': 'a1b2c3d4e5f6'}},
             {'reply': {'person_exception_count': 1}}, {'change': {'person_exception_ids': ['changed']}},
             {'change': {'revision': 4}}, {'change': {'line_ids': []}}, {'change': {'catalogue_id': 'other'}}]
    runs = [{'preset': 'builtin:rules-signoff', 'entries': ['e1'], 'format': fmt, **case}
            for fmt in ('print', 'text') for case in cases]
    got = _pack(client_modules, runs)
    assert len(got['out']) == len(runs)
    assert all(list(result) == ['error'] and ('No rules' in result['error'] or 'Reload Rules' in result['error'])
               for result in got['out'])
    assert len(got['asked']) == len(runs) - 4
    assert all(request['ids'] for request in got['asked'])


_STRENGTH_SCRIPT = """globalThis.document={cookie:'',addEventListener(){}};globalThis.window=globalThis;const asked=[];
globalThis.addEventListener=()=>{};globalThis.location={hash:''};globalThis.history={pushState(){},replaceState(){}};
globalThis.matchMedia=()=>({matches:false,addEventListener(){}});
const p=JSON.parse(process.argv[1]);
const questions={at:'2026-11-28',groups:[{key:'a',letter:'A',label:'How many people',order:1}],
  rules:p.summaries.map(r=>({...r,person_exception_ids:[]})),conflicts:[],fingerprint:'a1b2c3d4e5f6a7b8'.repeat(4),person_exception_count:0};
globalThis.fetch=async u=>{const q=new URL(String(u),'http://x/');asked.push({ids:q.searchParams.has('rule_ids')?q.searchParams.getAll('rule_ids'):null,
  workspace:q.searchParams.get('workspace_id')});
  return new Response(JSON.stringify(questions),{status:200});};
const m=await import(__RC__),g=await import(__GEN__),v=await import(__VIEW__),pk=await import(__PACK__);
const ctx={me:{display_name:'Rota lead',department:{name:'Department'}},catalogues:{categories:[{id:'k1',name:'Senior',description:'Senior staff on the rota'}],tags:[]}};
const names=m.namer(ctx),cat=id=>g.RULE_CATALOGUE_V2.find(e=>e.id===id);
const entries=Object.fromEntries(p.rules.map(r=>[r.key,{...cat(r.catalogue_id),rule:{id:r.rule_id,revision:3,definition:{rule:{lines:r.lines,settings:{}}}},
  proposed:null,reach:{},people:0,overlaps:0,applied_strengths:r.applied}]));
const out=[];
for(const run of p.runs){
  const source=run.draft?{kind:'snapshot',workspace_id:'w1',baseline_id:'b1',captured_at:'2026-11-20'}:null;
  const host=pk.rulesPackHost({ctx,data:{day:'2026-11-28',source},names,byQuestion:questions,views:[],sourceLabel:run.draft?'Winter draft':undefined,
    scope:()=>({name:'Strengths',filters:['Search: strength'],all:false,entries:run.entries.map(k=>entries[k]),
      compareLines:(_,a,b)=>m.specificFirst(a)-m.specificFirst(b)})});
  out.push(await host.paged.pages({...pk.RULE_PRESETS.find(x=>x.id==='builtin:rules-signoff').print,format:'text',view_id:null}));}
const w=entries.workload,[broad,child]=w.rule.definition.rule.lines,one={...child,numbers:{max:{value:3,level:null}}};
const sorted=ls=>[...ls].sort((a,b)=>m.specificFirst(a)-m.specificFirst(b));
const said=cell=>m.numbersText(one,undefined,undefined,'',cell);
console.log(JSON.stringify({out,asked,names:Object.fromEntries(Object.entries(entries).map(([k,e])=>[k,e.name])),
  stored:m.ruleLevels(w,sorted([broad,child])).map(v.levelWords).join(' and '),
  words:{one:said({max:['high']}),varies:said({max:['mandatory','low']}),unresolved:said({max:null}),missing:said({}),
    own:m.numbersText({numbers:{max:{value:3,level:'low'}}},undefined,undefined,'',{max:['high']}),
    none:m.numbersText({numbers:{max:{value:null,level:null}}},undefined,undefined,'',{max:['high']}),
    inherited:m.numbersText({numbers:{}},{max:{value:5,level:'high',from:broad.id}},undefined,'',{}),
    inheritedBefore:m.numbersText({numbers:{}},{max:{value:5,level:'high',from:broad.id}})},
  live:{applied:m.ruleLevels(w,[broad,child],w.applied_strengths),stored:m.ruleLevels(w,[broad,child]),
    varies:m.ruleLevels(w,[one],{[one.id]:{max:['mandatory','low']}}),defining:m.ruleLevels(w,[one],{[one.id]:{max:['mandatory','low']}},true),
    unresolved:m.ruleLevels(w,[one],{[one.id]:{max:null}}),
    hiddenBlank:m.ruleLevels(w,[{...broad,numbers:{max:{value:5,level:'mandatory'}}},one],{[broad.id]:{max:['mandatory']},[one.id]:{max:['high']}},false,l=>l.id===one.id),
    visibleBlank:m.ruleLevels(w,[{...broad,numbers:{max:{value:5,level:'mandatory'}}},one],{[broad.id]:{max:['mandatory']},[one.id]:{max:['high']}},false,()=>false),
    hiddenExplicit:m.ruleLevels(w,[{...broad,numbers:{max:{value:5,level:'mandatory'}}},{...one,numbers:{max:{value:3,level:'low'}}}],{[broad.id]:{max:['mandatory']},[one.id]:{max:['low']}},false,l=>l.id===one.id),
    hiddenSafety:m.ruleLevels(entries.rest,[{...entries.rest.rule.definition.rule.lines[0],numbers:{min:{value:11,level:null}}}],{d1:{min:['mandatory']}},false,()=>true),
    hiddenDraft:m.ruleLevels(w,[{...broad,numbers:{max:{value:5,level:'high'}}},one],undefined,false,l=>l.id===one.id)},
  editor:{applied:v.levelWords(m.amountWords(w,one,undefined,{},{max:['high']}).level),unresolved:v.levelWords(m.amountWords(w,one,undefined,{},{max:null}).level),
    varies:v.levelWords(m.amountWords(w,one,undefined,{},{max:['mandatory','low']}).level),missing:v.levelWords(m.amountWords(w,one,undefined,{}).level)},
  packNote:v.UNRESOLVED_PACK_NOTE,
  tips:[v.levelWords(v.VARIES),v.levelTip(v.VARIES),v.levelWords(v.UNRESOLVED),v.levelTip(v.UNRESOLVED),v.levelTip(m.appliedLevel(['mandatory','low']))]}));process.exit(0);"""


def _strength_fixture():
    """Each donor and its narrower child share settings; the child keeps its own amount with a blank strength. The
    server's applied strengths resolve both to the donor's level; a historical advisory safety line carries its
    mandatory reason. Summary sentences avoid strength words so a heading can never borrow them."""
    rank = {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['k1']}]}
    period = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}

    def ln(line_id, numbers, who=None, **more):
        return {'id': line_id, 'who': who, 'where': None, 'numbers': numbers, 'weekdays': list(range(7)), 'settings': {}, **more}
    rules = [
        {'key': 'order', 'catalogue_id': 'allocation_order', 'rule_id': 'r1',
         'lines': [ln('a1', {'session_priority': {'value': 20, 'level': 'mandatory'}}),
                   ln('a2', {'session_priority': {'value': 10, 'level': None}}, rank)],
         'applied': {'a1': {'session_priority': ['mandatory']}, 'a2': {'session_priority': ['mandatory']}}},
        {'key': 'workload', 'catalogue_id': 'workload_limit', 'rule_id': 'r2',
         'lines': [ln('w1', {'max': {'value': 5, 'level': 'high'}}, **period),
                   ln('w2', {'max': {'value': 3, 'level': None}}, rank, **period)],
         'applied': {'w1': {'max': ['high']}, 'w2': {'max': ['high']}}},
        {'key': 'rest', 'catalogue_id': 'duty_spacing', 'rule_id': 'r3',
         'lines': [ln('d1', {'min': {'value': 11, 'level': 'medium'}}, mode='elapsed_rest',
                      mandatory_reasons={'min': 'Safety rules are always mandatory'})],
         'applied': {'d1': {'min': ['mandatory']}}},
    ]
    summaries = [
        {'rule_id': 'r1', 'catalogue_id': 'allocation_order', 'question_group': 'a', 'safety': False, 'level': 'medium',
         'revision': 3, 'summary_sentence': 'Order fixture sentence.', 'line_ids': ['a1', 'a2']},
        {'rule_id': 'r2', 'catalogue_id': 'workload_limit', 'question_group': 'a', 'safety': False, 'level': 'mandatory',
         'revision': 3, 'summary_sentence': 'Workload fixture sentence.', 'line_ids': ['w1', 'w2']},
        {'rule_id': 'r3', 'catalogue_id': 'duty_spacing', 'question_group': 'a', 'safety': True, 'level': 'mandatory',
         'revision': 3, 'summary_sentence': 'Rest fixture sentence.', 'line_ids': ['d1']},
    ]
    return rules, summaries


def _strength_pack(client_modules, runs, applied=None):
    """Saves the sign-off pack as TXT for each run ({entries in view order, draft: a captured source}) through a fresh
    host, and returns the shared words, live badges and editor strengths for the same entries. `applied`: rule key →
    the server's applied strengths in place of the fixture's."""
    rules, summaries = _strength_fixture()
    for rule in rules:
        rule['applied'] = (applied or {}).get(rule['key'], rule['applied'])
    script = _STRENGTH_SCRIPT
    for marker, module in (('__RC__', 'rule_catalogue.js'), ('__GEN__', 'generated_tables.js'), ('__VIEW__', 'rule_view.js'),
                           ('__PACK__', 'rules_pack.js')):
        script = script.replace(marker, json.dumps((client_modules / module).as_uri()))
    payload = json.dumps({'rules': rules, 'summaries': summaries, 'runs': runs})
    out = subprocess.run(['node', '--input-type=module', '-e', script, payload], capture_output=True, text=True,
                         encoding='utf-8', timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _strength_block(lines, rule, amount_text, expected):
    """A printed rule's block; its line with `amount_text` and its heading say `expected` and never the other strength."""
    start = next(i for i, text in enumerate(lines) if text.startswith(rule + ' · '))
    block = lines[start:lines.index('', start)]
    [narrow] = [text for text in block if text.startswith('- ') and amount_text in text]
    assert expected.casefold() in narrow.casefold(), narrow
    assert 'Inherited strength' not in narrow
    unexpected = 'Advisory' if expected == 'Mandatory' else 'Mandatory'
    assert unexpected.casefold() not in narrow.casefold(), narrow
    assert unexpected.casefold() not in block[0].casefold(), block[0]
    assert expected.casefold().split(' · ')[0] in block[0].casefold(), block[0]
    return block


def test_the_pack_prints_the_live_applied_strength_of_a_blank_strength_in_headings_lines_and_definitions(client_modules):
    got = _strength_pack(client_modules, [{'entries': ['order', 'workload', 'rest']},
                                          {'entries': ['rest', 'workload', 'order']}])
    first, reordered = got['out']
    name = got['names']
    for pack in (first, reordered):
        lines = pack['text'].split('\n')
        order = _strength_block(lines, name['order'], 'session priority 10', 'Mandatory')
        workload = _strength_block(lines, name['workload'], '≤ 3', 'Advisory · high')
        rest = _strength_block(lines, name['rest'], '≥ 11', 'Mandatory')
        assert order[0] == f"{name['order']} · Mandatory · rev 3"
        assert workload[0] == f"{name['workload']} · Advisory · high · rev 3"
        assert rest[0] == f"{name['rest']} · Mandatory · Safety · rev 3"
        # The server's sentence stays as it is.
        assert [order[1], workload[1], rest[1]] == ['Order fixture sentence.', 'Workload fixture sentence.', 'Rest fixture sentence.']
        # Definitions: only the strengths the printed lines use; the old fallback adds none.
        at = lines.index('Reading these rules')
        reading = lines[at + 1:lines.index('', at)]
        assert [x.split(':')[0] for x in reading if not x.startswith('- Lines of')] == ['- Mandatory', '- Advisory · high', '- Safety']
        # One fixed scope is one rule set, in the header and the review block, whatever the view's order.
        assert '3 rules · Rule set A1B2 C3D4 E5F6' in lines
        assert 'Reviewed rule set A1B2 C3D4 E5F6 · 3 rules · Rules on 28 Nov 2026' in lines
    assert got['asked'] == [{'ids': ['r1', 'r2', 'r3'], 'workspace': None}] * 2
    assert first['text'].split('\n')[:-1] == reordered['text'].split('\n')[:-1]


def test_a_captured_pack_keeps_its_stored_strengths(client_modules):
    got = _strength_pack(client_modules, [{'entries': ['order', 'workload', 'rest'], 'draft': True}])
    (pack,) = got['out']
    lines = pack['text'].split('\n')
    start = next(i for i, text in enumerate(lines) if text.startswith(got['names']['workload'] + ' · '))
    block = lines[start:lines.index('', start)]
    # A snapshot has no live read: its heading is the stored levels', and the blank child says no applied strength.
    assert block[0] == f"{got['names']['workload']} · {got['stored']} · rev 3"
    assert 'Mandatory' in got['stored']
    [narrow] = [text for text in block if text.startswith('- ') and '≤ 3' in text]
    assert 'Advisory · high' not in narrow
    assert got['asked'] == [{'ids': ['r1', 'r2', 'r3'], 'workspace': 'w1'}]


def test_applied_strength_words_for_one_several_unresolved_missing_and_none(client_modules):
    got = _strength_pack(client_modules, [])
    words, live, editor = got['words'], got['live'], got['editor']
    assert words['one'] == '≤ 3 · Advisory · high'
    # Several levels say the levels that apply after the words; null says it couldn't be read.
    assert words['varies'] == '≤ 3 · Strength varies · Mandatory, Advisory · low'
    assert words['unresolved'] == '≤ 3 · Strength couldn’t be read'
    # A number the server does not list reads as before; a level of its own and an explicit None are kept.
    assert words['missing'] == '≤ 3'
    assert words['own'] == '≤ 3 · Advisory · low'
    assert words['none'] == ''
    assert words['inherited'] == words['inheritedBefore'] == '≤ 5↰ · Advisory · high'
    # The live list's rule badges: the applied level, where the stored blank used to read as the fallback.
    assert live['applied'] == ['high']
    assert sorted(live['stored']) == ['advisory', 'mandatory']
    assert sorted(live['varies']) == ['advisory', 'mandatory']
    assert sorted(live['defining']) == ['advisory', 'mandatory', 'varies']
    assert live['unresolved'] == ['unresolved']
    # Rules-list parity: hideBlank skips only hidden blank-strength lines (never future/ended lines, explicit levels,
    # mandatory safety numbers, or drafts without a live applied_strengths map).
    assert live['hiddenBlank'] == ['mandatory']
    assert sorted(live['visibleBlank']) == ['advisory', 'mandatory']
    assert sorted(live['hiddenExplicit']) == ['advisory', 'mandatory']
    assert live['hiddenSafety'] == ['mandatory']
    assert sorted(live['hiddenDraft']) == ['advisory', 'mandatory']
    # The editor's sentence strength for a number of its own with Inherit chosen.
    assert editor == {'applied': 'Advisory · high', 'unresolved': 'Strength couldn’t be read',
                      'varies': 'Strength varies · Mandatory, Advisory · low', 'missing': 'Mandatory'}
    # The bare words (the Rules list's badge and Definitions) and their tooltips; a varying badge's tooltip names the levels.
    assert got['tips'][0] == 'Strength varies' and got['tips'][2] == 'Strength couldn’t be read'
    assert got['tips'][1] and got['tips'][3]
    assert 'duty, role or period facts' in got['tips'][3] and 'each duty is still checked' in got['tips'][3]
    assert got['tips'][4] == f"{got['tips'][1]}: Mandatory, Advisory · low"
    assert got['packNote'] == UNREAD


UNREAD = ('Some strengths couldn’t be read here because they depend on duty, role or period facts outside this pack. '
          'Each duty is still checked at the strength that applies to it; check those lines on a rota before signing.')


def test_a_pack_line_that_varies_says_its_levels_and_one_that_couldnt_be_read_asks_for_a_reload(client_modules):
    applied = {'order': {'a1': {'session_priority': ['mandatory']}, 'a2': {'session_priority': None}},
               'workload': {'w1': {'max': ['high']}, 'w2': {'max': ['mandatory', 'high']}}}
    got = _strength_pack(client_modules, [{'entries': ['order', 'workload', 'rest']}], applied)
    lines = got['out'][0]['text'].split('\n')
    name = got['names']
    # One line above the rules, after the rule set; never asks for a reload that cannot supply missing duty/role facts.
    assert 'reload' not in UNREAD.casefold()
    at = lines.index(UNREAD)
    assert lines[at - 2:at + 2] == ['3 rules · Rule set A1B2 C3D4 E5F6', '', UNREAD, '']
    assert at < lines.index('A. How many people')

    def line(rule, amount):
        start = next(i for i, text in enumerate(lines) if text.startswith(rule + ' · '))
        return next(x for x in lines[start:lines.index('', start)] if x.startswith('- ') and amount in x)
    assert 'Strength varies · Mandatory, Advisory · high' in line(name['workload'], '≤ 3')
    assert 'Strength couldn’t be read' in line(name['order'], 'session priority 10')
    reading = lines[lines.index('Reading these rules') + 1:lines.index('', lines.index('Reading these rules'))]
    assert {'- Strength varies', '- Strength couldn’t be read'} <= {x.split(':')[0] for x in reading}
    # A pack whose strengths were all read has no such line.
    assert UNREAD not in _strength_pack(client_modules, [{'entries': ['order', 'workload', 'rest']}])['out'][0]['text']
