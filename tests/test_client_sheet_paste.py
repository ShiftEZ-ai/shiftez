"""Paste from Excel in the compiled client: a blank leaves the saved value alone, nothing is replaced unseen, and two
lines for one record are said, not guessed."""
import json
import subprocess

import pytest

from .test_client_bulk_change_form import FORM
from .test_client_read_recovery import run

FIELDS = {
    "pager": {"key": "pager", "label": "Pager", "kind": "text", "editable": True, "maxLength": 40},
    "until": {"key": "until", "label": "Last day", "kind": "date", "editable": True, "lastDay": True},
    "tags": {"key": "tags", "label": "Tags", "kind": "multi", "editable": True,
             "choices": [{"value": "t1", "label": "#north"}, {"value": "t2", "label": "#south"}]},
    "leads": {"key": "leads", "label": "Leads", "kind": "toggle", "editable": True},
    "name": {"key": "name", "label": "Name", "kind": "text", "editable": True, "required": True},
}
SAVED = {"pager": "100", "until": "2026-11-01", "tags": ["t1"], "leads": True, "name": "Synthetic person"}


def node(client_modules, module, expression, payload):
    script = (f"globalThis.document={{cookie:''}};const m=await import({json.dumps((client_modules / module).as_uri())});"
              f"const input=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));")
    out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(payload)],
                         capture_output=True, text=True, check=True, timeout=30)
    return json.loads(out.stdout)


def sheet_says(client_modules, expression, payload, expected):
    """The same for sheet.js, which needs a page to load."""
    run(client_modules, f"const m=await mod('sheet.js'),input={json.dumps(payload)};"
                        f"assert.deepEqual(JSON.parse(JSON.stringify({expression})),{json.dumps(expected)});")


def paste(client_modules, lines, fields, *, clear=False):
    """`lines`: (record, cells) as they were matched; the answer names each edit by record and field."""
    rows = {rid: {"id": rid, "revision": 1, **SAVED} for rid, _ in lines if rid}
    return node(client_modules, "sheet_paste.js",
                "(()=>{const r=m.lineEdits(input.lines.map(([id,cells])=>({cells,row:input.rows[id]})),"
                "input.fields.map((field,cell)=>({field,cell})),input.clear,"
                "(row,key,v)=>JSON.stringify(row[key]??null)!==JSON.stringify(v??null));"
                "return {edits:r.edits.map(e=>[e.row.id,e.key,e.value]),cleared:r.cleared,blanks:r.blanks,clashes:[...r.clashes]};})()",
                {"lines": lines, "rows": rows, "fields": [FIELDS[key] for key in fields], "clear": clear})


@pytest.mark.parametrize("key, empty", [("pager", None), ("until", None), ("tags", []), ("leads", False)])
def test_a_blank_keeps_the_saved_value_unless_clearing_is_chosen(client_modules, key, empty):
    for blank in ("", "  "):
        kept = paste(client_modules, [("a", [blank])], [key])
        assert (kept["edits"], kept["cleared"], kept["blanks"]) == ([], 0, 1)
    chosen = paste(client_modules, [("a", [""])], [key], clear=True)
    assert (chosen["edits"], chosen["cleared"]) == ([["a", key, empty]], 1)


def test_a_required_value_is_never_cleared(client_modules):
    assert paste(client_modules, [("a", [""])], ["name"], clear=True)["edits"] == []


def test_a_sheet_with_blanks_changes_only_the_filled_cells(client_modules):
    lines = [(f"r{n}", [str(200 + n) if n < 25 else ""]) for n in range(40)]
    kept = paste(client_modules, lines, ["pager"])
    assert (len(kept["edits"]), kept["blanks"], kept["cleared"]) == (25, 15, 0)
    chosen = paste(client_modules, lines, ["pager"], clear=True)
    assert (len(chosen["edits"]), chosen["cleared"]) == (40, 15)


def test_two_lines_that_differ_change_nothing_and_both_are_named(client_modules):
    lines = [("a", ["31/12/2026"]), ("b", ["31/12/2026"]), ("a", ["30/06/2027"])]
    result = paste(client_modules, lines, ["until"])
    assert result["edits"] == [["b", "until", "2027-01-01"]]
    assert result["clashes"] == [[0, "Last day: 31/12/2026 or 30/06/2027"], [2, "Last day: 31/12/2026 or 30/06/2027"]]
    # Also when one of them is what is saved already (31 October): the other is not taken in silence.
    saved = paste(client_modules, [("a", ["31/12/2026"]), ("a", ["31/10/2026"])], ["until"])
    assert saved["edits"] == [] and len(saved["clashes"]) == 2


def test_two_lines_that_agree_or_complete_each_other_are_one_change(client_modules):
    assert paste(client_modules, [("a", ["200"]), ("a", ["200"])], ["pager"]) == {
        "edits": [["a", "pager", "200"]], "cleared": 0, "blanks": 0, "clashes": []}
    both = paste(client_modules, [("a", ["200", ""]), ("a", ["", "31/12/2026"])], ["pager", "until"])
    assert both["edits"] == [["a", "pager", "200"], ["a", "until", "2027-01-01"]] and not both["clashes"]
    # With clearing chosen the blank is a value of its own, so the two lines differ.
    assert len(paste(client_modules, [("a", ["200"]), ("a", [""])], ["pager"], clear=True)["clashes"]) == 2


@pytest.mark.parametrize("saved, pasted, value, drawn, left, shown", [
    ("100", True, "200", True, None, True),     # replaces a saved value
    ("100", True, None, True, None, True),      # clears one
    (None, True, "200", False, None, True),     # on a row that is not drawn
    (None, True, "200", True, {"lines": 1, "columns": 0}, True),   # a line had no row
    (None, True, "200", True, {"lines": 0, "columns": 0, "clashes": 2}, True),  # two lines for one record
    (None, True, "200", True, None, False),     # into an empty cell in sight: one step, as before
    ("100", False, "200", True, None, False),   # typed in the cell, not pasted
])
def test_preview_opens_for_what_a_paste_did_out_of_sight(client_modules, saved, pasted, value, drawn, left, shown):
    sheet_says(client_modules,
               "m.stageReview(new Map([['a',{row:{id:'a',pager:input.saved},cells:new Map([['pager',input.value]]),"
               "pasted:new Set(input.pasted?['pager']:[])}]]),new Set(input.drawn?['a']:[]),input.left??undefined)",
               {"saved": saved, "pasted": pasted, "value": value, "drawn": drawn, "left": left}, shown)


@pytest.mark.parametrize("lines, at, rows, landed, outside", [
    (150, 0, 150, 150, 0),    # every row, also those not drawn yet
    (150, 0, 100, 100, 50),
    (150, 90, 240, 150, 0),   # begun in the middle
    (150, 200, 240, 40, 110),
])
def test_every_pasted_line_has_a_row_or_is_counted(client_modules, lines, at, rows, landed, outside):
    sheet_says(client_modules, "m.landing(input.block,{r:input.at,c:1},input.rows,3)",
               {"block": [[f"v{n}"] for n in range(lines)], "at": at, "rows": rows},
               {"cells": [{"r": at + n, "c": 1, "text": f"v{n}"} for n in range(landed)],
                "outside": {"lines": outside, "columns": 0}})


def test_columns_beyond_the_table_are_counted_and_blank_ones_are_not(client_modules):
    # The blank line below the list left nothing out; the one with a value did.
    sheet_says(client_modules, "m.landing(input,{r:0,c:1},2,3)",
               [["a", "b", "c", "", "d"], ["a", "b", "c", "", ""], ["", "", ""], ["e"]],
               {"cells": [{"r": r, "c": c, "text": text} for r in (0, 1) for c, text in ((1, "a"), (2, "b"))],
                "outside": {"lines": 1, "columns": 2}})


SHEET = FORM + r"""{
const {sheetGrid,stagedItems}=await mod('sheet.js');
answer=()=>json({items:sent.at(-1).items.map((i,index)=>({index,target_id:i.target_id,result:'ready',before:{title:null},after:{title:i.changes[0].value}})),
  counts:{ready:sent.at(-1).items.length},groups:[],source_fingerprint:'f'});
const sheet=(rows,columns=['title','staff_number'])=>{const grid=sheetGrid({collection:'people',table:'people',rows,columns,refresh(){}});main.append(grid);return grid;};
const people=n=>Array.from({length:n},(_,i)=>({id:'p'+i,revision:1,display_name:`Staff ${String(i).padStart(3,'0')}(test)`,title:null,staff_number:null}));
const drawn=grid=>grid.querySelector('tbody').querySelectorAll('tr');
const cellOf=(grid,r,c)=>drawn(grid)[r].querySelectorAll('td')[c];
const fire=(cell,type,init={})=>{const e=Object.assign(new Event(type,{bubbles:true,cancelable:true}),init);
  Object.defineProperty(e,'target',{value:cell});cell.dispatchEvent(e);};  // the fake page would name the table
const pasteAt=(grid,r,c,text)=>{fire(cellOf(grid,r,c),'focusin');fire(cellOf(grid,r,c),'paste',{clipboardData:{getData:()=>text}});};
const lines=n=>Array.from({length:n},(_,i)=>'T'+i).join('\n')+'\n';
const titles=()=>stagedItems('people').items.map(i=>[i.target_id,i.changes.find(c=>c.field==='title')?.value]);
const bar=grid=>grid.querySelector('.stage-bar');
"""


def test_a_paste_fills_the_rows_that_are_not_drawn_and_preview_shows_them_all(client_modules):
    """A list in an order of its own (filtered, sorted): the values follow that order, past the drawn hundred."""
    run(client_modules, SHEET + r"""
const rows=people(150).reverse(),grid=sheet(rows);assert.equal(drawn(grid).length,100);
pasteAt(grid,0,1,lines(150));
assert.deepEqual(titles(),rows.map((r,i)=>[r.id,'T'+i]));
assert.match(bar(grid).textContent,/150 changes in 150 rows/);assert.doesNotMatch(bar(grid).textContent,/no row here/);
bar(grid).querySelectorAll('button').find(b=>b.textContent==='Preview 150 changes').click();await settle();
assert.equal(sent.at(-1).items.length,150);assert.match(document.body.textContent,/nothing saved yet/);
assert.doesNotMatch(document.body.textContent,/Not pasted/);
}""")


def test_lines_and_columns_without_a_place_are_named_in_the_bar_and_in_preview(client_modules):
    run(client_modules, SHEET + r"""
const rows=people(120),grid=sheet(rows);
pasteAt(grid,20,1,Array.from({length:150},(_,i)=>`T${i}\t${1000+i}\tmore`).join('\n')+'\n');
assert.deepEqual(titles(),rows.slice(20).map((r,i)=>[r.id,'T'+i]));
const said=/50 lines have no row here · 1 column is outside this table/;assert.match(bar(grid).textContent,said);
bar(grid).querySelectorAll('button').find(b=>b.textContent==='Preview 200 changes').click();await settle();
assert.match(document.body.textContent,new RegExp('Not pasted: '+said.source));
// The next paste starts clean: nothing is left of the note once no pasted value is staged.
pasteAt(grid,20,1,'');assert.match(bar(grid).textContent,said);
const discard=bar(grid).querySelectorAll('button').find(b=>b.textContent==='Discard…');discard.click();discard.click();
assert.deepEqual(titles(),[]);
pasteAt(grid,0,1,lines(1));assert.match(bar(grid).textContent,/1 change in 1 row/);assert.doesNotMatch(bar(grid).textContent,/no row here/);
}""")


def test_a_small_paste_into_empty_cells_in_sight_saves_in_one_step(client_modules):
    """A row further down needs Preview only until it is drawn."""
    run(client_modules, SHEET + r"""
const button=grid=>bar(grid).querySelectorAll('button').at(-1).textContent;
const grid=sheet(people(150));pasteAt(grid,0,1,lines(3));assert.equal(button(grid),'Save 3 changes');
pasteAt(grid,98,1,lines(4));assert.equal(button(grid),'Preview 7 changes');
grid.querySelectorAll('button').find(b=>b.textContent==='Show 50 more').click();
assert.equal(drawn(grid).length,150);assert.equal(button(grid),'Save 7 changes');
}""")


def test_copying_everything_copies_the_whole_list_and_says_how_many(client_modules):
    """Ctrl A, Ctrl C on 240 rows with 100 drawn: all of them, in the list's order. A smaller selection stays what it is."""
    run(client_modules, SHEET + r"""
const rows=people(240).reverse(),grid=sheet(rows);assert.equal(drawn(grid).length,100);
const key=(r,c,init)=>fire(cellOf(grid,r,c),'keydown',init);
const copy=()=>{let text='';fire(cellOf(grid,0,0),'copy',{clipboardData:{setData:(_,t)=>{text=t;}}});
  return text.trimEnd().split('\n').map(l=>l.split('\t')[0]);};
fire(cellOf(grid,0,0),'focusin');key(0,0,{key:'a',ctrlKey:true});
assert.deepEqual(copy(),rows.map(r=>r.display_name));assert.match(document.body.textContent,/240 rows copied/);
key(0,0,{key:'ArrowUp',ctrlKey:true});key(0,0,{key:'ArrowLeft',ctrlKey:true});key(0,0,{key:'ArrowDown',shiftKey:true});
assert.deepEqual(copy(),rows.slice(0,2).map(r=>r.display_name));assert.match(document.body.textContent,/2 rows copied/);
}""")


WINDOW = FORM + r"""{
// The fake page reads button[type=submit] as any button.
const plain=N.prototype.matches;N.prototype.matches=function(s){return s==='button[type=submit]'?this.tagName==='BUTTON'&&this.getAttribute('type')==='submit':plain.call(this,s);};
const {pasteDialog,fold}=await mod('sheet_paste.js'),{pasteLayout}=await mod('sheet_mapping.js');
const me={identity_id:'owner',roles:['coordinator'],organisation:{id:'org'},department:{id:'dept'}};
const scope={collection:'people',me,read:async()=>[]};
const fields=[{key:'staff_number',label:'Staff number',kind:'text',editable:false},{key:'pager',label:'Pager',kind:'text',editable:true}];
let staged=[],reviewed=[];
const rows=['1','2','3'].map(n=>({id:'p'+n,revision:1,staff_number:n,pager:'10'+n}));
const add={fields:[{...fields[1],required:true}],create:async items=>{reviewed=items;}};
pasteDialog({scope,fields,add,noun:['person','people'],title:r=>'Person '+r.staff_number,candidates:async()=>rows,text:(r,k)=>String(r[k]??''),
  differs:(r,k,v)=>(r[k]??null)!==(v??null),stage:list=>{staged=list.map(e=>[e.row.id,e.value]);}});
await settle();const dialog=document.querySelector('form'),stage=()=>dialog.querySelector('button[type=submit]');
const startPaste=async text=>{const box=dialog.querySelector('textarea');box.value=text;box.dispatchEvent(new Event('input',{bubbles:true}));await tick(150);await settle();};
const fill=async text=>{await startPaste(text);await until(()=>!dialog.textContent.includes('Checking saved columns'));};
const send=async()=>{dialog.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();};
"""


def test_the_paste_window_leaves_a_saved_value_under_a_blank_cell(client_modules):
    run(client_modules, WINDOW + r"""
await fill('Staff number\tPager\n1\t201\n2\t\n3\t203\n');
assert.equal(stage().textContent,'Stage 2 changes');
await send();assert.deepEqual(staged,[['p1','201'],['p3','203']]);
}""")


def test_the_paste_window_clears_only_when_told_and_counts_it(client_modules):
    run(client_modules, WINDOW + r"""
await fill('Staff number\tPager\n1\t201\n2\t\n');
const box=dialog.querySelectorAll('input').find(i=>i.getAttribute('name')==='Blank cells clear the value');
assert.ok(box&&!box.checked&&!box.closest('label').hidden);
box.checked=true;box.dispatchEvent(new Event('change',{bubbles:true}));await settle();
assert.match(dialog.textContent,/1 value will be cleared/);
await send();assert.deepEqual(staged,[['p1','201'],['p2',null]]);
}""")


def test_the_paste_window_names_two_lines_for_one_record(client_modules):
    run(client_modules, WINDOW + r"""
await fill('Staff number\tPager\n1\t201\n2\t202\n1\t301\n');
assert.equal(stage().textContent,'Stage 1 change');
assert.match(dialog.textContent,/2 lines give one record different values/);
assert.match(dialog.textContent,/Person 1 · Pager: 201 or 301/);
await send();assert.deepEqual(staged,[['p2','202']]);
}""")


def test_mapping_binds_scope_schema_mode_and_unambiguous_heading_set(client_modules):
    run(client_modules, WINDOW + r"""
const headers=['Badge','Synthetic phone','Unused'];
const layout=(opts={})=>pasteLayout({...scope,...opts},!!opts.adding,opts.fields||fields,opts.header||headers,fold);
const first=await layout(),paste=first.encode(['staff_number','pager',''],['match','value','']);
assert.deepEqual(paste,{roles:['coordinator'],columns:[{field:0,use:'match'},{field:1,use:'value'},null]});
const view={scope:'personal',name:first.name,definition:{paste}};
assert.match(first.name,/^[a-f0-9]{64}$/);
assert.deepEqual((await layout({header:['Unused',' Synthetic  phone ','BADGE']})).restore(view),
  {goes:['','pager','staff_number'],uses:['','value','match']});
for(const header of [['','Phone'],['Badge','badge'],['Café','#Cafe'],['X',' X '],[]])
  assert.equal(await layout({header}),undefined);
for(const opts of [{collection:'grants'},{adding:true},{header:['Badge','Phone','Unused']},{header:['Badge','Synthetic phone']},
  {header:headers.concat('New')},{fields:[fields[0],{...fields[1],editable:false}]},{fields:[fields[0],{...fields[1],kind:'number'}]},
  ...[{roles:['staff']},{identity_id:'other'},{department:{id:'other'}},{organisation:{id:'other'}}].map(change=>({me:{...me,...change}}))])
  assert.equal((await layout(opts)).restore(view),undefined,JSON.stringify(opts));
assert.equal(first.restore({...view,scope:'department'}),undefined);
for(const columns of [[null],[{field:0,use:'value'},{field:1,use:'match'},null],
  [{field:0,use:'match'},{field:999,use:'value'},null],[{field:1,use:'match'},{field:1,use:'value'},null]])
  assert.equal(first.restore({...view,definition:{paste:{...paste,columns}}}),undefined);
const addLayout=await layout({adding:true,fields:[fields[1]]});
const added=addLayout.encode(['','pager',''],['','value','']);
assert.deepEqual(addLayout.restore({...view,name:addLayout.name,definition:{paste:added}}),{goes:['','pager',''],uses:['','value','']});
}""")


def test_mapping_is_a_preview_and_only_the_latest_read_can_propose(client_modules):
    run(client_modules, WINDOW + r"""
const layout=await pasteLayout(scope,false,fields,['Badge','Extension'],fold);
const view={scope:'personal',name:layout.name,definition:{paste:layout.encode(['staff_number','pager'],['match','value'])}};
let reads=0;const earlier=hold();
scope.read=async key=>{assert.equal(key,'paste-change-people');return ++reads===1?earlier.promise:[view];};
await startPaste('Badge\tExtension\n1\t999');await until(()=>reads===1);
assert.ok(stage().disabled);
await fill('Staff number\tUnknown\n1\t777');
earlier.send([view]);await settle();
assert.equal(stage().textContent,'Stage 0 changes');assert.doesNotMatch(dialog.textContent,/Saved columns/);
await fill('Extension\tBadge\n201\t1\n202\t4');
assert.match(dialog.textContent,/Saved columns/);assert.match(dialog.textContent,/1 not found/);
assert.equal(stage().textContent,'Stage 1 change');assert.deepEqual(staged,[]);
change(named(dialog,'Extension goes to'),'');await settle();
assert.equal(stage().textContent,'Stage 0 changes');assert.deepEqual(staged,[]);
change(named(dialog,'Extension goes to'),'pager');await settle();
await send();assert.deepEqual(staged,[['p1','201']]);
}""")


def test_duplicate_missing_and_extra_columns_stay_manual_and_failed_read_still_previews(client_modules):
    run(client_modules, WINDOW + r"""
let reads=0;scope.read=async()=>{reads++;throw new Error('read failed');};
for(const text of ['Staff number\t\n1\t200','Staff number\tPager\tpager\n1\t200\t201','Staff number\tPager\n1\t200\textra']){
  await fill(text);assert.equal(reads,0);assert.doesNotMatch(dialog.textContent,/Remember columns/);}
await fill('Staff number\tPager\n1\t200');
assert.equal(reads,1);assert.match(dialog.textContent,/Saved columns unavailable/);
assert.equal(stage().textContent,'Stage 1 change');assert.deepEqual(staged,[]);
}""")


def test_saved_add_columns_recheck_required_values_and_wait_for_review(client_modules):
    run(client_modules, WINDOW + r"""
const layout=await pasteLayout(scope,true,add.fields,['Extension','Other'],fold);
const view={scope:'personal',name:layout.name,definition:{paste:layout.encode(['pager',''],['value',''])}};
scope.read=async key=>key==='paste-add-people'?[view]:[];
await fill('Extension\tOther\n201\tx\n\ty');
assert.equal(stage().textContent,'Stage 0 changes');assert.doesNotMatch(dialog.textContent,/Saved columns/);
change(named(dialog,'Mode'),'add');await until(()=>dialog.textContent.includes('Saved columns'));
assert.equal(stage().textContent,'Review 1 new row');assert.match(dialog.textContent,/1 not read/);
assert.deepEqual(staged,[]);assert.deepEqual(reviewed,[]);
await send();assert.deepEqual(reviewed,[{pager:'201'}]);assert.deepEqual(staged,[]);
}""")


def test_surplus_cells_do_not_reset_manual_choices_in_either_direction(client_modules):
    run(client_modules, WINDOW + r"""
const text='Staff number\tExtension\n1\t201';
await fill(text);
change(named(dialog,'Extension goes to'),'pager');await settle();
await fill(text+'\textra');
assert.equal(named(dialog,'Extension goes to').value,'pager');
assert.doesNotMatch(dialog.textContent,/Remember columns/);
change(named(dialog,'Extension used for'),'match');await settle();
const layout=await pasteLayout(scope,false,fields,['Staff number','Extension'],fold);
scope.read=async()=>[{scope:'personal',name:layout.name,definition:{paste:layout.encode(['staff_number','pager'],['match','value'])}}];
await fill(text);
assert.equal(named(dialog,'Extension goes to').value,'pager');
assert.equal(named(dialog,'Extension used for').value,'match');
assert.equal(stage().textContent,'Stage 0 changes');
assert.match(dialog.textContent,/Saved columns edited/);
change(named(dialog,'Extension used for'),'value');await settle();
assert.match(dialog.textContent,/Forget columns/);
await send();assert.deepEqual(staged,[['p1','201']]);
}""")


def test_mapping_undo_names_the_columns_and_keeps_view_wording_for_real_views(client_modules):
    run(client_modules, r"""
for(const [scope,updated,deleted] of [['department','Department columns updated','Department columns removed'],
  ['personal','Saved columns updated','Columns forgotten'],[null,'View updated','View deleted']]){
  const previous_view={scope,definition:scope?{paste:{columns:[]}}:{}};
  globalThis.fetch=async()=>json({previous_view,view:{id:'test',revision:2,...previous_view}});
  await api.command('table_view.update',previous_view,'test',1);
  assert.equal(api.takeUndo().said,updated);
  await api.command('table_view.delete',{},'test',2);
  assert.equal(api.takeUndo().said,deleted);
}
""")


def test_department_layout_is_anonymous_exact_and_subordinate_to_personal(client_modules):
    run(client_modules, WINDOW + r"""
const header=['Badge','Desk','Backup'];
const read=(opts={})=>pasteLayout({...scope,...opts},!!opts.adding,opts.fields||fields,opts.header||header,fold);
const first=await read(),roles=['match','value',''];
const shared={scope:'department',name:first.sharedName,can_edit:true,
  definition:{paste:first.encode(['staff_number','pager',''],roles,'department')}};
const own={scope:'personal',name:first.name,
  definition:{paste:first.encode(['staff_number','','pager'],['match','','value'])}};
assert.deepEqual(Object.keys(shared.definition.paste).sort(),['columns','layout']);
assert.match(shared.definition.paste.layout,/^[a-f0-9]{64}$/);
assert.match(shared.name,/^[a-f0-9]{64}$/);
const peer=await read({me:{...me,identity_id:'peer'},header:['Backup','Desk','Badge']});
assert.deepEqual(peer.suggestions([own,shared]).proposal,{goes:['','pager','staff_number'],uses:['','value','match']});
assert.deepEqual(first.suggestions([shared,own]).proposal,{goes:['staff_number','','pager'],uses:['match','','value']});
assert.equal(first.suggestions([shared,shared]),undefined);
assert.equal(first.suggestions([own,own,shared]),undefined);
assert.equal(first.restore({...shared,definition:{paste:{...shared.definition.paste,roles:me.roles}}}),undefined);
for(const opts of [{collection:'grants'},{adding:true},{header:['Badge','Desk','New']},{header:['Badge','Desk']},
  {header:header.concat('New')},{fields:[fields[0],{...fields[1],editable:false}]},{fields:[fields[0],{...fields[1],label:'New'}]},
  ...[{roles:['coordinator','auditor']},{department:{id:'other'}},{organisation:{id:'other'}}].map(change=>({me:{...me,...change}}))])
  assert.equal((await read(opts)).restore(shared),undefined,JSON.stringify(opts));
assert.equal(await read({header:['Desk','DESK']}),undefined);
assert.equal(await read({fields:[fields[0],fields[0]]}),undefined);
}""")


def test_department_preview_is_editable_only_on_confirmation_and_never_stages_implicitly(client_modules):
    run(client_modules, WINDOW + r"""
const layout=await pasteLayout(scope,false,fields,['Badge','Desk','Backup'],fold);
const view={scope:'department',name:layout.sharedName,can_edit:false,
  definition:{paste:layout.encode(['staff_number','pager',''],['match','value',''],'department')}};
const own={scope:'personal',name:layout.name,
  definition:{paste:layout.encode(['staff_number','','pager'],['match','','value'])}};
let views=[view,own];scope.read=async()=>views;
await fill('Backup\tDesk\tBadge\n123\t456\t1');
assert.equal(named(dialog,'Backup goes to').value,'pager');
assert.match(dialog.textContent,/Preview department columns/);
dialog.querySelectorAll('button').find(b=>b.textContent==='Preview department columns').click();await settle();
assert.equal(named(dialog,'Desk goes to').value,'pager');
assert.equal(named(dialog,'Backup goes to').value,'');
assert.match(dialog.textContent,/Department columns/);
assert.doesNotMatch(dialog.textContent,/Remove department|Share columns|Update department/);
dialog.querySelectorAll('button').find(b=>b.textContent==='Preview saved columns').click();await settle();
assert.equal(named(dialog,'Desk goes to').value,'');
assert.equal(named(dialog,'Backup goes to').value,'pager');
assert.deepEqual(staged,[]);assert.deepEqual(reviewed,[]);
views=[view,view];
await fill('Badge\tDesk\tBackup\n1\t456\t123');
assert.match(dialog.textContent,/Saved columns unavailable/);
assert.equal(named(dialog,'Desk goes to').value,'');assert.equal(stage().textContent,'Stage 0 changes');
views=[view];
await fill('Desk\tBadge\tBackup\n789\t1\t123');
assert.equal(stage().textContent,'Stage 1 change');assert.deepEqual(staged,[]);
await send();assert.deepEqual(staged,[['p1','789']]);
}""")


def test_paste_capacity_questions_settle_without_a_failed_save_but_actual_refusals_remain(client_modules):
    run(client_modules, r"""
const failed=[],conflicts=[],settled=[];
window.addEventListener('rota-save-failed',e=>failed.push(e.detail.code));
window.addEventListener('rota-conflict',e=>conflicts.push(e.detail.code));
window.addEventListener('rota-save-settled',e=>settled.push(e.detail.kind));
const before=api.failedSaves(),token='a'.repeat(64);
const attempt=async(payload,code,details,confirmation)=>{
  globalThis.fetch=async()=>new Response(JSON.stringify({error:{code,message:'Synthetic',details}}),
    {status:409,headers:{'Content-Type':'application/json'}});
  await assert.rejects(api.command('table_view.create',payload,undefined,undefined,confirmation),e=>e.code===code);
};
for(const scope of ['department','personal']){
  const payload={scope,definition:{paste:{columns:[]}}};
  await attempt(payload,'PASTE_MAPPING_LIMIT',{expected_fingerprint:token});
  if(scope==='department')await attempt(payload,'PASTE_DEPARTMENT_LIMIT',{expected_fingerprint:token});
  await attempt(payload,'STALE_PREVIEW',null,token);
}
assert.deepEqual(failed,[]);assert.deepEqual(conflicts,[]);assert.equal(api.failedSaves(),before);
assert.deepEqual(settled,Array(5).fill('table_view.create'));
await attempt({definition:{paste:{}}},'PASTE_MAPPING_LIMIT',{});
await attempt({definition:{paste:{}}},'STALE_PREVIEW',null);
await attempt({definition:{}},'STALE_PREVIEW',null,token);
assert.deepEqual(failed,['PASTE_MAPPING_LIMIT','STALE_PREVIEW','STALE_PREVIEW']);
assert.deepEqual(conflicts,['STALE_PREVIEW','STALE_PREVIEW']);assert.equal(api.failedSaves(),before+3);
""")
