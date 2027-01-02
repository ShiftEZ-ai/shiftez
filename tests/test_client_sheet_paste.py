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


def test_choice_tiers_and_ambiguity_are_local_to_each_list_and_pass(client_modules):
    run(client_modules, r"""
const {lineEdits}=await mod('sheet_paste.js');
const choices=[['Label','a'],['Other','Label'],['Hash','#id'],['Plain','id'],['Exact','code'],
  ['Café','x'],['Cafe','y'],['Two','1'],['Two','2'],['Two','Two'],['North  Bay','n'],['North Bay','n'],
  ['Same','same'],['Same','same'],['Folded','z'],['Alias','folded']].map(([label,value])=>({label,value}));
const select={key:'mentor',kind:'select',choices},multi={key:'tags',kind:'multi',creatable:true,choices};
const other={key:'other',kind:'select',choices:[{label:'Label',value:'different'}]};
const read=(fields,cells)=>lineEdits(cells.map((line,i)=>({row:{id:String(i)},cells:line})),
  fields.map((field,cell)=>({field,cell})),false,()=>true).edits.map(e=>[e.row.id,e.key,e.value]);
assert.deepEqual(read([select,multi,other],[
  ['Label','Label; #new; Label','Label'],['#id','##id; #code'],['Cafe','CAFE'],['CAFE','Two'],
  ['Two','FoLDeD'],['north bay','Same; SAME'],['unknown','Café; Cafe'],['ID','unknown']
]),[
  ['0','mentor','a'],['0','tags',['a','new','a']],['0','other','different'],
  ['1','mentor','#id'],['1','tags',['#id','code']],['2','mentor','y'],
  ['5','mentor','n'],['5','tags',['same','same']],['6','tags',['x','y']],['7','tags',['unknown']]
]);
choices[0].value='changed';
assert.deepEqual(read([select],[['Label']]),[['0','mentor','changed']]);
""")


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


PASTE_FORM = FORM + r"""{
// The fake page reads button[type=submit] as any button.
const plain=N.prototype.matches;N.prototype.matches=function(s){return s==='button[type=submit]'?this.tagName==='BUTTON'&&this.getAttribute('type')==='submit':plain.call(this,s);};
const {pasteDialog}=await mod('sheet_paste.js');
"""
PASTE_ACTIONS = r"""
await settle();const dialog=document.querySelector('form'),stage=()=>dialog.querySelector('button[type=submit]');
const fill=async text=>{const box=dialog.querySelector('textarea');box.value=text;box.dispatchEvent(new Event('input',{bubbles:true}));await tick(150);await settle();};
const send=async()=>{dialog.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();};
"""
WINDOW = PASTE_FORM + r"""
let staged=[];
const rows=['1','2','3'].map(n=>({id:'p'+n,revision:1,staff_number:n,pager:'10'+n}));
const pager={key:'pager',label:'Pager',kind:'text',editable:true};
pasteDialog({noun:['person','people'],title:r=>'Person '+r.staff_number,candidates:async()=>rows,text:(r,k)=>String(r[k]??''),
  fields:[{key:'staff_number',label:'Staff number',kind:'text',editable:false},pager],
  differs:(r,k,v)=>(r[k]??null)!==(v??null),stage:list=>{staged=list.map(e=>[e.row.id,e.value]);}});
""" + PASTE_ACTIONS


def test_added_rows_use_current_choices_after_failed_and_interrupted_matches(client_modules):
    run(client_modules, PASTE_FORM + r"""
const mentors=[{label:'Team A',value:'original'}],pending=hold();
let created;
pasteDialog({noun:['record','records'],fields:[],candidates:async()=>[],add:{
  fields:[{key:'person',label:'Person',kind:'select'},{key:'mentor',label:'Mentor',kind:'select',choices:mentors}],
  named:'person',resolve:async ([line])=>{
    if(line==='slow')return pending.promise;
    if(line==='error')throw new Error('Cannot match');
    return [{line,ids:[line]}];
  },create:async records=>{created=records;}}});
""" + PASTE_ACTIONS + r"""
const read=name=>fill('Person\tMentor\n'+name+'\tteam a');
await read('first');assert.equal(stage().textContent,'Review 1 new row');
await read('error');assert.ok(stage().disabled);assert.match(dialog.textContent,/Cannot match/);
await read('slow');assert.ok(stage().disabled);
mentors[0]={label:'Team A',value:'current'};
await read('last');assert.equal(stage().textContent,'Review 1 new row');
pending.send([{line:'slow',ids:['obsolete']}]);await settle();
await send();assert.deepEqual(created,[{person:'last',mentor:'current'}]);
}""")


def test_choice_reads_scale_with_the_list_even_for_unread_pasted_lines(client_modules):
    run(client_modules, WINDOW + r"""
let reads=0;
const options=Array.from({length:100},(_,i)=>({get label(){reads++;return 'Team '+i;},value:'t'+i}));
Object.assign(pager,{kind:'multi',choices:options});
const header='Staff number\tPager\n';
await fill(header+Array.from({length:100},(_,i)=>'1\tmissing '+i).join('\n')+'\n2\tteam 3\n3\tTeam 4');
assert.equal(stage().textContent,'Stage 2 changes');
assert.match(dialog.textContent,/not recognised/);
// Count catalogue visits instead of timing the machine. Validation and preview each read labels and folded names.
assert.ok(reads<=4*options.length,String(reads));
options[3]={label:'Team 3',value:'updated'};
await fill(header+'2\tteam 3\n3\tTeam 4');
assert.equal(stage().textContent,'Stage 2 changes');
options[4]={label:'Team 4',value:'latest'};
await send();assert.deepEqual(staged,[['p2',['updated']],['p3',['latest']]]);
}""")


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


def test_leave_requires_staff_number_when_matches_have_no_distinct_labels(client_modules):
    run(client_modules, PASTE_FORM + r"""
const choices=[{value:'a',label:'Alex'},{value:'b',label:'Alex'}, {value:'c',label:'Alex West'}];
const matches={Missing:['unloaded1','unloaded2'],Same:['a','b'],Distinct:['a','c'],'001':['unloaded1']};
let added=[];
pasteDialog({noun:['leave','leave'],fields:[],candidates:async()=>[],add:{
  fields:[{key:'person_id',label:'Person',kind:'select',required:true,choices}],named:'person_id',
  resolve:async names=>names.map(line=>({line,ids:matches[line]})),create:async records=>{added=records;}}});
await settle();
const dialog=document.querySelector('form'),box=dialog.querySelector('textarea');
box.value='Person\nMissing\nSame\nDistinct\n001';
box.dispatchEvent(new Event('input',{bubbles:true}));await tick(150);await settle();
assert.match(dialog.textContent,/“Missing” names more than one person. Use a staff number/);
assert.match(dialog.textContent,/“Same” names more than one person. Use a staff number/);
assert.doesNotMatch(dialog.textContent,/unloaded/);
assert.equal(dialog.querySelector('button[type=submit]').textContent,'Review 1 new row');
const pickers=dialog.querySelectorAll('select').filter(s=>s.textContent.includes('Alex West'));
assert.equal(pickers.length,1);
pickers[0].value='c';pickers[0].dispatchEvent(new Event('change',{bubbles:true}));await settle();
dialog.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();
assert.deepEqual(added,[{person_id:'c'},{person_id:'unloaded1'}]);
}""")


ROTATION_SHEET = FORM + r"""{
const {bulkEditorPage,sheetFields}=await mod('sheet.js');
localStorage.getItem=k=>k==='rota.bulk.type'?'rotations':null;
const plain=N.prototype.matches;
N.prototype.matches=function(s){return s==='button[type=submit]'?this.tagName==='BUTTON'&&this.getAttribute('type')==='submit':plain.call(this,s);};
const people=[{id:'p1',display_name:'Alex'},{id:'p2',display_name:'Sam'}];
const catalogues={people,cohorts:[{id:'c',name:'Year A'}],rotation_types:[{id:'t',name:'First block'}],
  services:[{id:'s',name:'West'},{id:'a',name:'Twin'},{id:'b',name:'Twin'}]};
const matches={'001':['p1'],Sam:['p2'],Twin:['p1','p2']},lookups=[];
const previewFetch=globalThis.fetch;
globalThis.fetch=async(path,init)=>{
  if(path==='/api/bulk/settings')return json({settings:{bulk_direct_max:10}});
  if(path==='/api/bulk/rows')return json({rows:[],count:0});
  if(path==='/api/bulk/resolve'){
    const {collection,names}=JSON.parse(init.body);assert.equal(collection,'people');lookups.push(names);
    return json({matches:names.map(line=>({line,ids:matches[line]||[]}))});
  }
  if(path.includes('/api/table-views'))return json({views:[],defaults:{}});
  return previewFetch(path,init);
};
const mount=async role=>{
  bulk.setBulkContext({...bulk.bulkContext(),permits:(...roles)=>roles.includes(role)});
  bulkEditorPage(main,{...ctx,ready:async()=>{},catalogues});await settle();
  return main.querySelectorAll('button').find(b=>b.textContent.includes('Paste from Excel'));
};
"""


def test_rotation_paste_only_previews_unique_people_and_configured_values(client_modules):
    run(client_modules, ROTATION_SHEET + r"""
const paste=await mount('programme_lead');assert.ok(paste,main.textContent);
const fields=sheetFields('rotations');
assert.ok(fields.find(f=>f.key==='mentor_id').editable);
assert.ok(!fields.find(f=>f.key==='person_id').editable);
paste.click();await settle();
const dialog=document.querySelector('form'),box=dialog.querySelector('textarea');
const pasteText=async text=>{box.value=text;box.dispatchEvent(new Event('input',{bubbles:true}));await tick(150);};
await pasteText('Person\tStaff number\tCohort\tClinic\tFrom\tLast day\nAlex\t001\tYear A\tWest\t01/03/2028\t31/03/2028');
assert.match(dialog.textContent,/Map only one column to Person/);
assert.equal(dialog.querySelector('button[type=submit]').disabled,true);
await pasteText('Staff number\tCohort\tClinic\tRotation type\tMentor\tFrom\tLast day\tGrant skills\n'+
  '001\tYear A\tWest\t\tSam\t29/02/2028\t29/02/2028\tYes\n'+
  '001\tYear A\t\tFirst block\t\t01/03/2028\t31/03/2028\tYes\n'+
  'Twin\tYear A\tWest\t\t\t01/04/2028\t30/04/2028\t\n'+
  '001\tYear A\tWest\t\tTwin\t01/04/2028\t30/04/2028\t\n'+
  '001\tYear A\tWest\t\tMissing\t01/04/2028\t30/04/2028\t\n'+
  '001\tYear A\tTwin\t\t\t01/04/2028\t30/04/2028\t\n'+
  '001\tYear A\tWest\t\t\t31/04/2028\t30/04/2028\t\n'+
  '001\tYear A\tWest\t\t\t01/05/2028\t30/04/2028\t\n');
assert.deepEqual(lookups,[['001','Sam','Twin','Missing']]);
assert.equal(dialog.querySelector('button[type=submit]').textContent,'Review 2 new rows',dialog.textContent);
assert.match(dialog.textContent,/Person: “Twin” names more than one person/);
assert.match(dialog.textContent,/Mentor: “Twin” names more than one person/);
assert.match(dialog.textContent,/Mentor: no person found/);
assert.match(dialog.textContent,/Clinic: “Twin” names more than one record/);
assert.match(dialog.textContent,/From: “31\/04\/2028” not recognised/);
assert.match(dialog.textContent,/Last day must be on or after From/);
assert.deepEqual(sent,[]);
answer=()=>json({items:sent[0].items.map(({payload},index)=>({index,result:'ready',before:{},after:payload.value})),
  counts:{ready:2},groups:[],source_fingerprint:'f'});
dialog.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();await tick(undefined);
assert.equal(sent.length,1,document.body.textContent);
assert.equal(sent[0].item_kind,'catalogue.create');
assert.deepEqual(sent[0].common,{catalogue:'rotations'});
assert.deepEqual(sent[0].items,[
  {payload:{value:{person_id:'p1',cohort_id:'c',service_id:'s',mentor_id:'p2',starts_on:'2028-02-29',ends_on:'2028-03-01'}}},
  {payload:{value:{person_id:'p1',cohort_id:'c',rotation_type_id:'t',starts_on:'2028-03-01',ends_on:'2028-04-01'}}},
]);
assert.match(document.body.textContent,/nothing saved yet/);
}""")


def test_rotation_paste_preserves_availability_and_omits_blank_defaults(client_modules):
    run(client_modules, ROTATION_SHEET + r"""
const paste=await mount('programme_lead');paste.click();await settle();
const dialog=document.querySelector('form'),box=dialog.querySelector('textarea');
const inputs=['No','yes','0','TRUE','   ','maybe'];
box.value='Staff number\tCohort\tClinic\tFrom\tLast day\tDepartment available\n'+inputs.map((v,i)=>
  `001\tYear A\tWest\t0${i+1}/03/2028\t0${i+1}/03/2028\t${v}`).join('\n');
box.dispatchEvent(new Event('input',{bubbles:true}));await tick(150);await settle();
assert.equal(dialog.querySelector('button[type=submit]').textContent,'Review 5 new rows');
assert.match(dialog.textContent,/Department available: “maybe” not recognised/);
answer=()=>json({items:sent[0].items.map(({payload},index)=>({index,result:'ready',before:{},after:payload.value})),
  counts:{ready:5},groups:[],source_fingerprint:'f'});
dialog.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();await tick(undefined);
const rows=sent[0].items.map(({payload})=>payload.value);
assert.deepEqual(rows.map(r=>r.department_available),[false,true,false,true,undefined]);
assert.ok(!('department_available' in rows[4]));
}""")


def test_read_only_rotation_sheet_has_no_paste_action(client_modules):
    run(client_modules, ROTATION_SHEET + r"""
assert.equal(await mount('auditor'),undefined);
assert.match(main.textContent,/Rotations/);
assert.ok(!sheetFields('rotations').some(f=>f.editable));
}""")
