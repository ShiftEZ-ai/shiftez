"""The views of the new Schedule and Rules are today's saved views: what they save the server accepts, what was saved
before opens the same, and no combination of rows, columns and groups is one the server refuses."""
import json

from packages.contracts import schemas as s

from .test_client_autoschedule_live import node

LAYOUTS = ['grid', 'people', 'hours', 'month', 'year', 'coverage', 'board', 'list']


def accepted(definitions):
    """Each definition as the server stores and returns it."""
    return [s.TableViewInput.model_validate({'table_key': 'rule-tree' if d.get('rules') else 'planner', 'name': 'Synthetic', 'definition': d})
            .definition.model_dump(mode='json') for d in definitions]


def test_every_view_that_can_be_made_is_saved_and_opens_the_same(client_modules, tmp_path):
    made = node(client_modules, 'wb_view.js', f"const layouts={json.dumps(LAYOUTS)};" + """
      const views=[...m.scheduleBuiltIns(true),...m.scheduleBuiltIns(false)].map(b=>['schedule',b.view]);
      for(const b of m.rulesBuiltIns())views.push(['rules',b.view]);
      const dims=['none','type','service','location','person','rank','programme','tag','team','part','status','date','duty'],times=['day','week','weekday','month'];
      for(const l of layouts)for(const r of dims)for(const c of [...times,...dims.slice(1)]){const v=m.scheduleDefaults();m.setLayout(v,l);m.setAxis(v,'rows',r);m.setAxis(v,'columns',c);m.setAxis(v,'group','service');m.setAxis(v,'then','type');views.push(['schedule',v]);}
      for(const r of ['day','3days','week','2weeks','month','custom'])for(const l of layouts){const v=m.scheduleDefaults();m.setLayout(v,l);m.setRange(v,r);views.push(['schedule',v]);}
      const full=m.scheduleDefaults();Object.assign(full,{status:['open','away'],teamRows:0,hiddenGroups:['a'],monthShow:'rows',colourRules:[{hue:'violet',when:{match:'all',conditions:[{field:'service_ids',op:'any',values:['00000000-0000-4000-8000-000000000001']}]}}],
        palette:{type:{'00000000-0000-4000-8000-000000000001':{hue:'pink',icon:'star'}}}});full.size.text=13;full.bench.width=300;full.layers.onlyDiff=false;full.totalForm='bar';full.totalNumber='left';views.push(['schedule',full]);
      const seen=new Set(),out=[];for(const [page,v] of views){const k=page+m.canonical(v);if(seen.has(k))continue;seen.add(k);const saved=m.toSaved(page,v);out.push({page,view:v,definition:m.withExtra(page,saved.definition,{...saved.extra,icon:'star',locked:true})});}
      console.log(JSON.stringify(out));""")
    assert len(made) > 300
    stored = accepted([x['definition'] for x in made])
    back = tmp_path / 'views.json'  # too long for a command line
    back.write_text(json.dumps([{**x, 'definition': d} for x, d in zip(made, stored)]), encoding='utf-8')
    different = node(client_modules, 'wb_view.js', f"const all=JSON.parse((await import('node:fs')).readFileSync({json.dumps(str(back))},'utf8'));" + """
      console.log(JSON.stringify(all.map(x=>[m.fromSaved(x.page,x.definition,m.extraOf(x.page,x.definition)),x.view]).filter(([a,b])=>m.canonical(a)!==m.canonical(b))));""")
    assert [{k: (a[k], b[k]) for k in b if a[k] != b[k]} for a, b in different] == []


OLD = [
    {'layout': 'table', 'planner': {'mode': 'week', 'search': 'clinic', 'range': '2weeks', 'density': 'compact', 'colour_by': 'service'}},
    {'layout': 'table', 'planner': {'mode': 'person', 'range': 'month', 'group_by': 'rank'}},
    {'layout': 'table', 'planner': {'mode': 'week', 'only_open': True, 'only_issues': True}},
    {'layout': 'table', 'planner': {'mode': 'list', 'range': 'custom', 'days': 40}, 'hidden': ['x'], 'order': ['a', 'b'], 'widths': {'date': 120}},
    {'layout': 'table', 'planner': {'mode': 'week', 'range': 'day', 'time_window': {'start': '07:00', 'end': '19:00'}, 'weekdays': [0, 2, 4]}},
    {'layout': 'table', 'planner': {'mode': 'month', 'colour_by': 'tag', 'colour_tags': ['00000000-0000-4000-8000-000000000001']}, 'conditions': {'match': 'any', 'conditions': [{'field': 'service_ids', 'values': ['a']}, {'field': 'tags', 'values': ['b'], 'op': 'none'}]}},
]


def test_a_view_saved_by_todays_schedule_keeps_what_it_says(client_modules):
    old = accepted(OLD)
    now = node(client_modules, 'wb_view.js', f"const old={json.dumps(old)};" + """
      console.log(JSON.stringify(old.map(d=>{const v=m.fromSaved('schedule',d);return {view:v,again:m.toSaved('schedule',v)};})));""")
    again = accepted([x['again']['definition'] for x in now])
    for was, x, saved in zip(old, now, again):
        planner = saved['planner']
        if was['planner']['mode'] == 'month':  # today's page saves Month as a week view over a month
            was = {**was, 'planner': {**was['planner'], 'mode': 'week', 'range': 'month'}}
        for key, value in was['planner'].items():
            if value is not None and key not in ('only_open', 'only_issues'):
                assert planner.get(key) == value, (key, value, planner.get(key))
        assert saved.get('conditions') == was.get('conditions')
    assert set(now[2]['view']['status']) == {'open', 'breaks'} and again[2]['planner']['only_open'] is True
    assert now[3]['view']['columnsShown']['hidden'] == ['x'] and again[3]['widths'] == {'date': 120}


def test_an_axis_is_never_on_two_sides(client_modules):
    out = node(client_modules, 'wb_view.js', """
      const bad=[];const dims=['type','service','location','person','rank'];
      for(const a of dims)for(const b of dims)for(const slot of ['rows','columns','group','then']){const v=m.scheduleDefaults();m.setAxis(v,'group',a);m.setAxis(v,'rows',b);m.setAxis(v,slot,a);
        const used=[v.rows,v.columns,v.group,v.then].filter(x=>x!=='none'&&x!=='day');if(new Set(used).size!==used.length||(slot==='rows'||slot==='columns')&&v[slot]!==a)bad.push([a,b,slot,used,v[slot]]);}
      const v=m.scheduleDefaults(),before=m.canonical(v);m.setLayout(v,'people');m.setLayout(v,'grid');
      console.log(JSON.stringify({bad,back:[v.rows,v.columns,v.group,v.range],was:JSON.parse(before)}));""")
    assert out['bad'] == []
    assert out['back'] == [out['was'][k] for k in ('rows', 'columns', 'group', 'range')]
