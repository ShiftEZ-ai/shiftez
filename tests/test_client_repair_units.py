"""Cause cards from the real compiled findings.ts in Node: counted in the sessions and people they name, and two cause
groups over the same repair tasks shown as one card with both rules. (What is left on a rota is the server's Fix list.)"""
import json
import subprocess


def run(client_modules, body, data):
    script = (f"const m=await import({json.dumps((client_modules/'findings.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


GROUP = {'code': 'unfilled', 'severity': 'error', 'person_ids': [], 'fix_hints': []}


def test_two_rules_on_the_same_open_sessions_are_one_group_and_other_groups_stay(client_modules):
    groups = [{**GROUP, 'key': 'base', 'count': 2, 'finding_keys': ['b1', 'b2'], 'rule_ids': []},
              {**GROUP, 'key': 'kind', 'count': 2, 'finding_keys': ['k1', 'k2'], 'rule_ids': ['r-kind']},
              {**GROUP, 'key': 'quota', 'count': 1, 'finding_keys': ['q1'], 'rule_ids': ['r-week'], 'code': 'partial_window'}]
    tasks = [{'key': 't1', 'shift_ids': ['s1'], 'finding_keys': ['b1', 'k1'], 'observation_ids': []},
             {'key': 't2', 'shift_ids': ['s2'], 'finding_keys': ['b2', 'k2'], 'observation_ids': []},
             {'key': 't3', 'shift_ids': [], 'finding_keys': ['q1'], 'observation_ids': []}]
    got = run(client_modules, "console.log(JSON.stringify(m.mergeCauseGroups(i.g,i.t)));", {'g': groups, 't': tasks})
    assert [g['key'] for g in got] == ['base', 'quota']
    assert got[0]['finding_keys'] == ['b1', 'b2', 'k1', 'k2'] and got[0]['rule_ids'] == ['r-kind']
    # Same cause, other tasks (another session set): not merged. Without tasks: as given.
    other = [{**GROUP, 'key': 'a', 'count': 1, 'finding_keys': ['b1'], 'rule_ids': []},
             {**GROUP, 'key': 'b', 'count': 1, 'finding_keys': ['k2'], 'rule_ids': ['r-kind']}]
    assert [g['key'] for g in run(client_modules, "console.log(JSON.stringify(m.mergeCauseGroups(i.g,i.t)));",
                                  {'g': other, 't': tasks})] == ['a', 'b']
    assert run(client_modules, "console.log(JSON.stringify(m.mergeCauseGroups(i.g,[]).length));", {'g': groups, 't': []}) == 3


def test_a_cause_card_counts_sessions_and_people_never_breaches(client_modules):
    got = run(client_modules, "console.log(JSON.stringify(i.map(m.affected)));", [
        [{'shift_id': 's1'}, {'shift_id': 's1'}, {'shift_id': 's2'}],
        [{'person_id': 'p1', 'start': 'w1'}, {'person_id': 'p1', 'start': 'w2'}, {'person_id': 'p2', 'start': 'w1'}],
        [{'shift_id': 's1', 'person_id': 'p1'}],
        [{'code': 'X'}, {'code': 'Y'}]])
    assert got == ['2 sessions', '2 people', '1 session · 1 person', '2 problems']


def test_overlapping_causes_keep_all_references_and_count_unique_findings(client_modules):
    groups = [{**GROUP, 'key': 'first', 'count': 2, 'finding_keys': ['a', 'b'], 'rule_ids': ['r1']},
              {**GROUP, 'key': 'second', 'count': 2, 'finding_keys': ['a', 'c'], 'rule_ids': ['r2']},
              {**GROUP, 'key': 'no-pool', 'count': 1, 'finding_keys': ['a'], 'rule_ids': ['r1'],
               'code': 'no_eligible_people'}]
    tasks = [{'key': 't1', 'shift_ids': ['s1'], 'finding_keys': ['a', 'b', 'c'], 'observation_ids': []}]
    got = run(client_modules, 'console.log(JSON.stringify(m.mergeCauseGroups(i.g,i.t)));', {'g': groups, 't': tasks})
    assert [g['key'] for g in got] == ['first', 'no-pool']
    assert got[0]['count'] == 3 and set(got[0]['finding_keys']) == {'a', 'b', 'c'}
    assert got[1]['finding_keys'] == ['a']  # A second genuine cause for a shared parent remains actionable.


def test_run_cards_and_summary_links_distinguish_parallel_transfers(client_modules):
    from packages.domain.rota_summary import issue_key, requirement_references

    common = {'code': 'HANDOVER_OVERLAP', 'rule_id': 'r', 'severity': 'error', 'shift_id': 's',
              'start': '2026-10-04T11:30:00+02:00', 'person_id': None}
    findings = [{**common, 'detail': {'transfer_id': key}} for key in ('a', 'b')]
    findings.append({**common, 'code': 'COVERAGE_GAP'})
    findings.append({**common, 'code': 'CATALOGUE_VALIDITY_CHANGED',
                     'detail': {'catalogue': 'services', 'record_id': 'clinic'}})
    keys, cards = run(client_modules, 'console.log(JSON.stringify([i.map(m.issueKey),i.map(m.runIssueKey)]));', findings)
    refs, _, _ = requirement_references(findings, [keys[0]])
    assert keys == [issue_key(f) for f in findings] == [r['key'] for r in refs]
    assert [r['accepted'] for r in refs] == [True, False, False, False]
    assert cards[:2] == keys[:2] and cards[0] != cards[1]
    assert cards[2:] == ['s|null', 's|null']
    assert keys[2] == 'COVERAGE_GAP|r|s||2026-10-04T11:30:00+02:00'
    assert keys[3].endswith('|services|clinic')


def fix_page(client_modules, body, data):
    """fix_list.ts drawn for real over a small DOM; `i` is `data`."""
    from .test_client_fix_gate_check import GATE_DOM
    modules = {name: json.dumps((client_modules / f'{file}.js').as_uri())
               for name, file in (('f', 'fix_list'), ('t', 'table_view'))}
    script = (GATE_DOM + 'const disk=globalThis.localStorage={getItem:k=>disk[k]??null,setItem(k,v){disk[k]=String(v);},'
              'removeItem(k){delete disk[k];}};'
              "for(const k of ['placeholder','value'])Object.defineProperty(N.prototype,k,"
              "{configurable:true,get(){return this.attrs[k]||'';},set(v){this.attrs[k]=String(v);}});"
              + ''.join(f'const {name}=await import({uri});' for name, uri in modules.items())
              + "const i=JSON.parse(process.argv[1]),ids=n=>n.querySelectorAll('li').filter(x=>x.attrs['data-cause']&&!x.hidden)"
              ".map(x=>x.attrs['data-cause']);"
              "const tail=n=>{const x=n.querySelectorAll('.fix-tail').find(y=>!y.hidden);return x?x.children.filter(k=>!k.hidden)"
              ".map(k=>k.textContent):null;};"
              "const press=(n,words)=>n.querySelectorAll('button').find(b=>!b.hidden&&b.textContent===words).click();"
              + body + 'process.exit(0);')
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def causes(count, level='must', **extra):
    return [{'id': f'{level}-{n}', 'level': level, 'checks': 1, 'sentence': f'Synthetic cause {n}', 'detail_line': '',
             'shift_ids': [], 'person_ids': [], 'who': [], 'evidence': [], 'rule_lines': [], 'fixes': [], 'finding_keys': [],
             'action': {'kind': 'open_line', 'scope': {}}, 'safety': False, 'new': n % 40 == 39, **extra}
            for n in range(count)]


def test_a_long_level_opens_on_a_page_and_says_what_is_left(client_modules):
    rows = causes(120)
    got = fix_page(client_modules, """
      const n=f.fixLevel('must',i,{}),out={first:ids(n),tail:tail(n)};
      press(n,'Show 50 more');out.second=ids(n);out.left=tail(n);
      press(n,'Show all 120');out.all=ids(n);out.done=tail(n);
      // The cause in focus keeps its row, in its place, wherever it ranks.
      const focus=f.fixLevel('must',i,{focused:()=>'must-90'});out.focus=ids(focus);out.focusTail=tail(focus);
      press(focus,'Show all 120');out.focusAll=ids(focus);
      out.short=tail(f.fixLevel('must',i.slice(0,50),{}));
      console.log(JSON.stringify(out));""", rows)
    order = [c['id'] for c in rows]
    assert got['first'] == order[:50] and got['tail'] == ['70 more', 'Show 50 more', 'Show all 120']
    assert got['second'] == order[:100] and got['left'] == ['20 more', 'Show all 120']
    assert got['all'] == order and got['done'] is None
    assert got['focus'] == [*order[:50], 'must-90'] and got['focusTail'][0] == '69 more'
    assert got['focusAll'] == order  # nothing twice, nothing moved
    assert got['short'] is None


def test_groups_page_together_and_a_heading_waits_for_its_first_row(client_modules):
    rows = causes(40, group={'key': 'plan_duties', 'label': 'Plan'}) + [
        {**c, 'id': 'later-' + c['id'], 'group': {'key': 'review_rule', 'label': 'Review'}} for c in causes(30)]
    got = fix_page(client_modules, """
      const n=f.fixLevel('could',i.slice(0,40).concat(i.slice(40)),{}),heads=()=>n.querySelectorAll('.fix-group').filter(x=>!x.hidden).map(x=>x.textContent);
      const few=f.fixLevel('could',[...Array(60).keys()].map(k=>({...i[0],id:'a'+k})).concat(i.slice(40)),{});
      const fewHeads=()=>few.querySelectorAll('.fix-group').filter(x=>!x.hidden).map(x=>x.textContent),before=fewHeads();
      press(few,'Show all 90');
      console.log(JSON.stringify({rows:ids(n).length,heads:heads(),before,after:fewHeads()}));""", rows)
    assert (got['rows'], got['heads']) == (50, ['Plan', 'Review'])
    assert got['before'] == ['Plan'] and got['after'] == ['Plan', 'Review']


def test_reconciliation_words_use_the_servers_counts_and_go_with_an_edit(client_modules):
    page = {'total': 120, 'unique_finding_key_count': 328, 'raw_finding_count': 340, 'merged_finding_count': 12}
    single = {'total': 1, 'unique_finding_key_count': 1, 'raw_finding_count': 1, 'merged_finding_count': 0}
    held = {'causes': causes(2), 'summary': {'must': 2, 'could': 0}, 'pagination': page}
    got = fix_page(client_modules, """
      const same={cleared:[],new:[],changed:[],causes:[]};
      console.log(JSON.stringify({many:f.reconcileWords(i.page),narrowed:f.reconcileWords(i.page,true),one:f.reconcileWords(i.single),
        none:[f.reconcileWords(null),f.reconcileWords({...i.page,total:0})],
        kept:f.applyFixDelta(i.held,same).pagination,gone:f.applyFixDelta(i.held,{...same,cleared:['must-0']}).pagination}));""",
                   {'page': page, 'single': single, 'held': held})
    assert got['many'] == '120 causes from 328 unique checks · 12 repeats merged'
    assert got['narrowed'] == 'Whole rota: ' + got['many']
    assert got['one'] == '1 cause from 1 unique check' and got['none'] == ['', '']
    assert got['kept'] == page and got['gone'] is None


def test_filter_sort_and_rows_shown_survive_a_redraw_and_a_reload(client_modules):
    rows = causes(120)
    page = {'total': 120, 'unique_finding_key_count': 120, 'raw_finding_count': 120, 'merged_finding_count': 0}
    held = {'workspace_id': 'w', 'revision': 1, 'fingerprint': 'x', 'causes': rows, 'pagination': page,
            'summary': {'must': 120, 'could': 0, 'places_total': 0, 'places_filled': 0}}
    got = fix_page(client_modules, """
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      t.setTableAccount('person','department');
      const open=async rota=>{const target=document.createElement('div');body.append(target);
        const h={checks(){},step:'submit',read:async()=>structuredClone(i),personFacts:id=>({category_ids:[id]}),
          fields:[{key:'category_ids',label:'Rank',choices:[{value:'odd',label:'Odd'}]}]};
        await f.fixListPage(target,rota,h);await settle();return {target,h};};
      const out={},a=await open('w');out.plain=ids(a.target);out.said=a.target.querySelector('.fix-reconcile').textContent;
      press(a.target,'Show 50 more');a.h.redraw();out.redrawn=ids(a.target).length;
      // What the Filter and Sort controls set, as the page keeps it.
      const kept=t.keptPageState('fix-list');out.workspace=kept.workspace;
      t.keepPageState('fix-list',{...kept,view:{...kept.view,filters:{category_ids:['odd']},sort:['new','desc']}});
      const b=await open('w');press(b.target,'Show all 60');out.reloaded=ids(b.target);out.view=t.keptPageState('fix-list').view;
      b.h.redraw();out.again=ids(b.target);
      out.other=ids((await open('other')).target);  // another rota starts plain
      t.setTableAccount('someone','department');out.account=t.keptPageState('fix-list');
      t.setTableAccount('person','department');t.clearTableViews();out.signedOut=t.keptPageState('fix-list');
      console.log(JSON.stringify(out));""",
                   {**held, 'causes': [{**c, 'person_ids': ['odd' if n % 2 else 'even']} for n, c in enumerate(rows)]})
    order = [c['id'] for c in rows]
    odd = [c for n, c in enumerate(rows) if n % 2]
    wanted = [c['id'] for c in sorted(odd, key=lambda c: not c['new'])]
    assert got['plain'] == order[:50] and got['said'] == '120 causes from 120 unique checks'
    assert got['redrawn'] == 100 and got['workspace'] == 'w'
    assert got['reloaded'] == wanted == got['again'] and got['view']['sort'] == ['new', 'desc']
    assert got['other'] == order[:50]
    assert got['account'] is None and got['signedOut'] is None
