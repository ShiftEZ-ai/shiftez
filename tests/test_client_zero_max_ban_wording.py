"""D-242: Zero-maximum rules (max === 0 with min/target unset or 0) read as plain-language
prohibitions across rule sentences, pills, range formatting, catalogue line summaries and
findings, never as numerical zero caps ('at most 0', '≤ 0', 'up to 0').

Runs real compiled web modules in Node (no browser)."""
import json
import re
import subprocess

ZERO_CAP_RE = re.compile(r'(?i)\bat\s+most\s+0\b|\bup\s+to\s+0\b|≤\s*0(?:\b|$)|<=\s*0(?:\b|$)')


def _run_node(client_modules, body: str):
    preamble = (
        "class FakeNode{constructor(tag=''){this.tagName=tag.toUpperCase();this.className='';this.dataset={};this.attrs={};"
        "this.children=[];this.style={setProperty(){}};this.classList={add(){},toggle(){}};}"
        "setAttribute(k,v){this.attrs[k]=String(v);}"
        "getAttribute(k){return this.attrs[k]??null;}"
        "append(...xs){for(const x of xs)if(x!==''&&x!=null)this.children.push(x);}"
        "querySelector(sel){if(sel==='.rl-range')return this.find(n=>n.className==='rl-range');return null;}"
        "find(fn){for(const c of this.children){if(c instanceof FakeNode){if(fn(c))return c;const hit=c.find(fn);if(hit)return hit;}}return null;}"
        "get textContent(){return this.children.map(c=>typeof c==='string'?c:c.textContent).join('');}"
        "set textContent(v){this.children=[String(v)];}}"
        "globalThis.Node=FakeNode;"
        "globalThis.document={cookie:'',addEventListener(){},querySelectorAll(){return [];},"
        "createElement(tag){return new FakeNode(tag);},createTextNode(t){return String(t);}};"
        "globalThis.window=globalThis;globalThis.addEventListener=()=>{};"
        "globalThis.location={hash:''};globalThis.history={pushState(){},replaceState(){}};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});\n"
        f"const cat=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});\n"
        f"const view=await import({json.dumps((client_modules / 'rule_view.js').as_uri())});\n"
        f"const gen=await import({json.dumps((client_modules / 'generated_tables.js').as_uri())});\n"
        f"const findings=await import({json.dumps((client_modules / 'findings.js').as_uri())});\n"
        f"const ui=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        "ui.setWeekStart(6);\n"
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', preamble + body],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_rule_view_zero_max_sentences_pills_ranges_and_non_zero_caps(client_modules):
    got = _run_node(
        client_modules,
        """
        const names = {
          'c-a': 'Senior', 'c-b': 'Junior', 's-1': 'Clinic A', 's-2': 'Clinic B',
          'l-1': 'Main wing', 't-day': 'Day duty', 't-night': 'Night duty',
        };
        const name = (_, id) => names[id] || id;
        const scope = (fields) => ({
          conditions: {
            match: 'all',
            conditions: Object.entries(fields).map(([field, values]) => ({field, op: 'any', values})),
          },
        });

        const zeroSentences = {
          max_participants_plain: view.ruleSentence({kind:'maximum_participants',maximum:0,aggregation:'assignment'},{scope:{}},name),
          max_participants_scoped: view.ruleSentence({kind:'maximum_participants',maximum:0,aggregation:'assignment'},{scope:scope({category_ids:['c-a'],service_ids:['s-1'],assignment_type_ids:['t-day']})},name),
          max_participants_service: view.ruleSentence({kind:'maximum_participants',maximum:0,aggregation:'service'},{scope:scope({service_ids:['s-1']})},name),
          max_participants_overflow: view.ruleSentence({kind:'maximum_participants',maximum:0,overflow_maximum:1,aggregation:'assignment'},{scope:scope({location_ids:['l-1']})},name),
          max_duties: view.ruleSentence({kind:'max_duties',maximum:0,window:'week'},{scope:{}},name),
          max_hours_day: view.ruleSentence({kind:'max_hours',hours:0,window:'day'},{scope:{}},name),
          max_hours_rolling: view.ruleSentence({kind:'max_hours',hours:0,window:'rolling',window_days:14},{scope:{}},name),
          max_consecutive_days: view.ruleSentence({kind:'max_consecutive_days',maximum:0},{scope:{}},name),
          max_consecutive_duty_days: view.ruleSentence({kind:'max_consecutive_duty_days',maximum:0,assignment_type_ids:['t-night']},{scope:{}},name),
          max_consecutive_weekends: view.ruleSentence({kind:'max_consecutive_weekends',maximum:0},{scope:{}},name),
          supervision_limit: view.ruleSentence({kind:'supervision_limit',maximum:0,trainee_category_ids:['c-b']},{scope:{}},name),
          team_lead_zero: view.ruleSentence({kind:'team_lead_requirement',maximum:0},{scope:scope({service_ids:['s-1']})},name),
          quota_duties_max: view.ruleSentence({kind:'block_quota',metric:'duties',comparison:'maximum',amount:0,window_alignment:'calendar_week'},{scope:{}},name),
          quota_hours_max: view.ruleSentence({kind:'block_quota',metric:'scheduled_hours',comparison:'maximum',amount:0,window_alignment:'calendar_week'},{scope:{}},name),
          quota_hours_counted: view.ruleSentence({kind:'block_quota',metric:'scheduled_hours',comparison:'maximum',amount:0,target_amount:0,assignment_type_ids:['t-night'],window_alignment:'calendar_month'},{scope:{}},name),
          quota_units_range: view.ruleSentence({kind:'block_quota',metric:'session_units',comparison:'range',amount:0,maximum_amount:0,window_alignment:'calendar_week'},{scope:{}},name),
          quota_weekends_max: view.ruleSentence({kind:'block_quota',metric:'weekends',comparison:'maximum',amount:0,window_alignment:'calendar_month'},{scope:{}},name),
          run_length_zero: view.ruleSentence({kind:'run_length',maximum:0},{scope:{}},name),
        };

        const nonZeroSentences = {
          max_one_person: view.ruleSentence({kind:'maximum_participants',maximum:1,aggregation:'assignment'},{scope:scope({location_ids:['l-1']})},name),
          max_range_str: view.ruleSentence({kind:'maximum_participants',maximum:'0–3',aggregation:'assignment'},{scope:scope({service_ids:['s-1']})},name),
          quota_range: view.ruleSentence({kind:'block_quota',metric:'duties',comparison:'range',amount:1,maximum_amount:2,window_alignment:'calendar_week'},{scope:{}},name),
          max_hours_pos: view.ruleSentence({kind:'max_hours',hours:12,window:'day'},{scope:{}},name),
        };

        const pills = {
          zero_people: view.limitPill(view.allLimits({rule:{kind:'maximum_participants',maximum:0}})),
          zero_duties: view.limitPill(view.allLimits({rule:{kind:'max_duties',maximum:0}})),
          zero_hours: view.limitPill(view.allLimits({rule:{kind:'max_hours',hours:0}})),
          zero_days: view.limitPill(view.allLimits({rule:{kind:'max_consecutive_days',maximum:0}})),
          zero_weekends: view.limitPill(view.allLimits({rule:{kind:'max_consecutive_weekends',maximum:0}})),
          zero_quota_units: view.limitPill(view.allLimits({rule:{kind:'block_quota',metric:'session_units',comparison:'maximum',amount:0}})),
          zero_quota_range: view.limitPill(view.allLimits({rule:{kind:'block_quota',metric:'duties',comparison:'range',amount:0,maximum_amount:0,target_amount:0}})),
          span_zero_to_three: view.limitPill(view.allLimits({rule:{kind:'maximum_participants',maximum:0},per_person:[{category_ids:['c-a'],amount:3}]})),
          max_one_weekend: view.limitPill(view.allLimits({rule:{kind:'max_consecutive_weekends',maximum:1}})),
          range_one_two: view.limitPill(view.allLimits({rule:{kind:'block_quota',metric:'duties',comparison:'range',amount:1,maximum_amount:2}})),
        };

        const ranges = {
          zero_mand: view.partsText(view.rangeParts(null,{text:'0',level:'mandatory'},null)),
          zero_mand_unit: view.partsText(view.rangeParts(null,{text:'0',level:'mandatory'},null),'people'),
          zero_adv_unit: view.partsText(view.rangeParts(null,{text:'0',level:'high'},null),'duties per calendar week'),
          zero_inh: view.partsText(view.rangeParts(null,{text:'0↰',from:'l0',level:'mandatory'},null)),
          zero_inh_unit: view.partsText(view.rangeParts(null,{text:'0↰',from:'l0',level:'high'},null),'duties per calendar week'),
          zero_min_max: view.partsText(view.rangeParts({text:'0',level:'mandatory'},{text:'0',level:'mandatory'},null),'hours'),
          zero_with_zero_target: view.partsText(view.rangeParts(null,{text:'0',level:'mandatory'},{text:'0',level:'medium'}),'duties'),
          max_one: view.partsText(view.rangeParts(null,{text:'1',level:'mandatory'},null),'duties'),
          min_one_max_two: view.partsText(view.rangeParts({text:'1',level:'mandatory'},{text:'2',level:'mandatory'},null),'duties'),
          copy_mand: view.copyNumbers({kind:'maximum_participants',maximum:0},'mandatory').textContent,
          copy_adv: view.copyNumbers({kind:'maximum_participants',maximum:0},'advisory').textContent,
          node_with_unit: cat.numbersNode({numbers:{max:{value:0,level:'mandatory'}}},undefined,()=>'Everyone · All clinics',undefined,undefined,undefined,'duties per calendar week').textContent,
          node_bare: cat.numbersNode({numbers:{max:{value:0,level:'mandatory'}}},undefined,()=>'Everyone · All clinics').textContent,
          node_inh_unit: cat.numbersNode({numbers:{}},{max:{value:0,level:'high',from:'l0'}},()=>'Everyone · All clinics',undefined,undefined,undefined,'people').textContent,
          line_num_zero: view.lineNumbers({kind:'maximum_participants',maximum:2},{person_id:'p1',amount:0}),
          line_num_pos: view.lineNumbers({kind:'maximum_participants',maximum:2},{person_id:'p1',amount:1}),
          block_zero_text: view.numbersBlock(view.allLimits({rule:{kind:'maximum_participants',maximum:0}}),'per session').textContent,
          block_zero_has_bar: view.numbersBlock(view.allLimits({rule:{kind:'maximum_participants',maximum:0}}),'per session').querySelector('.rl-range') !== null,
        };

        const cause = {
          zero: findings.causeText({cause:{code:'above_limit',required:0,actual:1}}),
          positive: findings.causeText({cause:{code:'above_limit',required:2,actual:3}}),
          against: findings.causeText({cause:{code:'maximum_below_minimum',required:2,possible:0,maximum:{text:'At least 2 here, none allowed by line 2'}}}),
        };

        console.log(JSON.stringify({zeroSentences,nonZeroSentences,pills,ranges,cause}));
        """,
    )

    for key, text in got['zeroSentences'].items():
        assert not ZERO_CAP_RE.search(text), f'{key} rendered zero cap: {text!r}'
    assert got['zeroSentences']['max_participants_plain'] == 'No people per session.'
    assert got['zeroSentences']['max_participants_scoped'] == 'No people with rank Senior on Day duty at Clinic A per session.'
    assert got['zeroSentences']['max_participants_service'] == 'No people at Clinic A per clinic at a time.'
    assert got['zeroSentences']['max_participants_overflow'] == 'Normally no people in Main wing per session.'
    assert got['zeroSentences']['max_duties'] == 'No duties per week.'
    assert got['zeroSentences']['max_hours_day'] == 'No hours per calendar day.'
    assert got['zeroSentences']['max_hours_rolling'] == 'No hours in any 14 days.'
    assert got['zeroSentences']['max_consecutive_days'] == 'No working days.'
    assert got['zeroSentences']['max_consecutive_duty_days'] == 'No Night duty duties.'
    assert got['zeroSentences']['max_consecutive_weekends'] == 'No weekends worked.'
    assert got['zeroSentences']['supervision_limit'] == 'No trainees per supervisor (Junior).'
    assert got['zeroSentences']['team_lead_zero'] == 'No team leads at Clinic A.'
    assert got['zeroSentences']['quota_duties_max'] == 'No duties each week.'
    assert got['zeroSentences']['quota_hours_max'] == 'No planned hours each week.'
    assert got['zeroSentences']['quota_hours_counted'] == 'No planned hours of Night duty each month.'
    assert got['zeroSentences']['quota_units_range'] == 'No session units each week.'
    assert got['zeroSentences']['quota_weekends_max'] == 'No weekends worked each month.'
    assert got['zeroSentences']['run_length_zero'] == 'Prefer no working days.'

    assert got['nonZeroSentences'] == {
        'max_one_person': 'At most 1 person in Main wing per session.',
        'max_range_str': 'At most 0–3 people at Clinic A per session.',
        'quota_range': 'Between 1 and 2 duties each week.',
        'max_hours_pos': 'At most 12 hours per calendar day; a night counts on both days.',
    }

    assert got['pills'] == {
        'zero_people': 'No people',
        'zero_duties': 'No duties',
        'zero_hours': 'No hours',
        'zero_days': 'No days',
        'zero_weekends': 'No weekends',
        'zero_quota_units': 'No session units',
        'zero_quota_range': 'No duties',
        'span_zero_to_three': '≤ 0–3',
        'max_one_weekend': '≤ 1 weekend',
        'range_one_two': '1 – 2 duties',
    }

    assert got['ranges'] == {
        'zero_mand': 'Not allowed · Mandatory',
        'zero_mand_unit': 'No people · Mandatory',
        'zero_adv_unit': 'No duties per calendar week · Advisory · high',
        'zero_inh': 'Not allowed↰ · Mandatory',
        'zero_inh_unit': 'No↰ duties per calendar week · Advisory · high',
        'zero_min_max': 'No hours · Mandatory',
        'zero_with_zero_target': 'No duties · Mandatory',
        'max_one': '≤ 1 duties · Mandatory',
        'min_one_max_two': '1 – 2 duties · Mandatory',
        'copy_mand': 'Not allowed Mandatory',
        'copy_adv': 'Not allowed Advisory',
        'node_with_unit': 'No Mandatory',
        'node_bare': 'Not allowed Mandatory',
        'node_inh_unit': 'No↰ Advisory · high',
        'line_num_zero': 'no people',
        'line_num_pos': 'maximum 1',
        'block_zero_text': 'Minimum—no lower limitMaximumNot allowedno people per sessionTarget—no target',
        'block_zero_has_bar': False,
    }

    assert got['cause']['zero'] == 'More than the rule allows: 1 assigned; none allowed'
    assert got['cause']['positive'] == 'More than the rule allows: 3 assigned; at most 2'
    assert got['cause']['against'] == 'A maximum stands against this minimum: At least 2 here, none allowed by line 2'


def test_catalogue_zero_max_lint_across_every_applicable_entry(client_modules):
    """Catalogue lint: every RULE_CATALOGUE_V2 entry with a max slot (and every workload measure)
    renders a plain-language prohibition — never 'at most 0', '≤ 0', '<= 0', or 'up to 0' — across
    amountWords, numbersText, lineWords, replacedWords, changeWords, and overtimeCapWords."""
    got = _run_node(
        client_modules,
        """
        const ctx = {
          catalogues: {
            categories: [{id:'r1',name:'Rank A'}],
            services: [{id:'s1',name:'Clinic A'}],
            locations: [],
            assignment_types: [{id:'t1',name:'Night shift'}],
            tags: [],
            memberships: [],
          },
        };
        const names = cat.namer(ctx);
        const who = {match:'all',conditions:[{field:'category_ids',op:'any',values:['r1']}]};
        const where = {match:'all',conditions:[{field:'service_ids',op:'any',values:['s1']}]};
        const entries = gen.RULE_CATALOGUE_V2.filter(e => e.numbers && 'max' in e.numbers);
        const samples = [];

        for (const e of entries) {
          const measures = e.measures?.length ? e.measures : [undefined];
          for (const measure of measures) {
            const base = {
              id: 'l-zero',
              who,
              where,
              weekdays: [0, 1, 2, 3, 4],
              start_time: '08:00',
              end_time: '16:00',
              settings: {},
              ...(measure ? {measure, period: {kind: 'calendar_week'}} : {}),
            };
            const variants = [
              ['max_only_mand', {max: {value: 0, level: 'mandatory'}}],
              ['max_only_adv', {max: {value: 0, level: 'high'}}],
              ...('min' in e.numbers ? [['min0_max0', {min: {value: 0, level: 'mandatory'}, max: {value: 0, level: 'mandatory'}}]] : []),
              ...('target' in e.numbers ? [['max0_target0', {max: {value: 0, level: 'mandatory'}, target: {value: 0, level: 'medium'}}]] : []),
            ];
            for (const [label, numbers] of variants) {
              const line = {...base, numbers};
              const broader = {...base, id: 'l-broad', who: null, numbers: {max: {value: 0, level: 'mandatory'}}};
              const inh = {max: {value: 0, level: 'mandatory', from: 'l-broad'}};
              const child = {...base, id: 'l-child', numbers: {}};
              const unit = e.measures && line.numbers.apply ? '' : cat.unitText(e, line, {});
              const aw = cat.amountWords(e, line);
              const awInh = cat.amountWords(e, child, inh);
              const nt = cat.numbersText(line, undefined, cat.appliesWord(e), unit);
              const ntBare = cat.numbersText(line, undefined, cat.appliesWord(e));
              const lw = cat.lineWords(e, line, names, 4, {});
              const rw = cat.replacedWords(e, child, [broader, child], {'l-child': [{replaced_line_id: 'l-broad', numbers: ['max']}]}, {});
              const [, cw] = cat.changeWords(e, {kind: 'added', line}, names, {});
              samples.push({
                id: `${e.id}/${measure || 'default'}/${label}`,
                amount: aw.text,
                amountInh: awInh.text,
                numbersText: nt,
                numbersBare: ntBare,
                lineWords: lw,
                replaced: rw,
                changeWords: cw,
                level: aw.level,
              });
            }
          }
        }

        const pps = gen.RULE_CATALOGUE_V2.find(e => e.id === 'people_per_session');
        const nonZeroPps = cat.amountWords(pps, {id:'l-nz',who,where,weekdays:[0,1,2,3,4,5,6],settings:{},numbers:{max:{value:1,level:'mandatory'}}}).text;
        const rangePps = cat.amountWords(pps, {id:'l-rg',who,where,weekdays:[0,1,2,3,4,5,6],settings:{},numbers:{min:{value:1,level:'mandatory'},max:{value:2,level:'mandatory'}}}).text;
        const overtimeZero = cat.overtimeCapWords(0);
        const overtimeOne = cat.overtimeCapWords(1);
        console.log(JSON.stringify({entryIds: entries.map(e => e.id), samples, nonZeroPps, rangePps, overtimeZero, overtimeOne}));
        """,
    )

    assert len(got['entryIds']) >= 8, got['entryIds']
    assert 'people_per_session' in got['entryIds']
    assert 'workload_limit' in got['entryIds']
    assert 'supervision' in got['entryIds']
    assert 'days_in_a_row' in got['entryIds']
    assert 'weekends_in_a_row' in got['entryIds']

    for row in got['samples']:
        for field in ('amount', 'amountInh', 'numbersText', 'numbersBare', 'lineWords', 'replaced', 'changeWords'):
            text = row[field]
            assert text, f"{row['id']}.{field} was empty"
            assert not ZERO_CAP_RE.search(text), f"{row['id']}.{field} rendered zero cap: {text!r}"
        # Scope and timing stay intact in summary lines.
        assert 'Rank A' in row['lineWords'] and 'Clinic A' in row['lineWords'] and '08:00–16:00' in row['lineWords'], row['lineWords']
        if row['id'].endswith('/max_only_adv'):
            assert 'Advisory · high' in row['lineWords'], row['lineWords']
        else:
            assert 'Mandatory' in row['lineWords'], row['lineWords']

    assert got['nonZeroPps'] == 'at most 1 person per session'
    assert got['rangePps'] == 'between 1 and 2 people per session'
    assert got['overtimeZero'] == 'No overtime duties in this period'
    assert got['overtimeOne'] == 'At most 1 overtime duty in this period'


def test_a_rule_about_some_people_says_which(client_modules):
    """Ranks by name, any other limit in brackets; all of them, or counted (`short`) beside the Who column that lists them."""
    tag = '00000000-0000-4000-8000-00000000000a'
    any_of = lambda field, *values, op='any': {'field': field, 'op': op, 'values': list(values)}
    cases = {
        'one': [any_of('category_ids', 'r1')], 'two': [any_of('category_ids', 'r1', 'r2')],
        'three': [any_of('category_ids', 'r1', 'r2', 'r3'), any_of('service_ids', 'a', 'b', 'c')],
        'gone': [any_of('category_ids', 'r1', 'deleted')], 'all_gone': [any_of('category_ids', 'deleted')],
        'person': [any_of('person_ids', 'p')], 'programme': [any_of('programme_ids', 'g')],
        'tag': [any_of('tags', tag)], 'old_tag': [any_of('tags', 'teaching')],
        'mixed': [any_of('category_ids', 'r1', 'r2'), any_of('programme_ids', 'g')],
        'except': [any_of('category_ids', 'r1', 'r2', op='none'), any_of('service_ids', 'a')],
        'place': [any_of('service_ids', 'a')], 'nobody_named': [],
    }
    got = _run_node(client_modules, """
        const names={r1:'R1',r2:'R2',r3:'R3',a:'North',b:'South',c:'West',p:'Dr. Fictional',g:'Teaching year','%s':'#senior'};
        const name=(_,id)=>names[id]||ui.labelOf(undefined);
        const say=short=>Object.fromEntries(Object.entries(%s).map(([key,conditions])=>[key,view.ruleSentence(
          {kind:'minimum_cover',minimum:2},{scope:{conditions:{match:'all',conditions}}},name,short)]));
        console.log(JSON.stringify([say(false),say(true)]));
    """ % (tag, json.dumps(cases)))
    full = {
        'one': 'with rank R1 per session', 'two': 'with rank R1 & R2 per session', 'three': 'with rank R1, R2 & R3 at North, South & West',
        'gone': 'with rank R1 & Unavailable record per session', 'all_gone': 'with rank Unavailable record per session',
        'person': '(Person is Dr. Fictional) per session', 'programme': '(Programme is Teaching year) per session',
        'tag': '(Tag is #senior) per session', 'old_tag': '(Tag is teaching) per session',
        'mixed': '(Rank is any of R1, R2 · Programme is Teaching year) per session',
        'except': '(except rank R1, R2 · Clinic is North) per session', 'place': 'at North', 'nobody_named': 'per session',
    }
    short = {**full, 'three': 'with rank R1, R2 +1 at North, South +1', 'person': '(Dr. Fictional) per session',
             'programme': '(Teaching year) per session', 'tag': '(#senior) per session', 'old_tag': '(teaching) per session',
             'mixed': '(2 ranks · Teaching year) per session', 'except': '(except 2 ranks · North) per session'}
    assert got == [{key: f'At least 2 people {words}.' for key, words in want.items()} for want in (full, short)]
