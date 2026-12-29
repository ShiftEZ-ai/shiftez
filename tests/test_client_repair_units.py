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


def test_the_panel_and_the_picker_say_the_same_reasons(client_modules):
    """The check's one eligibility finding says each cause; an absence and a double booking have one sentence."""
    panel = [{'code': 'NOT_ELIGIBLE', 'message': 'technical', 'detail': {'qualification_failures': ['RANK_NOT_ALLOWED', 'PROGRAMME_MISSING']}},
             {'code': 'UNAVAILABLE', 'message': 'technical'}, {'code': 'TIME_OVERLAP', 'message': 'technical'},
             {'code': 'MIN_REST', 'message': 'Rest 11 h'}]
    panel = [{**finding, 'severity': 'error'} for finding in panel]
    picker = [{'code': code, 'message': 'Rest 11 h' if code == 'MIN_REST' else 'technical'}
              for code in ('RANK_NOT_ALLOWED', 'PROGRAMME_MISSING', 'UNAVAILABLE', 'TIME_OVERLAP', 'MIN_REST')]
    said, offered = run(client_modules, "console.log(JSON.stringify([m.plainFindings({findings:i[0]}).findings.map(m.findingMessage),i[1].map(m.sayFinding)]));", [panel, picker])
    assert ' · '.join(said).split(' · ') == offered == [
        "This person's rank is not allowed for this duty", 'Not in a programme this duty is for',
        'Recorded leave or unavailability at this time.', 'Already working another duty at this time', 'Rest 11 h']


def test_a_check_keeps_the_fact_its_own_words_name(client_modules):
    """The list of people says it shortly; the panel and a refused change say which supervisor or limit is missing."""
    limit = {'code': 'SUPERVISION_PAIRING', 'message': 'Name a supervisor to verify supervisor-specific limits'}
    assert run(client_modules, "console.log(JSON.stringify([m.findingMessage(i),m.sayFinding(i)]));", limit) == [
        limit['message'], 'This session has no named, qualified supervisor.']
    away = {'code': 'UNAVAILABLE', 'message': 'Staff One away'}  # leave recorded after the last check, in the app's own words
    assert run(client_modules, "console.log(JSON.stringify(m.findingMessage(i)));", away) == 'Staff One away'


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
               for name, file in (('api', 'api'), ('d', 'dom'), ('f', 'fix_list'), ('t', 'table_view'))}
    script = ("import fs from 'node:fs';" + GATE_DOM
              + 'globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};'
              + 'const disk=globalThis.localStorage={getItem:k=>disk[k]??null,setItem(k,v){disk[k]=String(v);},'
              'removeItem(k){delete disk[k];}};'
              "for(const k of ['placeholder','value'])Object.defineProperty(N.prototype,k,"
              "{configurable:true,get(){return this.attrs[k]||'';},set(v){this.attrs[k]=String(v);}});"
              "N.prototype.scrollTop=0;"
              "let focusScrolls=0;"
              "N.prototype.focus=function(opts){document.activeElement=this;if(!opts?.preventScroll){focusScrolls++;}};"
              "N.prototype.blur=function(){if(document.activeElement===this)document.activeElement=document.body;};"
              "window.scrollTo=function(o){window.scrollY=typeof o==='number'?o:(o?.top??0);};"
              + ''.join(f'const {name}=await import({uri});' for name, uri in modules.items())
              + "const i=JSON.parse(fs.readFileSync(0,'utf8')),ids=n=>n.querySelectorAll('li').filter(x=>x.attrs['data-cause']&&!x.hidden)"
              ".map(x=>x.attrs['data-cause']);"
              "const tail=n=>{const x=n.querySelectorAll('.fix-tail').find(y=>!y.hidden);return x?x.children.filter(k=>!k.hidden)"
              ".map(k=>k.textContent):null;};"
              "const findBtn=(n,words)=>n.querySelectorAll('button').find(b=>!b.closest('[hidden]')&&b.textContent===words);"
              "const clickBtn=(b,detail=0)=>{b.focus({preventScroll:true});const ev=new Event('click');ev.detail=detail;b.dispatchEvent(ev);};"
              "const press=(n,words,detail=0)=>clickBtn(findBtn(n,words),detail);"
              + body + 'process.exit(0);')
    out = subprocess.run(['node', '--input-type=module', '-e', script], input=json.dumps(data),
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def causes(count, level='must', **extra):
    return [{'id': f'{level}-{n}', 'level': level, 'checks': 1, 'sentence': f'Synthetic cause {n}', 'detail_line': '',
             'shift_ids': [], 'person_ids': [], 'who': [], 'evidence': [], 'rule_lines': [], 'fixes': [], 'finding_keys': [],
             'action': {'kind': 'open_line', 'scope': {}}, 'safety': False, 'new': n % 40 == 39, **extra}
            for n in range(count)]


def test_a_long_level_opens_on_a_page_and_says_what_is_left(client_modules):
    rows = causes(500)
    got = fix_page(client_modules, """
      const out={sizes:{}};
      for(const size of [0,1,50,51,100,500]){
        const slice=i.slice(0,size),n=f.fixLevel('must',slice,{});
        const first=ids(n),firstTail=tail(n);
        let afterMore=null,afterMoreTail=null;
        if(findBtn(n,'Show 50 more')){press(n,'Show 50 more',0);afterMore=ids(n);afterMoreTail=tail(n);}
        if(findBtn(n,`Show all ${size}`))press(n,`Show all ${size}`,0);
        out.sizes[size]={firstCount:first.length,firstTail,afterMoreCount:afterMore?.length??null,afterMoreTail,
          allCount:ids(n).length,unique:new Set(ids(n)).size,doneTail:tail(n),exactOrder:JSON.stringify(ids(n))===JSON.stringify(slice.map(c=>c.id))};
      }
      // 120 rows: step through Show 50 more, then Show all 120, and keep focused row in place.
      const sub=i.slice(0,120),n=f.fixLevel('must',sub,{});
      out.first=ids(n);out.tail=tail(n);
      press(n,'Show 50 more',0);out.second=ids(n);out.left=tail(n);
      press(n,'Show all 120',0);out.all=ids(n);out.done=tail(n);
      const focus=f.fixLevel('must',sub,{focused:()=>'must-90'});out.focus=ids(focus);out.focusTail=tail(focus);
      press(focus,'Show all 120',0);out.focusAll=ids(focus);
      console.log(JSON.stringify(out));""", rows)
    for size in (0, 1, 50, 51, 100, 500):
        s = got['sizes'][str(size)]
        assert s['firstCount'] == min(size, 50)
        assert s['allCount'] == s['unique'] == size and s['exactOrder'] is True and s['doneTail'] is None
    assert got['sizes']['0']['firstTail'] is None
    assert got['sizes']['1']['firstTail'] is None
    assert got['sizes']['50']['firstTail'] is None
    assert got['sizes']['51']['firstTail'] == ['50 of 51', 'Show all 51']
    assert got['sizes']['100']['firstTail'] == ['50 of 100', 'Show all 100']
    assert got['sizes']['500']['firstTail'] == ['50 of 500', 'Show 50 more', 'Show all 500']
    assert got['sizes']['500']['afterMoreCount'] == 100
    assert got['sizes']['500']['afterMoreTail'] == ['100 of 500', 'Show 50 more', 'Show all 500']
    order = [c['id'] for c in rows[:120]]
    assert got['first'] == order[:50] and got['tail'] == ['50 of 120', 'Show 50 more', 'Show all 120']
    assert got['second'] == order[:100] and got['left'] == ['100 of 120', 'Show all 120']
    assert got['all'] == order and got['done'] is None
    assert got['focus'] == [*order[:50], 'must-90'] and got['focusTail'][0] == '51 of 120'
    assert got['focusAll'] == order  # nothing twice, nothing moved


def test_groups_and_evidence_tables_page_without_silent_truncation_and_keep_merged_counts(client_modules):
    rows = causes(40, group={'key': 'plan_duties', 'label': 'Plan'}) + [
        {**c, 'id': 'later-' + c['id'], 'group': {'key': 'review_rule', 'label': 'Review'}} for c in causes(30)]
    ev_rows = [{'person_name': f'Clinician {n}', 'rule_name': 'Minimum cover', 'detail': {'required': 2, 'scheduled': 1},
                'explanation': f'Reason {n % 5}'} for n in range(60)] + [
        {'person_name': 'Clinician 0', 'rule_name': 'Minimum cover', 'detail': {'required': 2, 'scheduled': 1}}]
    ev_cause = causes(1, evidence=ev_rows)[0]
    got = fix_page(client_modules, """
      const n=f.fixLevel('could',i.rows,{}),heads=()=>n.querySelectorAll('.fix-group').filter(x=>!x.hidden).map(x=>x.textContent);
      const few=f.fixLevel('could',[...Array(60).keys()].map(k=>({...i.rows[0],id:'a'+k})).concat(i.rows.slice(40)),{});
      const fewHeads=()=>few.querySelectorAll('.fix-group').filter(x=>!x.hidden).map(x=>x.textContent),before=fewHeads();
      press(few,'Show all 90',0);
      // Evidence table: 60 distinct rows + 1 merged duplicate ('×2'), opens on 50, Show all 60 reveals all 60 & focuses row 50.
      const li=f.fixRow(i.evCause,{});
      press(li,'Show evidence',0);
      const said=()=>li.querySelectorAll('p').map(p=>p.textContent).filter(t=>t.startsWith('Reason')),saidFirst=said();
      press(li,'Show all 5 explanations',0);const saidAll=said();const saidAt=document.activeElement.textContent;
      const tbody=li.querySelector('tbody'),evBefore=tbody.children.length,evTailBefore=tail(li);
      const firstRowText=tbody.children[0].textContent;
      press(li,'Show all 60',0);
      const evAfter=tbody.children.length,evTailAfter=tail(li),focusedTag=document.activeElement.tagName,
        focusedText=document.activeElement.textContent,focusedTab=document.activeElement.getAttribute('tabindex');
      console.log(JSON.stringify({rows:ids(n).length,heads:heads(),before,after:fewHeads(),saidFirst,saidAll,saidAt,
        evBefore,evTailBefore,firstRowText,evAfter,evTailAfter,focusedTag,focusedText,focusedTab}));""",
                   {'rows': rows, 'evCause': ev_cause})
    assert (got['rows'], got['heads']) == (50, ['Plan', 'Review'])
    assert got['before'] == ['Plan'] and got['after'] == ['Plan', 'Review']
    assert got['evBefore'] == 50 and got['evTailBefore'] == ['50 of 60', 'Show all 60']
    assert '×2' in got['firstRowText']
    assert got['saidFirst'] == ['Reason 0', 'Reason 1', 'Reason 2'] and got['saidAll'] == [f'Reason {n}' for n in range(5)]
    assert got['saidAt'] == 'Reason 3'
    assert got['evAfter'] == 60 and got['evTailAfter'] is None
    assert got['focusedTag'] == 'TR' and 'Clinician 50' in got['focusedText'] and got['focusedTab'] == '-1'


def test_show_more_and_show_all_move_keyboard_focus_without_mouse_scroll_jump(client_modules):
    rows = causes(500)
    got = fix_page(client_modules, """
      const scroller=document.createElement('div');scroller.className='planner-main';body.append(scroller);
      const activeCause=()=>document.activeElement?.closest?.('[data-cause]')?.attrs?.['data-cause']??null;
      // 1a. Keyboard activation (detail=0) on actionable rows: focus lands on the first focusable control inside row 50 / row 100.
      const kbAct=f.fixLevel('must',i,{act(){}});scroller.append(kbAct);
      press(kbAct,'Show 50 more',0);
      const kbActMore={id:activeCause(),tag:document.activeElement.tagName,hidden:!!document.activeElement.closest('[hidden]')};
      press(kbAct,'Show all 500',0);
      const kbActAll={id:activeCause(),tag:document.activeElement.tagName,hidden:!!document.activeElement.closest('[hidden]'),tailHidden:tail(kbAct)===null};

      // 1b. Keyboard activation on control-less read-only rows: falls back to <li tabindex="-1"> on row 50 / row 100.
      const kb=f.fixLevel('must',i,{});scroller.append(kb);
      press(kb,'Show 50 more',0);
      const kbMore={id:activeCause(),tag:document.activeElement.tagName,tab:document.activeElement.getAttribute('tabindex'),
        hidden:!!document.activeElement.hidden};
      press(kb,'Show all 500',0);
      const kbAll={id:activeCause(),tag:document.activeElement.tagName,tab:document.activeElement.getAttribute('tabindex'),
        hidden:!!document.activeElement.hidden,tailHidden:tail(kb)===null};

      // 2. Keyboard on 120 rows where Show 50 more itself hides (100 of 120 leaves 20 <= 50): focus still lands on row 50.
      const kb120=f.fixLevel('must',i.slice(0,120),{act(){}});scroller.append(kb120);
      press(kb120,'Show 50 more',0);
      const kb120More={id:activeCause(),tag:document.activeElement.tagName,hidden:!!document.activeElement.closest('[hidden]')};

      // 3. Mouse/pointer clicks (detail=1): zero focus-induced scroll jump, scrollTop/scrollY preserved, hidden button blurred.
      const mouse=f.fixLevel('must',i,{act(){}});scroller.append(mouse);
      scroller.scrollTop=420;window.scrollY=180;focusScrolls=0;
      press(mouse,'Show 50 more',1);
      const mMore={activeCause:activeCause(),scrollTop:scroller.scrollTop,
        scrollY:window.scrollY,focusScrolls,count:ids(mouse).length};
      press(mouse,'Show all 500',1);
      const mAll={activeTag:document.activeElement.tagName,activeHidden:!!document.activeElement.hidden,
        activeCause:activeCause(),scrollTop:scroller.scrollTop,
        scrollY:window.scrollY,focusScrolls,count:ids(mouse).length};
      console.log(JSON.stringify({kbActMore,kbActAll,kbMore,kbAll,kb120More,mMore,mAll}));""", rows)
    assert got['kbActMore'] == {'id': 'must-50', 'tag': 'BUTTON', 'hidden': False}
    assert got['kbActAll'] == {'id': 'must-100', 'tag': 'BUTTON', 'hidden': False, 'tailHidden': True}
    assert got['kbMore'] == {'id': 'must-50', 'tag': 'LI', 'tab': '-1', 'hidden': False}
    assert got['kbAll'] == {'id': 'must-100', 'tag': 'LI', 'tab': '-1', 'hidden': False, 'tailHidden': True}
    assert got['kb120More'] == {'id': 'must-50', 'tag': 'BUTTON', 'hidden': False}
    assert got['mMore'] == {'activeCause': None, 'scrollTop': 420, 'scrollY': 180, 'focusScrolls': 0, 'count': 100}
    assert got['mAll'] == {'activeTag': 'BODY', 'activeHidden': False, 'activeCause': None,
                           'scrollTop': 420, 'scrollY': 180, 'focusScrolls': 0, 'count': 500}


def test_older_problems_stand_under_their_own_heading_after_what_the_change_does(client_modules):
    """An older safety problem never stands above, or lends its heading to, a problem of the change itself (#4952)."""
    older = {**causes(1)[0], 'id': 'older', 'safety': True, 'already_published': True}
    left = {**causes(1)[0], 'id': 'left', 'from_absence': True}
    ordinary, planned = causes(2)
    planned = {**planned, 'group': {'key': 'plan_duties', 'label': 'Plan'}}
    got = fix_page(client_modules, """
      const heads=n=>n.querySelectorAll('.fix-group').filter(x=>!x.hidden).map(x=>x.textContent);
      const mixed=f.fixLevel('must',i.mixed,{}),alone=f.fixLevel('could',i.alone,{}),left=f.fixLevel('could',i.left,{}),none=f.fixLevel('must',i.none,{}),named=f.fixLevel('could',i.passing,{},{heading:'Does not stop this change'});
      console.log(JSON.stringify({said:[named.querySelector('.fix-mark').getAttribute('aria-label'),named.querySelector('.fix-level .badge').textContent],mixed:[ids(mixed),heads(mixed)],alone:[ids(alone),heads(alone)],left:[ids(left),heads(left)],none:[ids(none),heads(none)]}));""",
                   {'mixed': [older, ordinary, planned], 'alone': [older], 'left': [older, left], 'none': [ordinary], 'passing': [{**older, 'level': 'could'}]})
    heading = 'Already in the published rota'
    assert got['left'] == [['older', 'left'], [heading, 'From the absence, in the same person’s other duties']]
    assert got['mixed'] == [[ordinary['id'], 'older', planned['id']], [heading, 'Plan']]
    # Its mark does not call a broken mandatory rule something that could improve, and the count stands alone.
    assert got['said'] == ['Must fix, but does not stop this change', '1']
    assert got['alone'] == [['older'], [heading]] and got['none'] == [[ordinary['id']], []]


def test_safety_causes_stay_first_and_hidden_safety_count_is_shown_flat_and_grouped(client_modules):
    # Case A: 50 new non-safety causes + 1 old safety cause under Sort: Newest.
    mixed = [
        {**c, 'new': True, 'safety': False, 'rule_lines': [{'rule_id': 'r-non'}],
         'group': {'key': 'plan_duties', 'label': 'Plan'},
         'attribution': {'classification': 'mine', 'group_ids': ['g1']}}
        for c in causes(50)
    ] + [{
        **causes(1)[0], 'id': 'old-safety', 'new': False, 'safety': True,
        'rule_lines': [{'rule_id': 'r-safe'}], 'group': {'key': 'review_rule', 'label': 'Review'},
        'attribution': {'classification': 'mine', 'group_ids': ['g1']},
    }]
    # Case B: 60 safety causes (and 60 safety + 70 non-safety = 130).
    sixty_safety = [
        {**c, 'id': f'safe-{n}', 'safety': True, 'new': False, 'rule_lines': [{'rule_id': 'r-safe'}],
         'group': {'key': 'plan_duties' if n < 40 else 'review_rule', 'label': 'Plan' if n < 40 else 'Review'},
         'attribution': {'classification': 'mine', 'group_ids': ['g1']}}
        for n, c in enumerate(causes(60))
    ]
    safety_plus_rest = sixty_safety + [
        {**c, 'id': f'rest-{n}', 'safety': False, 'new': True, 'rule_lines': [{'rule_id': 'r-safe'}],
         'attribution': {'classification': 'mine', 'group_ids': ['g1']}}
        for n, c in enumerate(causes(70))
    ]
    got = fix_page(client_modules, """
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      t.setTableAccount('person','department');
      const planning={group_id:'g1',groups:[{group_id:'g1',name:'Ward A',filled:1,total:2,must:60,could:0}]};
      const open=async(rota,list,view)=>{
        t.keepPageState('fix-list',{workspace:rota,active:'',view});
        const target=document.createElement('div');body.replaceChildren(target);
        const h={checks(){},step:'submit',read:async()=>({workspace_id:rota,revision:1,fingerprint:'x',causes:structuredClone(list),
          planning_context:planning,summary:{must:list.length,could:0,places_total:0,places_filled:0}}),
          ruleName:id=>id==='r-safe'?'Safety rule':'Ordinary rule'};
        await f.fixListPage(target,rota,h);await settle();return target;};
      const out={};
      // 1. 50 new non-safety + 1 old safety with Sort: Newest -> safety row IS drawn first in flat, rule-grouped, scheduling-grouped, and fixLevel sub-groups.
      const flatNew=await open('s1',i.mixed,{filters:{},conditions:null,group:'',sort:['new','desc']});
      out.flatNewFirst=ids(flatNew)[0];out.flatNewHas=ids(flatNew).includes('old-safety');out.flatNewTail=tail(flatNew);
      const ruleNew=await open('s2',i.mixed,{filters:{},conditions:null,group:'rule',sort:['new','desc']});
      out.ruleNewHeads=ruleNew.all().filter(x=>x.tagName==='H2').map(h=>h.textContent);out.ruleNewHas=ids(ruleNew).includes('old-safety');
      const schedNew=await open('s3',i.mixed,{filters:{},conditions:null,group:'scheduling',sort:['new','desc']});
      out.schedNewFirst=ids(schedNew)[0];out.schedNewHas=ids(schedNew).includes('old-safety');
      const subGrp=f.fixLevel('must',i.mixed,{});
      out.subGrpFirst=ids(subGrp)[0];out.subGrpHas=ids(subGrp).includes('old-safety');
      out.subGrpHeads=subGrp.querySelectorAll('.fix-group').filter(x=>!x.hidden).map(x=>x.textContent);

      // 2. 60 safety causes -> tail names "10 safety rules not shown" in flat, rule-grouped, scheduling-grouped, and fixLevel sub-groups.
      const flat60=await open('s4',i.sixty,{filters:{},conditions:null,group:'',sort:null});
      out.flat60Tail=tail(flat60);
      const rule60=await open('s5',i.sixty,{filters:{},conditions:null,group:'rule',sort:null});
      out.rule60Tail=tail(rule60);
      const sched60=await open('s6',i.sixty,{filters:{},conditions:null,group:'scheduling',sort:null});
      out.sched60Tail=tail(sched60);
      const sub60=f.fixLevel('must',i.sixty,{});
      out.sub60Tail=tail(sub60);

      // 3. 60 safety + 70 non-safety = 130 -> "50 of 130, 10 safety rules not shown"; after Show 50 more -> "100 of 130" (all 60 safety shown).
      const flat130=await open('s7',i.safetyPlusRest,{filters:{},conditions:null,group:'',sort:['new','desc']});
      out.flat130Before=tail(flat130);
      press(flat130,'Show 50 more',0);
      out.flat130After=tail(flat130);
      console.log(JSON.stringify(out));""",
                   {'mixed': mixed, 'sixty': sixty_safety, 'safetyPlusRest': safety_plus_rest})
    assert got['flatNewFirst'] == 'old-safety' and got['flatNewHas'] is True and got['flatNewTail'] == ['50 of 51', 'Show all 51']
    assert got['ruleNewHeads'][0] == 'Safety rule' and got['ruleNewHas'] is True
    assert got['schedNewFirst'] == 'old-safety' and got['schedNewHas'] is True
    assert got['subGrpFirst'] == 'old-safety' and got['subGrpHas'] is True and got['subGrpHeads'][0] == 'Review'
    assert got['flat60Tail'] == ['50 of 60, 10 safety rules not shown', 'Show all 60']
    assert got['rule60Tail'] == ['50 of 60, 10 safety rules not shown', 'Show all 60']
    assert got['sched60Tail'] == ['50 of 60, 10 safety rules not shown', 'Show all 60']
    assert got['sub60Tail'] == ['50 of 60, 10 safety rules not shown', 'Show all 60']
    assert got['flat130Before'] == ['50 of 130, 10 safety rules not shown', 'Show 50 more', 'Show all 130']
    assert got['flat130After'] == ['100 of 130', 'Show all 130']


def test_keyboard_focus_on_revealed_row_survives_both_live_redraw_paths(client_modules):
    rows = causes(120)
    held = {'workspace_id': 'w-focus', 'revision': 1, 'fingerprint': 'x', 'causes': rows,
            'summary': {'must': 120, 'could': 0, 'places_total': 0, 'places_filled': 0}}
    got = fix_page(client_modules, """
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      t.setTableAccount('person','department');
      const activeCause=()=>document.activeElement?.closest?.('[data-cause]')?.attrs?.['data-cause']??null;
      const runCase=async(rota,withAct)=>{
        const main=document.createElement('div');main.id='main';body.replaceChildren(main);
        const mount=async(target,overrideAction)=>{
          const list=structuredClone(i);list.workspace_id=rota;
          if(overrideAction)list.causes[50].action={kind:'assign',scope:{}};
          const h={checks(){},step:'submit',...(withAct?{act(){}}:{}),read:async()=>list};
          await f.fixListPage(target,rota,h);await settle();return h;};
        const wrap1=document.createElement('div');wrap1.className='planner-main';main.append(wrap1);
        const h=await mount(wrap1,false);
        // Keyboard Show 50 more -> focus lands on/inside must-50.
        press(main,'Show 50 more',0);
        const afterMore={cause:activeCause(),tag:document.activeElement.tagName,isBody:document.activeElement===document.body};
        // Path 1: in-place pageHooks.redraw() (check result landing).
        h.redraw();
        const afterInPlace={cause:activeCause(),tag:document.activeElement.tagName,connected:document.activeElement.isConnected,
          isBody:document.activeElement===document.body};
        // Path 2: full renderPage/drawPage redraw (detached build + keepFocus(main, () => main.replaceChildren(nextBody))).
        const nextWrap=document.createElement('div');nextWrap.className='planner-main';
        await mount(nextWrap,false);
        d.keepFocus(main,()=>main.replaceChildren(nextWrap));
        const afterFull={cause:activeCause(),tag:document.activeElement.tagName,connected:document.activeElement.isConnected,
          isBody:document.activeElement===document.body};
        // Path 2b: full redraw where the row's action button label changed -> still falls back to must-50, never body.
        const nextWrap2=document.createElement('div');nextWrap2.className='planner-main';
        await mount(nextWrap2,true);
        d.keepFocus(main,()=>main.replaceChildren(nextWrap2));
        const afterLabelChange={cause:activeCause(),tag:document.activeElement.tagName,connected:document.activeElement.isConnected,
          isBody:document.activeElement===document.body};
        return {afterMore,afterInPlace,afterFull,afterLabelChange};};
      const withControls=await runCase('w-act',true);
      const readOnly=await runCase('w-ro',false);
      console.log(JSON.stringify({withControls,readOnly}));""", held)
    for key in ('afterMore', 'afterInPlace', 'afterFull', 'afterLabelChange'):
        assert got['withControls'][key]['cause'] == 'must-50', (key, got['withControls'][key])
        assert got['withControls'][key]['tag'] == 'BUTTON', (key, got['withControls'][key])
        assert got['withControls'][key]['isBody'] is False
        assert got['readOnly'][key]['cause'] == 'must-50', (key, got['readOnly'][key])
        assert got['readOnly'][key]['tag'] == 'LI', (key, got['readOnly'][key])
        assert got['readOnly'][key]['isBody'] is False
    for key in ('afterInPlace', 'afterFull', 'afterLabelChange'):
        assert got['withControls'][key]['connected'] is True
        assert got['readOnly'][key]['connected'] is True


def test_each_filter_group_sort_and_live_redraw_preserve_rows_scroll_and_view(client_modules):
    rows = [{**c, 'person_ids': ['odd' if n % 2 else 'even'], 'rule_lines': [{'rule_id': 'r1' if n < 60 else 'r2'}],
             'attribution': {'classification': 'mine' if n % 3 else 'unassigned', 'group_ids': ['g1'] if n % 3 else []}}
            for n, c in enumerate(causes(120))]
    held = {'workspace_id': 'w', 'revision': 1, 'fingerprint': 'x', 'causes': rows,
            'planning_context': {'group_id': 'g1', 'groups': [{'group_id': 'g1', 'name': 'Ward A', 'filled': 1, 'total': 2, 'must': 80, 'could': 0}]},
            'summary': {'must': 120, 'could': 0, 'places_total': 0, 'places_filled': 0}}
    got = fix_page(client_modules, """
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      t.setTableAccount('person','department');
      const scroller=document.createElement('div');scroller.className='planner-main';body.append(scroller);
      const open=async rota=>{const target=document.createElement('div');scroller.replaceChildren(target);
        const h={checks(){},step:'submit',read:async()=>structuredClone(i),personFacts:id=>({category_ids:[id]}),
          ruleName:id=>id==='r1'?'Rule One':'Rule Two',
          fields:[{key:'category_ids',label:'Rank',choices:[{value:'odd',label:'Odd'},{value:'even',label:'Even'}]}]};
        await f.fixListPage(target,rota,h);await settle();return {target,h};};
      const out={};
      // 1. Plain (default scheduling group when planning_context present): 80 mine (opens on 50) + 40 none = 90 shown.
      const a=await open('w');
      out.schedInitial=ids(a.target).length;
      out.schedTail=tail(a.target);
      // Switch to plain Level grouping and test Show 50 more + live redraw with scrollTop & scrollY preserved.
      t.keepPageState('fix-list',{workspace:'w',active:'',view:{filters:{},conditions:null,group:'',sort:null}});
      const lvl=await open('w');
      out.plainInitial=ids(lvl.target).length;out.plainTail=tail(lvl.target);
      press(lvl.target,'Show 50 more',0);
      scroller.scrollTop=640;window.scrollY=210;
      lvl.h.redraw();
      out.afterRedraw={count:ids(lvl.target).length,tail:tail(lvl.target),scrollTop:scroller.scrollTop,scrollY:window.scrollY};

      // 2. Filter by Rank=odd + Sort=newest (fresh rota starts on 50 of 60, Show all 60 -> survives live redraw & private-mode reload).
      t.keepPageState('fix-list',{workspace:'w-flt',active:'',view:{filters:{category_ids:['odd']},conditions:null,group:'',sort:['new','desc']}});
      const flt=await open('w-flt');
      out.filterInitial=ids(flt.target).length;out.filterTail=tail(flt.target);
      press(flt.target,'Show all 60',0);
      scroller.scrollTop=310;
      // Simulate storage failure (private mode): in-memory pageStates still keeps Filter/Group/Sort across redraws.
      const realGet=localStorage.getItem,realSet=localStorage.setItem;
      localStorage.getItem=()=>{throw new Error('blocked');};localStorage.setItem=()=>{throw new Error('blocked');};
      const fltReload=await open('w-flt');
      out.filterReload={ids:ids(fltReload.target),view:t.keptPageState('fix-list').view};
      localStorage.getItem=realGet;localStorage.setItem=realSet;

      // 3. Condition filter (Even) -> 60 matching rows, opens on 50 of 60, Show all 60 reveals all 60.
      t.keepPageState('fix-list',{workspace:'w-cond',active:'',view:{filters:{},conditions:{match:'all',conditions:[{field:'category_ids',op:'in',values:['even']}]},group:'',sort:null}});
      const cond=await open('w-cond');
      out.condInitial=ids(cond.target).length;out.condTail=tail(cond.target);
      press(cond.target,'Show all 60',0);out.condAll=ids(cond.target).length;

      // 4. Group by Rule -> two 60-row groups, each opens on 50 of 60 without silent stop.
      t.keepPageState('fix-list',{workspace:'w-rule',active:'',view:{filters:{},conditions:null,group:'rule',sort:null}});
      const rule=await open('w-rule');
      out.ruleInitial=ids(rule.target).length;
      while(findBtn(rule.target,'Show all 60'))press(rule.target,'Show all 60',0);
      out.ruleAll=ids(rule.target).length;

      // 5. Another rota starts plain; switching account or signing out clears kept page state.
      out.other=ids((await open('other')).target).length;
      t.setTableAccount('someone','department');out.account=t.keptPageState('fix-list');
      t.setTableAccount('person','department');t.clearTableViews();out.signedOut=t.keptPageState('fix-list');
      console.log(JSON.stringify(out));""", held)
    odd = [c for n, c in enumerate(rows) if n % 2]
    wanted_odd = [c['id'] for c in sorted(odd, key=lambda c: not c['new'])]
    assert got['schedInitial'] == 90 and got['schedTail'] == ['50 of 80', 'Show all 80']
    assert got['plainInitial'] == 50 and got['plainTail'] == ['50 of 120', 'Show 50 more', 'Show all 120']
    assert got['afterRedraw'] == {'count': 100, 'tail': ['100 of 120', 'Show all 120'], 'scrollTop': 640, 'scrollY': 210}
    assert got['filterInitial'] == 50 and got['filterTail'] == ['50 of 60', 'Show all 60']
    assert got['filterReload']['ids'] == wanted_odd and got['filterReload']['view']['sort'] == ['new', 'desc']
    assert got['condInitial'] == 50 and got['condTail'] == ['50 of 60', 'Show all 60'] and got['condAll'] == 60
    assert got['ruleInitial'] == 100 and got['ruleAll'] == 120
    assert got['other'] == 90  # other rota starts with default scheduling grouping (50 of 80 + 40)
    assert got['account'] is None and got['signedOut'] is None


def test_opened_cause_evidence_row_count_survives_live_redraws_and_clears_on_session_reset(client_modules):
    def ev_rows(n):
        return [{'person_name': f'Clinician {k}', 'rule_name': 'Minimum cover', 'detail': {'required': 2, 'scheduled': 1}}
                for k in range(n)]

    rows = [
        {**causes(1, evidence=ev_rows(60))[0], 'id': 'must-0'},
        {**causes(1, evidence=ev_rows(120))[0], 'id': 'must-1'},
        {**causes(1, evidence=ev_rows(60))[0], 'id': 'must-2'},
    ]
    held = {'workspace_id': 'w-ev', 'revision': 1, 'fingerprint': 'x', 'causes': rows,
            'summary': {'must': 3, 'could': 0, 'places_total': 0, 'places_filled': 0}}
    got = fix_page(client_modules, """
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      t.setTableAccount('person','department');
      const main=document.createElement('div');main.id='main';body.replaceChildren(main);
      const causeRow=(root,id)=>root.querySelectorAll('li').find(x=>x.attrs['data-cause']===id);
      const evState=(root,id)=>{const li=causeRow(root,id);return {rows:li.querySelector('tbody').children.length,tail:tail(li)};};
      const mount=async(target,rota)=>{
        const list=structuredClone(i);list.workspace_id=rota;
        const h={checks(){},step:'submit',read:async()=>list};
        await f.fixListPage(target,rota,h);await settle();return h;};
      const wrap1=document.createElement('div');wrap1.className='planner-main';main.append(wrap1);
      const h=await mount(wrap1,'w-ev');

      // 1. Opened cause with 60 evidence rows: starts at 50 (50 of 60), keyboard Show all 60 expands to 60 and focuses row 50.
      press(causeRow(main,'must-0'),'Show evidence',0);
      const beforeAll=evState(main,'must-0');
      press(causeRow(main,'must-0'),'Show all 60',0);
      const afterAll=evState(main,'must-0');
      const kbFocus={tag:document.activeElement.tagName,text:document.activeElement.textContent,tab:document.activeElement.getAttribute('tabindex')};

      // 2. Opened cause with 120 evidence rows: starts at 50, mouse Show 50 more expands to 100 without scroll jump.
      press(causeRow(main,'must-1'),'Show evidence',1);
      const beforeMore=evState(main,'must-1');
      focusScrolls=0;wrap1.scrollTop=240;window.scrollY=90;
      press(causeRow(main,'must-1'),'Show 50 more',1);
      const afterMore={...evState(main,'must-1'),focusScrolls,scrollTop:wrap1.scrollTop,scrollY:window.scrollY};

      // 3. Unexpanded sibling cause on the same rota stays at 50.
      press(causeRow(main,'must-2'),'Show evidence',0);
      const sibling=evState(main,'must-2');

      // 4. In-place live redraw (pageHooks.redraw()): both expanded counts stay 60 and 100.
      h.redraw();
      const afterInPlace={c0:evState(main,'must-0'),c1:evState(main,'must-1'),c2:evState(main,'must-2')};

      // 5. Full renderPage/drawPage redraw: both expanded counts stay 60 and 100.
      const wrap2=document.createElement('div');wrap2.className='planner-main';
      await mount(wrap2,'w-ev');
      d.keepFocus(main,()=>main.replaceChildren(wrap2));
      const afterFull={c0:evState(main,'must-0'),c1:evState(main,'must-1'),c2:evState(main,'must-2')};

      // 6. Another rota with the same cause ids starts fresh at 50.
      const otherWrap=document.createElement('div');otherWrap.className='planner-main';
      await mount(otherWrap,'w-other');
      const otherRota={c0:evState(otherWrap,'must-0'),c1:evState(otherWrap,'must-1')};

      // 7. onSessionReset (clearSessionState) clears remembered evidence counts back to 50.
      api.clearSessionState();
      const wrap3=document.createElement('div');wrap3.className='planner-main';
      await mount(wrap3,'w-ev');
      const afterReset={c0:evState(wrap3,'must-0'),c1:evState(wrap3,'must-1')};
      console.log(JSON.stringify({beforeAll,afterAll,kbFocus,beforeMore,afterMore,sibling,afterInPlace,afterFull,otherRota,afterReset}));""", held)
    assert got['beforeAll'] == {'rows': 50, 'tail': ['50 of 60', 'Show all 60']}
    assert got['afterAll'] == {'rows': 60, 'tail': None}
    assert got['kbFocus']['tag'] == 'TR' and 'Clinician 50' in got['kbFocus']['text'] and got['kbFocus']['tab'] == '-1'
    assert got['beforeMore'] == {'rows': 50, 'tail': ['50 of 120', 'Show 50 more', 'Show all 120']}
    assert got['afterMore'] == {'rows': 100, 'tail': ['100 of 120', 'Show all 120'],
                                'focusScrolls': 0, 'scrollTop': 240, 'scrollY': 90}
    assert got['sibling'] == {'rows': 50, 'tail': ['50 of 60', 'Show all 60']}
    assert got['afterInPlace'] == {
        'c0': {'rows': 60, 'tail': None},
        'c1': {'rows': 100, 'tail': ['100 of 120', 'Show all 120']},
        'c2': {'rows': 50, 'tail': ['50 of 60', 'Show all 60']},
    }
    assert got['afterFull'] == got['afterInPlace']
    assert got['otherRota'] == {
        'c0': {'rows': 50, 'tail': ['50 of 60', 'Show all 60']},
        'c1': {'rows': 50, 'tail': ['50 of 120', 'Show 50 more', 'Show all 120']},
    }
    assert got['afterReset'] == got['otherRota']


def test_export_menu_announces_full_scope_only_when_filtered(client_modules):
    rows = [
        {**causes(1)[0], 'id': f'must-{n}', 'sentence': f'Clinic {"Alpha" if n < 2 else "Beta"} gap {n}',
         'person_ids': [f'p-{n % 2}']}
        for n in range(5)
    ]
    held = {'workspace_id': 'w-exp-scope', 'revision': 4, 'fingerprint': 'fp-scope', 'causes': rows,
            'summary': {'must': 5, 'could': 0, 'places_total': 0, 'places_filled': 0}}
    got = fix_page(client_modules, """
      globalThis.HTMLElement=N;globalThis.Element=N;
      globalThis.addEventListener=window.addEventListener.bind(window);
      globalThis.removeEventListener=window.removeEventListener.bind(window);
      globalThis.cancelAnimationFrame=clearTimeout;
      globalThis.innerWidth=1280;globalThis.innerHeight=900;
      globalThis.getComputedStyle=()=>({getPropertyValue:()=>'',position:'',overflow:'',overflowX:'visible',overflowY:'visible',direction:'ltr'});
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      t.setTableAccount('person','department');
      const main=document.createElement('div');main.id='main';body.replaceChildren(main);
      const wrap=document.createElement('div');main.append(wrap);
      const list=structuredClone(i);
      await f.fixListPage(wrap,'w-exp-scope',{
        checks(){},step:'submit',read:async()=>list,
        personFacts:p=>({category_ids:[p==='p-0'?'rank-a':'rank-b']}),
        fields:[{key:'category_ids',label:'Rank',choices:[{value:'rank-a',label:'Consultant'},{value:'rank-b',label:'Registrar'}]}],
      });
      await settle();
      const exportBtn=()=>wrap.querySelectorAll('button').find(n=>'data-export-diagnostics' in n.attrs);
      const readMenu=()=>{
        exportBtn().click();
        const menuEl=body.querySelectorAll('div').find(n=>n.attrs.role==='menu');
        const note=menuEl?.querySelectorAll('p').find(n=>'data-export-scope-note' in n.attrs)?.textContent||null;
        const formats=(menuEl?.querySelectorAll('button')||[]).filter(n=>n.attrs['data-export-format']).map(n=>n.attrs['data-export-format']);
        d.closePopover();
        return {hasMenu:!!menuEl,note,formats};
      };

      // 1. Unfiltered: no scope note in the Export menu.
      const unfiltered=readMenu();

      // 2. Search narrows to 2 of 5: menu states "All 5 problems, not only the 2 shown".
      const search=wrap.querySelectorAll('input').find(n=>n.attrs.type==='search');
      search.value='Alpha';search.dispatchEvent(new Event('input'));
      const searched=readMenu();

      // 3. Clearing search hides the scope note again.
      search.value='';search.dispatchEvent(new Event('input'));
      const cleared=readMenu();

      // 4. Filter narrows via keptPageState (rank-a -> 3 of 5): menu states "All 5 problems, not only the 3 shown".
      t.keepPageState('fix-list',{workspace:'w-exp-scope',active:'',view:{filters:{category_ids:['rank-a']},conditions:null,group:'',sort:null}});
      const wrap2=document.createElement('div');main.replaceChildren(wrap2);
      await f.fixListPage(wrap2,'w-exp-scope',{
        checks(){},step:'submit',read:async()=>structuredClone(i),
        personFacts:p=>({category_ids:[p==='p-0'?'rank-a':'rank-b']}),
        fields:[{key:'category_ids',label:'Rank',choices:[{value:'rank-a',label:'Consultant'},{value:'rank-b',label:'Registrar'}]}],
      });
      await settle();
      wrap2.querySelectorAll('button').find(n=>'data-export-diagnostics' in n.attrs).click();
      const filteredMenu=body.querySelectorAll('div').find(n=>n.attrs.role==='menu');
      const filteredNote=filteredMenu?.querySelectorAll('p').find(n=>'data-export-scope-note' in n.attrs)?.textContent||null;
      d.closePopover();

      console.log(JSON.stringify({unfiltered,searched,cleared,filteredNote}));""", held)
    assert got['unfiltered'] == {'hasMenu': True, 'note': None, 'formats': ['csv', 'xlsx', 'html']}
    assert got['searched'] == {'hasMenu': True, 'note': 'All 5 problems, not only the 2 shown', 'formats': ['csv', 'xlsx', 'html']}
    assert got['cleared'] == {'hasMenu': True, 'note': None, 'formats': ['csv', 'xlsx', 'html']}
    assert got['filteredNote'] == 'All 5 problems, not only the 3 shown'


def test_export_sends_shown_revision_and_refreshes_on_409_stale_refusal(client_modules):
    rows_v1 = causes(2)
    rows_v2 = causes(3)
    data = {
        'v1': {'workspace_id': 'w-stale', 'revision': 7, 'fingerprint': 'fp-v7', 'causes': rows_v1,
               'summary': {'must': 2, 'could': 0, 'places_total': 0, 'places_filled': 0}},
        'v2': {'workspace_id': 'w-stale', 'revision': 8, 'fingerprint': 'fp-v8', 'causes': rows_v2,
               'summary': {'must': 3, 'could': 0, 'places_total': 0, 'places_filled': 0}},
    }
    got = fix_page(client_modules, """
      globalThis.HTMLElement=N;globalThis.Element=N;
      globalThis.addEventListener=window.addEventListener.bind(window);
      globalThis.removeEventListener=window.removeEventListener.bind(window);
      globalThis.cancelAnimationFrame=clearTimeout;
      globalThis.innerWidth=1280;globalThis.innerHeight=900;
      globalThis.getComputedStyle=()=>({getPropertyValue:()=>'',position:'',overflow:'',overflowX:'visible',overflowY:'visible',direction:'ltr'});
      globalThis.fetch=async()=>new Response(JSON.stringify({views:[]}),{headers:{'Content-Type':'application/json'}});
      globalThis.URL.createObjectURL=()=>'blob:synthetic';
      globalThis.URL.revokeObjectURL=()=>{};
      t.setTableAccount('person','department');
      const main=document.createElement('div');main.id='main';body.replaceChildren(main);
      const wrap=document.createElement('div');main.append(wrap);
      const events=[],paths=[];
      let reads=0,staleOnce=true;
      const read=async(force=false)=>{
        reads++;
        events.push('read:'+(force?'force':'initial')+':'+reads);
        return structuredClone(reads===1?i.v1:i.v2);
      };
      const downloadExport=async(path)=>{
        paths.push(path);
        events.push('export:'+path);
        if(staleOnce){
          staleOnce=false;
          throw new api.ApiError('STALE_REVISION','The Fix list changed; refresh it before exporting',409);
        }
        return {blob:new Blob(['ok']),filename:'rota-diagnostics.csv',contentType:'text/csv'};
      };
      await f.fixListPage(wrap,'w-stale',{checks(){},step:'submit',read,downloadExport});
      await settle();

      // 1. First export sends revision=7&fingerprint=fp-v7, hits 409, refreshes to v2 (3 causes), then notifies.
      const btn=()=>wrap.querySelectorAll('button').find(n=>'data-export-diagnostics' in n.attrs);
      btn().click();
      body.querySelectorAll('button').find(n=>n.attrs['data-export-format']==='csv').click();
      await settle();await new Promise(r=>setTimeout(r,20));
      const toasts=[...(body.querySelector('#toast-tray')?.children||[])].map(n=>n.textContent);
      const rowsAfterStale=ids(wrap).length;
      const btnBusyAfterStale=btn().getAttribute('aria-busy');

      // 2. Trying again sends the refreshed revision=8&fingerprint=fp-v8 and succeeds.
      btn().click();
      body.querySelectorAll('button').find(n=>n.attrs['data-export-format']==='csv').click();
      await settle();await new Promise(r=>setTimeout(r,20));
      console.log(JSON.stringify({events,paths,toasts,rowsAfterStale,btnBusyAfterStale,reads}));""", data)
    assert got['paths'] == [
        '/api/workspaces/w-stale/fix-list/export?format=csv&revision=7&fingerprint=fp-v7',
        '/api/workspaces/w-stale/fix-list/export?format=csv&revision=8&fingerprint=fp-v8',
    ]
    assert got['reads'] == 2
    assert got['events'][:3] == [
        'read:initial:1',
        'export:/api/workspaces/w-stale/fix-list/export?format=csv&revision=7&fingerprint=fp-v7',
        'read:force:2',
    ]
    assert got['rowsAfterStale'] == 3
    assert got['btnBusyAfterStale'] is None
    assert any('The list changed. Try again.' in msg for msg in got['toasts']), got['toasts']
