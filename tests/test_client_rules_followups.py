"""Rules layout, forced-colour, explanation and attention-count follow-up checks."""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
RULES_TREE_TS = ROOT / 'apps/web/src/rules_tree.ts'
RULE_CATALOGUE_TS = ROOT / 'apps/web/src/rule_catalogue.ts'
RULE_VIEW_TS = ROOT / 'apps/web/src/rule_view.ts'


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*.*?\*/', '', css, flags=re.S)


def _forced_color_css() -> str:
    clean = _strip_comments(APP_CSS.read_text(encoding='utf-8'))
    blocks = []
    for match in re.finditer(r'@media\s*\(\s*forced-colors\s*:\s*active\s*\)\s*\{', clean):
        depth = 1
        pos = match.end()
        while pos < len(clean) and depth > 0:
            depth += {'{': 1, '}': -1}.get(clean[pos], 0)
            pos += 1
        blocks.append(clean[match.end():pos - 1])
    return '\n'.join(blocks)


def _run_node(client_modules, body: str, payload: dict | None = None):
    preamble = (
        "globalThis.document={cookie:'',addEventListener(){},querySelectorAll(){return [];}};"
        "globalThis.window=globalThis;globalThis.addEventListener=()=>{};"
        "globalThis.location={hash:''};globalThis.history={pushState(){},replaceState(){}};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});\n"
        f"const cat=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});\n"
        f"const count=await import({json.dumps((client_modules / 'counting_window.js').as_uri())});\n"
        f"const view=await import({json.dumps((client_modules / 'rule_view.js').as_uri())});\n"
        f"const tree=await import({json.dumps((client_modules / 'rules_tree.js').as_uri())});\n"
        f"const gen=await import({json.dumps((client_modules / 'generated_tables.js').as_uri())});\n"
        f"const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        "dom.setWeekStart(6);\n"
        "const p=JSON.parse(process.argv[1]);\n"
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', preamble + body, json.dumps(payload or {})],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_rule_page_layout_wraps_pills_labels_and_uses_page_scroll_for_extra_sections():
    css = _strip_comments(APP_CSS.read_text(encoding='utf-8'))
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(\[data-col=who\],\[data-col=where\]\)\s+\.pill-list>[^\{]*\{[^}]*max-width\s*:\s*100%',
        css,
    ), 'rule page wrapped pills must stay within cell width'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(\[data-col=who\],\[data-col=where\]\)\s+\.pill-list>[^\{]*\{[^}]*border-radius\s*:\s*var\(--r-sm\)',
        css,
    ), 'rule page wrapped pills must use readable wrapped pill radius'
    assert re.search(
        r'\.rt-wh\s*\{[^}]*flex-wrap\s*:\s*wrap',
        css,
    ), 'Where group headers must wrap within available width on desktop too'
    dom_ts = (APP_CSS.parents[2] / 'src' / 'dom.ts').read_text(encoding='utf-8')
    assert ':not(.has-contained-extra)' in css.split('.page.page-contained:where(', 1)[1].split('{', 1)[0], (
        'rule pages with extra sections must fall back to page scrolling via .has-contained-extra'
    )
    assert ':scope>div>div>:is(.rc-waiting,.rl-sec,.notice)' in dom_ts, (
        'syncContainedLayout must mark .rl-sec draft health sections as .has-contained-extra'
    )


def test_duty_run_limit_help_is_available_for_both_rule_editors(client_modules):
    got = _run_node(
        client_modules,
        """
        console.log(JSON.stringify({runDays:count.SETTING_HELP.run_days, shared:count.SETTING_HELP.run_days===count.DUTY_RUN_HELP}));
        """,
    )
    assert got == {
        'runDays': 'A run ends only with a limit on days in a row.',
        'shared': True,
    }


def test_forced_colors_covers_rules_pills_negated_scope_and_strength_badges():
    css = _strip_comments(APP_CSS.read_text(encoding='utf-8'))
    assert re.search(
        r'\.rp\.except\s*\{[^}]*border-style\s*:\s*dashed[^}]*border-color\s*:\s*var\(--control-line\)',
        css,
    ), 'negated scope pills need a non-colour dashed border with accessible contrast'
    forced = _forced_color_css()
    assert re.search(r'\.rp\b[^{]*\{[^}]*border\s*:\s*1px\s+solid\s+CanvasText', forced), (
        'rule scope pills need explicit CanvasText border in forced colours'
    )
    assert re.search(r'\.rp\.except[^{]*\{[^}]*border\s*:\s*1px\s+dashed\s+CanvasText', forced), (
        'negated scope pills need dashed CanvasText border in forced colours'
    )
    assert re.search(r'\.badge\.rc-level\[data-level=mandatory\][^{]*\{[^}]*background\s*:\s*Highlight', forced), (
        'mandatory strength badges need Highlight fill in forced colours'
    )
    assert re.search(r'\.badge\.rc-level\[data-level=inherit\][^{]*\{[^}]*border\s*:\s*1px\s+dashed\s+CanvasText', forced), (
        'inherited strength badges need dashed border in forced colours'
    )
    assert re.search(r'\.rc-checkbar\b[^{]*\{[^}]*border\s*:\s*1px\s+solid\s+CanvasText', forced), (
        'rule check bar needs a real border in forced colours'
    )


def test_empty_reason_tips_are_never_emitted_in_rules_switches_or_badges():
    tree_src = RULES_TREE_TS.read_text(encoding='utf-8')
    assert 'No reason' not in tree_src, 'enabled rule switches must not emit a placeholder tip'
    view_src = RULE_VIEW_TS.read_text(encoding='utf-8')
    assert 'delete b.dataset.tip' in view_src, 'setAdvisoryWeights must remove empty tips instead of writing empty string'


def test_equal_bounds_collapse_and_zero_duties_is_explained(client_modules):
    got = _run_node(
        client_modules,
        """
        const eq = view.rangeParts({text:'2',level:'mandatory'},{text:'2',level:'mandatory'},null);
        const eqZero = view.rangeParts({text:'0',level:'mandatory'},{text:'0',level:'mandatory'},null);
        const diffLevel = view.rangeParts({text:'2',level:'mandatory'},{text:'2',level:'medium'},null);
        const diffInh = view.rangeParts({text:'2↰',from:'l0',level:'mandatory'},{text:'2',level:'mandatory'},null);
        const pillEq = view.limitPill([{min:2,max:2,target:null,unit:'duties'}]);
        const wl = gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
        const pps = gen.RULE_CATALOGUE_V2.find(e=>e.id==='people_per_session');
        const line = (numbers, extra={}) => ({id:'l1',who:null,where:null,numbers,weekdays:[0,1,2,3,4,5,6],settings:{},measure:'duties',period:{kind:'calendar_week'},...extra});
        const eqWords = cat.amountWords(wl, line({min:{value:2,level:'mandatory'},max:{value:2,level:'mandatory'}})).text;
        const zeroMaxWords = cat.amountWords(wl, line({max:{value:0,level:'mandatory'}})).text;
        const zeroEqWords = cat.amountWords(wl, line({min:{value:0,level:'mandatory'},max:{value:0,level:'mandatory'}})).text;
        const peopleZero = cat.amountWords(pps, line({max:{value:0,level:'mandatory'}},{measure:undefined,period:undefined})).text;
        const sentMaxZero = view.ruleSentence({kind:'max_duties',maximum:0,window:'week'},{scope:{}},(_,id)=>id);
        const sentQuotaEq = view.ruleSentence({kind:'block_quota',metric:'duties',comparison:'range',amount:2,maximum_amount:2,window_alignment:'calendar_week'},{scope:{}},(_,id)=>id);
        const sentQuotaZero = view.ruleSentence({kind:'block_quota',metric:'duties',comparison:'range',amount:0,maximum_amount:0,window_alignment:'calendar_week'},{scope:{}},(_,id)=>id);
        console.log(JSON.stringify({eq,eqZero,diffLevel,diffInh,pillEq,eqWords,zeroMaxWords,zeroEqWords,peopleZero,sentMaxZero,sentQuotaEq,sentQuotaZero}));
        """,
    )
    assert [x['text'] for x in got['eq']] == ['2']
    assert [x['text'] for x in got['eqZero']] == ['Not allowed']
    assert [x['text'] for x in got['diffLevel']] == ['2', ' – ', '2']
    assert [x['text'] for x in got['diffInh']] == ['2↰', ' – ', '2']
    assert got['pillEq'] == '2 duties'
    assert got['eqWords'] == '2 duties per calendar week'
    assert got['zeroMaxWords'] == 'no duties per calendar week'
    assert got['zeroEqWords'] == 'no duties per calendar week'
    assert got['peopleZero'] == 'no people per session'
    assert 'at most 0' not in got['zeroMaxWords'].lower()
    assert 'at most 0' not in got['peopleZero'].lower()
    assert got['sentMaxZero'] == 'No duties per week.'
    assert 'Between 2 and 2' not in got['sentQuotaEq'] and '2 duties each week' in got['sentQuotaEq']
    assert 'no duties' in got['sentQuotaZero'].lower()


def test_negated_scope_and_long_exclusion_headings(client_modules):
    got = _run_node(
        client_modules,
        """
        const ctx = {
          catalogues: {
            categories: [
              {id:'r1',name:'Rank A'},{id:'r2',name:'Rank B'},{id:'r3',name:'Rank C'},{id:'r4',name:'Rank D'}
            ],
            services: [
              {id:'s1',name:'Clinic 1'},{id:'s2',name:'Clinic 2'},{id:'s3',name:'Clinic 3'},
              {id:'s4',name:'Clinic 4'},{id:'s5',name:'Clinic 5'}
            ],
            tags: [],
            memberships: [],
            locations: [],
          }
        };
        const names = cat.namer(ctx);
        const g = cat.groupings(ctx, names, '2026-10-04');
        const negRanks = {match:'all',conditions:[{field:'category_ids',op:'none',values:['r1','r2','r3']}]};
        const negClinics = {match:'all',conditions:[{field:'service_ids',op:'none',values:['s1','s2','s3','s4','s5']}]};
        const shortEx = cat.exclusionHeading(['Clinic 1','Clinic 2']);
        const longEx = cat.exclusionHeading(['Clinic 1','Clinic 2','Clinic 3','Clinic 4','Clinic 5']);
        const clinicGroup = g.of(negClinics, ['service_ids','location_ids','assignment_type_ids'], 'All clinics');
        const countNeg = cat.countWords(negRanks, names, 'Everyone');
        console.log(JSON.stringify({shortEx,longEx,clinicGroup,countNeg}));
        """,
    )
    assert got['countNeg'] == 'except 3 ranks'
    assert got['clinicGroup'] == ['Except Clinic 1, Clinic 2, Clinic 3, Clinic 4, Clinic 5']
    assert got['shortEx'] == {
        'text': 'Except Clinic 1, Clinic 2',
        'remainder': [],
        'full': 'Except Clinic 1, Clinic 2',
    }
    assert got['longEx'] == {
        'text': 'Except Clinic 1, Clinic 2',
        'remainder': ['Clinic 3', 'Clinic 4', 'Clinic 5'],
        'full': 'Except Clinic 1, Clinic 2, Clinic 3, Clinic 4, Clinic 5',
    }


def test_line_facets_keep_positive_groups_and_whole_exclusion_labels(client_modules):
    got = _run_node(
        client_modules,
        """
        const ctx = {
          catalogues: {
            categories: [], services: [
              {id:'s1',name:'Clinic 1',mode:'outpatient'},
              {id:'s2',name:'Clinic 2',mode:'inpatient'},
            ],
            tags: [
              {id:'t1',name:'Night'},
              {id:'t2',name:'Tag, urgent'},
            ],
            memberships: [],
            locations: [
              {id:'l1',name:'Room, East',parent_id:'b1'},
              {id:'b1',name:'Building A',parent_id:null},
              {id:'l2',name:'Ward West',parent_id:null},
            ],
          }
        };
        const names = cat.namer(ctx);
        const g = cat.groupings(ctx, names, '2026-10-04');
        const line = (who, where) => ({who, where});
        const positiveTag = line({match:'all',conditions:[
          {field:'tags',op:'any',values:['t1']},
          {field:'tags',op:'none',values:['t2']},
        ]}, null);
        const onlyTagExcluded = line({match:'all',conditions:[
          {field:'tags',op:'none',values:['t2']},
        ]}, null);
        const onlyClinicExcluded = line(null, {match:'all',conditions:[
          {field:'service_ids',op:'none',values:['s1']},
        ]});
        const positiveBuilding = line(null, {match:'all',conditions:[
          {field:'location_ids',op:'any',values:['l2']},
          {field:'location_ids',op:'none',values:['l1']},
        ]});
        const onlyBuildingExcluded = line(null, {match:'all',conditions:[
          {field:'location_ids',op:'none',values:['l1']},
        ]});
        const rootBuildingExcluded = line(null, {match:'all',conditions:[
          {field:'location_ids',op:'none',values:['b1']},
        ]});
        console.log(JSON.stringify({
          positiveTag:g.tags(positiveTag), onlyTagExcluded:g.tags(onlyTagExcluded),
          onlyClinicExcluded:g.clinicType(onlyClinicExcluded),
          positiveBuilding:g.building(positiveBuilding), onlyBuildingExcluded:g.building(onlyBuildingExcluded),
          rootBuildingExcluded:g.building(rootBuildingExcluded),
        }));
        """,
    )
    assert got == {
        'positiveTag': ['#Night'],
        'onlyTagExcluded': ['Except #Tag, urgent'],
        'onlyClinicExcluded': 'All clinics',
        'positiveBuilding': ['Ward West'],
        'onlyBuildingExcluded': 'No building',
        'rootBuildingExcluded': ['Except Building A'],
    }


def test_actionable_only_attention_excludes_pure_safety_and_unreachable_overlaps(client_modules):
    got = _run_node(
        client_modules,
        """
        const safetyEntry = {
          ...gen.RULE_CATALOGUE_V2.find(e=>e.id==='duty_spacing'),
          rule: {id:'r-safe',definition:{rule:{on:true,lines:[
            {id:'s1',numbers:{min:{value:11,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
            {id:'s2',numbers:{min:{value:12,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
          ]}}},
          proposed:null,reach:{s1:5,s2:5},people:5,overlaps:0,
        };
        const workloadEntry = {
          ...gen.RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit'),
          rule: {id:'r-wl',definition:{rule:{on:true,lines:[
            {id:'w1',numbers:{max:{value:5,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
            {id:'w2',numbers:{max:{value:4,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
            {id:'w-ended',numbers:{max:{value:3,level:'mandatory'}},ends_on:'2026-10-01',weekdays:[0,1,2,3,4,5,6]},
            {id:'w-zero',numbers:{max:{value:2,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
            {id:'w-noduty-1',numbers:{apply:{value:null,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
            {id:'w-noduty-2',numbers:{apply:{value:null,level:'mandatory'}},weekdays:[0,1,2,3,4,5,6]},
          ]}}},
          proposed:null,reach:{w1:5,w2:5,'w-ended':0,'w-zero':0,'w-noduty-1':5,'w-noduty-2':5},people:5,overlaps:0,
        };
        const offEntry = {
          ...gen.RULE_CATALOGUE_V2.find(e=>e.id==='days_off_together'),
          rule: {id:'r-off',definition:{rule:{on:false,lines:[
            {id:'o1',numbers:{min:{value:2,level:'medium'}},weekdays:[0,1,2,3,4,5,6]},
            {id:'o2',numbers:{min:{value:3,level:'medium'}},weekdays:[0,1,2,3,4,5,6]},
          ]}}},
          proposed:null,reach:{o1:5,o2:5},people:5,overlaps:0,
        };
        const issue = (id, kind, rule_id, catalogue_id, line_ids, extra={}) => ({
          id, kind, rule_id, catalogue_id, lines: [], line_ids, people: 2, facts: {}, fixes: [], fingerprint: id, acknowledged: null, ...extra
        });
        const data = {
          day: '2026-10-04',
          entries: [safetyEntry, workloadEntry, offEntry],
          attention: [
            // Pure safety overlap: applies strictly, never attention.
            issue('safe-both', 'both', 'r-safe', 'duty_spacing', ['s1', 's2'], {safety: true}),
            // Pure safety overlap inside mixed-safety rule (two no-duties restriction lines): never attention.
            issue('mixed-safe-both', 'both', 'r-wl', 'workload_limit', ['w-noduty-1', 'w-noduty-2'], {safety: true}),
            // Unreachable overlaps: zero people, ended line, zero-reach line, retired rule id, off rule.
            issue('zero-people', 'both', 'r-wl', 'workload_limit', ['w1', 'w2'], {people: 0}),
            issue('ended-line', 'both', 'r-wl', 'workload_limit', ['w1', 'w-ended']),
            issue('zero-reach', 'both', 'r-wl', 'workload_limit', ['w1', 'w-zero']),
            issue('retired-rule', 'both', 'r-other', 'workload_limit', ['w1', 'w2']),
            issue('off-rule', 'both', 'r-off', 'days_off_together', ['o1', 'o2']),
            // Genuine actionable non-safety overlap and genuine safety non-overlap issue (ending).
            issue('real-both', 'both', 'r-wl', 'workload_limit', ['w1', 'w2']),
            issue('safe-ending', 'ending', 'r-safe', 'duty_spacing', ['s1'], {safety: true}),
          ],
          attention_counts: {rules: 3, lines: 10},
        };
        const list = tree.actionableIssues(data);
        const attentionCount = tree.attentionLineCount(list);
        const safeOv = tree.isActionableOverlap(safetyEntry, safetyEntry.rule.definition.rule.lines[0], {line_id:'s2',people:5,winner:null}, new Map(safetyEntry.rule.definition.rule.lines.map(l=>[l.id,l])), '2026-10-04');
        const realOv = tree.isActionableOverlap(workloadEntry, workloadEntry.rule.definition.rule.lines[0], {line_id:'w2',people:5,winner:null}, new Map(workloadEntry.rule.definition.rule.lines.map(l=>[l.id,l])), '2026-10-04');
        const zeroOv = tree.isActionableOverlap(workloadEntry, workloadEntry.rule.definition.rule.lines[0], {line_id:'w2',people:0,winner:null}, new Map(workloadEntry.rule.definition.rule.lines.map(l=>[l.id,l])), '2026-10-04');
        console.log(JSON.stringify({ids:list.map(x=>x.id),count:attentionCount,safeOv,realOv,zeroOv}));
        """,
    )
    assert got['ids'] == ['real-both', 'safe-ending']
    assert got['count'] == 3
    assert got['safeOv'] is False
    assert got['realOv'] is True
    assert got['zeroOv'] is False


def test_rule_scope_words_partition_complex_conditions_without_dropping_or_repeating(client_modules):
    got = _run_node(
        client_modules,
        """
        const name = (kind, id) => ({s1:'Clinic North',s2:'Clinic South',s3:'Day or Night',r1:'R1',r2:'R2',l1:'Building A',l2:'Room East',a1:'Day duty'}[id] || id);
        const scope = conditions => ({conditions,weekdays:[1],start_time:'08:00',end_time:'12:00'});
        const cases = {
          is_not_rank: {match:'all',conditions:[
            {field:'service_ids',op:'any',values:['s1']},
            {field:'category_ids',op:'is_not',values:['r1']},
          ]},
          clinics_or: {match:'any',conditions:[
            {field:'service_ids',op:'any',values:['s1']},
            {field:'service_ids',op:'any',values:['s2']},
          ]},
          nested_group: {match:'all',conditions:[
            {match:'any',conditions:[
              {field:'service_ids',op:'any',values:['s1']},
              {field:'service_ids',op:'any',values:['s2']},
            ]},
            {field:'location_ids',op:'any',values:['l1']},
            {field:'category_ids',op:'any',values:['r2']},
          ]},
          mixed_or: {match:'any',conditions:[
            {field:'category_ids',op:'any',values:['r2']},
            {field:'service_ids',op:'any',values:['s1']},
          ]},
          punctuation_in_name: {match:'all',conditions:[
            {field:'service_ids',op:'is_not',values:['s3']},
            {field:'location_ids',op:'any',values:['l2']},
          ]},
        };
        const rule = {kind:'restriction',weekdays:[1],start_time:'08:00',end_time:'12:00'};
        const result = Object.fromEntries(Object.entries(cases).map(([key, conditions]) => {
          const full = scope(conditions);
          const sentence = view.ruleSentence(rule,{scope:full},name);
          const who = view.whoShort(full,name,Infinity);
          const where = view.whereShort(full,rule,name);
          return [key, {sentence,who,where}];
        }));
        const plain = [
          [{kind:'min_rest',hours:4},'At least 4 hours rest between duties.'],
          [{kind:'max_hours',hours:8,window:'week'},'At most 8 hours per week.'],
          [{kind:'max_duties',maximum:5,window:'week'},'At most 5 duties per week.'],
          [{kind:'max_consecutive_days',maximum:4},'At most 4 days in a row.'],
          [{kind:'max_consecutive_duty_days',maximum:3,assignment_type_ids:['a1']},'At most 3 days in a row on Day duty.'],
          [{kind:'max_consecutive_weekends',maximum:2},'At most 2 weekends in a row.'],
          [{kind:'supervision_limit',maximum:2},'At most 2 trainees per supervisor.'],
          [{kind:'travel_buffer',minutes:15,from_location_id:'l1',to_location_id:'l2'},'At least 15 minutes to travel from Building A to Room East.'],
          [{kind:'run_length',minimum:2,maximum:5},'Prefer at least 2 and at most 5 working days in a row.'],
          [{kind:'days_off_run',minimum:2},'Prefer days off in blocks of at least 2 days.'],
        ].map(([rule, expected]) => view.ruleSentence(rule,{scope:{}},name)===expected);
        console.log(JSON.stringify({result,plain}));
        """,
    )
    for key, value in got['result'].items():
        assert '08:00–12:00' in value['sentence']
        assert '08:00–12:00' in value['where']
        assert '08:00–12:00' not in value['who']
    assert got['result']['is_not_rank']['who'] == 'except rank R1'
    assert got['result']['is_not_rank']['where'].count('Clinic North') == 1
    assert got['result']['clinics_or']['who'] == 'Everyone'
    assert got['result']['clinics_or']['where'].count('Clinic North') == 1
    assert got['result']['clinics_or']['where'].count('Clinic South') == 1
    assert got['result']['nested_group']['who'] == 'Rank is R2'
    assert got['result']['nested_group']['where'].count('Clinic North') == 1
    assert got['result']['nested_group']['where'].count('Clinic South') == 1
    assert got['result']['nested_group']['where'].count('Building A') == 1
    assert got['result']['mixed_or']['who'] == 'Rank is R2 or Clinic is Clinic North'
    assert got['result']['mixed_or']['where'] == 'Tue · 08:00–12:00'
    assert got['result']['punctuation_in_name']['where'].count('Day or Night') == 1
    assert all(got['plain'])
