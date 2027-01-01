"""Exercise the dialog against controlled upload and mapping replies."""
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
