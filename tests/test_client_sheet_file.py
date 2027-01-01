"""Exercise the dialog against controlled upload and mapping replies."""
from .test_client_bulk_change_form import FORM
from .test_client_read_recovery import run
from .test_client_sheet_paste import WINDOW

FILE = WINDOW + r"""
const fileInput=dialog.querySelectorAll('input').find(n=>n.getAttribute('type')==='file');
const upload=async(name='Rows.xlsx')=>{
  fileInput.files=[new File(['Staff number,Pager\n1,222'],name)];
  fileInput.dispatchEvent(new Event('change',{bubbles:true}));await settle();
};
const data={sheet:'Rows',sheets:['Rows'],header:['Staff number','Pager'],date_columns:[],
  rows:[{number:4,cells:{0:'1',1:'222'},problems:{}}]};
"""


def test_files_preserve_mapped_cell_errors_and_stage_only_explicitly(client_modules):
    run(client_modules, FILE + r"""
const paths=[];
globalThis.fetch=async(path,options)=>{
  paths.push(path);assert.equal(options.body.get('file').name,'Rows.xlsx');
  return json({...data,rows:[...data.rows,
    {number:6,cells:{0:'2'},problems:{1:'Formula not evaluated'}},
    {number:8,cells:{0:'3',1:'333'},types:{0:'number'},problems:{}}]});
};
await upload();await until(()=>stage().textContent==='Stage 1 change');
assert.deepEqual(paths,['/api/bulk/sheet-file?collection=people&mode=change']);
assert.match(dialog.textContent,/2 not read/);
assert.match(dialog.textContent,/6 · 2.*Pager: Formula not evaluated/);
assert.match(dialog.textContent,/8 · 3.*Staff number: Excel changed/);
assert.match(dialog.textContent,/Remember columns/);
assert.deepEqual(staged,[]);assert.deepEqual(reviewed,[]);
await send();assert.deepEqual(staged,[['p1','222']]);
}""")


def test_file_late_replies_and_account_switch_never_stage(client_modules):
    run(client_modules, FILE + r"""
const late=hold(),calls=[];
globalThis.fetch=async path=>{calls.push(path);return late.promise;};
await upload();await until(()=>calls.length===1);
await fill('Staff number\tPager\n2\t444');
late.send(json(data));await settle();
assert.equal(stage().textContent,'Stage 1 change');
assert.deepEqual(staged,[]);await send();assert.deepEqual(staged,[['p2','444']]);
}""")
    run(client_modules, FILE + r"""
let calls=0;
globalThis.fetch=async()=>{calls++;return json(data);};
const reading=upload('Rows.csv');api.clearSessionState();await reading;
assert.equal(calls,0);assert.deepEqual(staged,[]);assert.deepEqual(reviewed,[]);
}""")


def test_add_file_uses_the_same_mapping_and_drops_file_on_mode_change(client_modules):
    run(client_modules, FILE + r"""
const paths=[];
globalThis.fetch=async path=>{paths.push(path);return json({...data,header:['Pager'],rows:[
  {number:2,cells:{0:'009'},problems:{}},{number:3,cells:{0:'9'},types:{0:'number'},problems:{}}]});};
change(named(dialog,'Mode'),'add');await upload('Rows.tsv');await until(()=>stage().textContent==='Review 1 new row');
assert.match(dialog.textContent,/1 not read/);assert.doesNotMatch(dialog.textContent,/Leave spreadsheet|Rows are/);
assert.deepEqual(paths,['/api/bulk/sheet-file?collection=people&mode=add']);
change(named(dialog,'Mode'),'change');await settle();assert.equal(stage().disabled,true);
assert.deepEqual(reviewed,[]);assert.deepEqual(staged,[]);
change(named(dialog,'Mode'),'add');await upload('Rows.tsv');await until(()=>stage().textContent==='Review 1 new row');
await send();assert.deepEqual(reviewed,[{pager:'009'}]);
}""")


def test_refused_file_can_be_corrected_and_chosen_again_under_the_same_name(client_modules):
    run(client_modules, FILE + r"""
let calls=0;
globalThis.fetch=async()=>++calls===1?fail(422):json(data);
fileInput.value='Rows.xlsx';await upload();
await until(()=>dialog.textContent.includes('Try again later.'));
assert.equal(fileInput.value,'');
assert.equal(stage().disabled,true);
await upload();await until(()=>stage().textContent==='Stage 1 change');
assert.equal(calls,2);assert.match(dialog.textContent,/Rows\.xlsx/);
assert.doesNotMatch(dialog.textContent,/Try again later/);
await send();assert.deepEqual(staged,[['p1','222']]);
}""")


EDITOR = FORM + r"""{
const {bulkEditorPage,stagedItems}=await mod('sheet.js');
const plain=N.prototype.matches;
N.prototype.matches=function(s){return s==='button[type=submit]'?this.tagName==='BUTTON'&&this.getAttribute('type')==='submit':plain.call(this,s);};
const mount=async(collection,role,rows=[])=>{
  localStorage.getItem=k=>k==='rota.bulk.type'?collection:null;
  ctx.me.roles=['staff',role];
  bulk.setBulkContext({...bulk.bulkContext(),permits:ctx.permits});
  globalThis.fetch=async path=>{
    if(path==='/api/bulk/settings')return json({settings:{bulk_direct_max:10}});
    if(path==='/api/bulk/rows')return json({rows,count:rows.length});
    if(path.includes('/api/table-views'))return json({views:[],defaults:{}});
    throw new Error(path);
  };
  bulkEditorPage(main,{...ctx,ready:async()=>{},catalogues:{}});await settle();
  const paste=main.querySelectorAll('button').find(b=>b.textContent.includes('Paste from Excel'));
  assert.ok(paste,main.textContent);paste.click();await settle();
  return document.querySelector('form');
};
const picker=dialog=>dialog.querySelectorAll('input').find(n=>n.getAttribute('type')==='file'&&!n.closest('[hidden]'));
"""


def test_leave_add_keeps_manual_entry_but_offers_files_only_to_importers(client_modules):
    run(client_modules, EDITOR + r"""
const dialog=await mount('availability','programme_lead');
assert.equal(picker(dialog),undefined);
globalThis.fetch=async path=>{
  if(path.includes('/api/table-views'))return json({views:[],defaults:{}});
  assert.equal(path,'/api/bulk/resolve');
  return json({matches:[{line:'001',ids:['p1']}]});
};
const box=dialog.querySelector('textarea');
box.value='Staff number\tFrom\tUntil\tType\tPrivate note\n001\t01/03/2028\t01/03/2028\toff_duty\tSynthetic';
box.dispatchEvent(new Event('input',{bubbles:true}));await tick(150);
await until(()=>!dialog.textContent.includes('Checking saved columns'));
assert.equal(dialog.querySelector('button[type=submit]').textContent,'Review 1 new row',dialog.textContent);
}""")
    run(client_modules, EDITOR + r"""
const dialog=await mount('availability','coordinator');
assert.ok(picker(dialog));assert.match(dialog.textContent,/This only adds leave/);
}""")


def test_excel_day_matches_the_included_last_day_even_with_a_server_match(client_modules):
    run(client_modules, EDITOR + r"""
const dialog=await mount('rotations','programme_lead',[
  {id:'a',revision:1,starts_on:'2028-02-01',ends_on:'2028-03-01'},
  {id:'b',revision:1,starts_on:'2028-02-01',ends_on:'2028-02-29'}]);
globalThis.fetch=async(path,options)=>{
  if(path.includes('/api/table-views'))return json({views:[],defaults:{}});
  if(path==='/api/bulk/resolve')return json({matches:[{line:'001',ids:['a','b']}]});
  assert.equal(path,'/api/bulk/sheet-file?collection=rotations&mode=change');
  return json({sheet:'Rows',sheets:['Rows'],header:['Staff number','Last day','From'],date_columns:[],rows:[
    {number:2,cells:{0:'001',1:'2028-02-29',2:'2028-02-02'},types:{1:'date',2:'date'},problems:{}},
    {number:3,cells:{0:'001',1:'31/02/2028',2:'2028-02-03'},problems:{}}]});
};
const input=picker(dialog);input.files=[new File(['rows'],'Rows.xlsx')];change(input,'Rows.xlsx');
await until(()=>!!named(dialog,'Last day used for'));
change(named(dialog,'Last day used for'),'match');await settle();
assert.equal(dialog.querySelector('button[type=submit]').textContent,'Stage 1 change',dialog.textContent);
assert.match(dialog.textContent,/31\/02\/2028” not recognised/);
// Match the same date without using the server's identity results.
change(named(dialog,'Staff number goes to'),'');await settle();
assert.equal(dialog.querySelector('button[type=submit]').textContent,'Stage 1 change',dialog.textContent);
dialog.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();
assert.deepEqual(stagedItems('rotations').items.map(i=>[i.target_id,i.changes[0].field,i.changes[0].value]),
  [['a','starts_on','2028-02-02']]);
}""")
