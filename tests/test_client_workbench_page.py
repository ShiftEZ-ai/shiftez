"""The new Schedule's open view and the page's own state (the real compiled wb_page.ts in Node): a change made by the
page's controls reaches the view alone, and never takes along an option the page cannot say."""
import json
import subprocess

import pytest

from .test_client_saves_take_turns import store


def carry(client_modules, view, before, after):
    script = (f"const v=await import({json.dumps((client_modules / 'wb_view.js').as_uri())});"
              f"const m=await import({json.dumps((client_modules / 'wb_page.js').as_uri())});"
              "const [a,b,c]=JSON.parse(process.argv[1]),full=x=>v.withDefaults(v.scheduleDefaults(),x);"
              "console.log(JSON.stringify(m.carry(full(a),full(b),full(c))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([view, before, after])],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_a_change_on_the_page_leaves_every_other_option(client_modules):
    view = {'layout': 'board', 'open': 'trouble', 'closed': 'marks', 'group': 'service', 'colour': 'type'}
    out = carry(client_modules, view, {'group': 'service'}, {'group': 'location'})
    assert (out['group'], out['layout'], out['open'], out['closed']) == ('location', 'board', 'trouble', 'marks')


def test_a_resized_heading_keeps_the_other_sizes(client_modules):
    view = {'size': {'density': 'roomy', 'text': 15, 'column': 200, 'head': None, 'row': 'fit'}}
    size = {'density': 'cosy', 'text': None, 'column': 200, 'head': None, 'row': 'fit'}
    out = carry(client_modules, view, {'size': size}, {'size': {**size, 'head': 320}})
    assert out['size'] == {'density': 'roomy', 'text': 15, 'column': 200, 'head': 320, 'row': 'fit'}


def test_a_group_toggled_by_hand_turns_the_views_own_rule_round(client_modules):
    # Only groups with a problem open: B is drawn closed. Opening B, then closing A, are two changes by hand.
    opened = carry(client_modules, {'open': 'trouble'}, {'flipped': ['B']}, {'flipped': []})
    assert (opened['open'], opened['flipped']) == ('trouble', ['B'])
    closed = carry(client_modules, {'open': 'trouble', 'flipped': ['B']}, {'flipped': []}, {'flipped': ['A']})
    assert sorted(closed['flipped']) == ['A', 'B']
    # And back: closing B again leaves nothing changed by hand.
    back = carry(client_modules, {'open': 'trouble', 'flipped': ['B']}, {'flipped': []}, {'flipped': ['B']})
    assert back['flipped'] == []


def test_only_a_shape_todays_grids_cannot_draw_leaves_them(client_modules):
    """The Week grid keeps names on a duty's rows, and today's table keeps the counts and codes it can already draw."""
    shapes = {
        'week': {},
        'week by place': {'group': 'location', 'then': 'type'},
        'counts by service': {'rows': 'service', 'group': 'none', 'cells': 'counts'},
        'month': {'layout': 'month', 'rows': 'rank'},
        'names by service': {'rows': 'service'},
        'names by weekday': {'columns': 'weekday'},
        'by status': {'group': 'status'},
        'counts by time of day': {'rows': 'service', 'columns': 'part', 'cells': 'counts'},
    }
    script = (f"const v=await import({json.dumps((client_modules / 'wb_view.js').as_uri())});"
              f"const m=await import({json.dumps((client_modules / 'wb_schedule.js').as_uri())});"
              "console.log(JSON.stringify(Object.entries(JSON.parse(process.argv[1]))"
              ".filter(([,x])=>m.isMatrix(v.withDefaults(v.scheduleDefaults(),x))).map(([k])=>k)));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(shapes)],
                         capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(out.stdout) == ['names by service', 'names by weekday', 'by status', 'counts by time of day']


@pytest.mark.parametrize('views', ['read', 'failed'])
def test_opening_the_view_asks_for_no_second_draw(client_modules, views):
    """Issue 5333: the views' first read said "the view changed" while the page was still opening it. The page then drew a
    second time beside the first, without what Home had read, and could wait for the list of rotas. What opens is part of
    the draw that opens it; only a later change asks for another."""
    page = json.dumps((client_modules / 'wb_schedule.js').as_uri())
    got = store(client_modules, f"const w=await import({page}),v=await import({json.dumps((client_modules / 'wb_view.js').as_uri())});" + r"""
let draws=0,shown=v.toSaved('schedule',v.scheduleDefaults()).definition;
// A view the link names and the list has not: it is asked for again, and that read may fail.
""" + ("const answer=globalThis.fetch;globalThis.fetch=async(url,o)=>String(url).includes('/api/table-views')?reply(500,{error:{code:'INTERNAL_ERROR',message:'No'}}):answer(url,o);" if views == 'failed' else '') + r"""
const view=await w.openSchedule({planner:true,asked:'not-listed',state:{read:()=>shown,show:d=>{shown=d;},opened(){}},redraw:()=>{draws++;},address(){},visited:false,link:null});
await new Promise(go=>setTimeout(go,50));const opening=draws;
view.store.change(x=>{x.group='rank';});
console.log(JSON.stringify({opening,failed:!!view.store.error,change:draws-opening,group:view.view.group}));""")
    assert got == {'opening': 0, 'failed': views == 'failed', 'change': 1, 'group': 'rank'}
