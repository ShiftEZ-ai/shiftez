"""What an export of the new Schedule draws (the real compiled wb_page.ts in Node): a view of its own, made from the open
tab or a saved view, while the tab keeps its view, its unsaved changes and its lock."""
import json
import subprocess


def run(client_modules, body, *args):
    script = (f"const v=await import({json.dumps((client_modules / 'wb_view.js').as_uri())});"
              f"const m=await import({json.dumps((client_modules / 'wb_page.js').as_uri())});"
              "const full=x=>v.withDefaults(v.scheduleDefaults(),x),args=JSON.parse(process.argv[1]);" + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(args)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def paper(client_modules, start, before, after):
    return run(client_modules, "console.log(JSON.stringify(m.paperView(...args.map(full))));", start, before, after)


def test_another_layout_keeps_what_is_filtered_and_takes_the_pages_own_axes(client_modules):
    # People by rank as a table of data: the same quick filters, and nobody the view hides comes back.
    out = paper(client_modules, {'layout': 'people', 'rows': 'person', 'group': 'rank', 'cells': 'codes', 'status': ['away', 'overtime'], 'hiddenGroups': ['r1'], 'range': '2weeks'},
                {'layout': 'people', 'rows': 'person', 'group': 'rank', 'cells': 'codes', 'range': '2weeks'}, {'layout': 'list', 'range': '2weeks'})
    assert (out['layout'], out['range'], out['status'], out['group'], out['hiddenGroups']) == ('list', '2weeks', ['away', 'overtime'], 'rank', ['r1'])
    # A Month tab once left with people as rows prints a week as the Week grid.
    out = paper(client_modules, {'layout': 'month', 'range': 'month', 'rows': 'person', 'cells': 'codes'}, {'layout': 'month', 'range': 'month'}, {'range': 'custom', 'days': 14})
    assert (out['layout'], out['range'], out['days'], out['rows'], out['cells']) == ('grid', 'custom', 14, 'duty', 'names')


def test_groups_of_another_kind_have_none_hidden_and_the_views_own_folds_stay(client_modules):
    out = paper(client_modules, {'group': 'type', 'hiddenGroups': ['t1'], 'open': 'trouble', 'flipped': ['A']}, {'group': 'type'}, {'group': 'location', 'flipped': ['B']})
    assert (out['hiddenGroups'], out['open'], out['flipped']) == ([], 'trouble', ['A'])


def test_an_export_never_changes_the_tab(client_modules):
    got = run(client_modules, """
      const tab=full({status:['away'],hiddenGroups:['x']});let state=v.toSaved('schedule',tab).definition,writes=0,shows=0;
      const store={view:tab,meta:{id:'week',locked:true,builtin:true},on:()=>()=>{},find:()=>'other',open:()=>{writes++;},change:()=>{writes++;return false;}};
      const page=new m.PageView(store,{read:()=>state,show:d=>{state=d;shows++;},opened(){}},()=>{});page.settle(true);
      const at=x=>{state=v.toSaved('schedule',full(x)).definition;page.settle();page.keep();return [page.view.layout,page.view.range,page.view.status,page.view.hiddenGroups];},out=[],before=state;
      page.lend();out.push(at({range:'2weeks'}),at({layout:'month',range:'month'}));
      state=before;page.lend(null,true);out.push(at({}));
      const saved=v.toSaved('schedule',full({layout:'board',status:['locked']}));state=saved.definition;
      page.lend(v.withExtra('schedule',saved.definition,saved.extra));out.push(at({}));
      state=before;page.giveBack();page.settle();
      console.log(JSON.stringify({out,writes,shows,same:page.view===tab}));""")
    assert got['out'] == [['grid', '2weeks', ['away'], ['x']], ['month', 'month', ['away'], ['x']], ['grid', 'week', [], []], ['board', 'week', ['locked'], []]]
    assert (got['writes'], got['shows'], got['same']) == (0, 1, True)
