"""Column filter discovery and the choices offered by the real table and picker in Node."""
from tests.test_client_empty_state_actions import run


def test_table_headers_stop_at_the_first_offered_value(client_modules):
    got = run(client_modules, r"""
const {dataTable}=await mod('table_view.js');
const results=[];
for(const n of [6,1497]){
  const reads={};
  let available=true;
  const column=(key,value,extra={})=>({key,label:key,cell:r=>r.id,...extra,
    facet:r=>{reads[key]=(reads[key]||0)+1;return value(r);}});
  const rows=Array.from({length:n},(_,i)=>({id:String(i),i}));
  const table=dataTable({id:'facets-'+n,noun:['row','rows'],rows,rowId:r=>r.id,pageSize:5,
    where:r=>available&&r.i>0,columns:[
      column('first',r=>r.id),
      column('later',r=>['excluded','',[],[''],['more']][r.i]),
      column('fixed',()=>'',{options:['Open']}),
      column('hidden',r=>r.id,{hidden:true}),
    ]});
  document.body.replaceChildren(table.root);
  const snapshot=()=>[table.root.querySelectorAll('.dt-sort').map(b=>b.textContent),{...reads}];
  results.push(snapshot());
  table.refresh();
  results.push(snapshot());
  available=false;
  table.refresh();
  results.push(snapshot());
}
console.log(JSON.stringify(results));process.exit(0);""")
    headers = ['first', 'later', 'fixed']
    twice = {'first': 2, 'later': 6}
    assert got == [[headers, {'first': 1, 'later': 3}], [headers, twice], [[], twice]] * 2


def test_column_filters_use_current_offered_rows_even_outside_the_view(client_modules):
    got = run(client_modules, r"""
const {dataTable}=await mod('table_view.js'),{closePopover,collator}=await mod('dom.js');
const rows=[{id:'excluded',room:'Closed',show:false},{id:'shown',room:'',show:true},
  {id:'other',room:'Room 10',show:true},{id:'another',room:[],show:true}];
const table=dataTable({id:'rooms',noun:['row','rows'],rows,rowId:r=>r.id,where:r=>r.show,
  defaults:{group:'group',filters:{id:['shown']}},columns:[
    {key:'id',label:'Name',facet:r=>r.id,cell:r=>r.id},
    {key:'group',label:'Group',facet:()=>'One',cell:()=>'One'},
    {key:'room',label:'Room',facet:r=>r.room,cell:r=>String(r.room)},
    {key:'blank',label:'Blank',facet:r=>r.show?'':'excluded',cell:()=>''},
    {key:'array',label:'Array',facet:()=>[''],cell:()=>''},
    {key:'fixed',label:'Fixed',options:['Open'],facet:()=>'',cell:()=>''},
  ]});
document.body.append(table.root);
const headers=table.root.querySelectorAll('.dt-sort');
const filter=label=>{
  closePopover();
  headers.find(b=>b.textContent===label).click();
  return document.querySelector('.dt-col-pop').querySelectorAll('button').find(b=>b.textContent==='Filter by '+label+'…');
};
const offered=['Blank','Array','Fixed'].map(label=>!!filter(label));
const open=filter('Room');
rows[2].room=['Room 2','Room 10','Room 2'];
rows[3].room=['Room 2','Étage'];
open.click();
document.querySelector('.pick-button').click();
const choices=document.querySelectorAll('.picker-row').map(r=>[
  r.querySelector('.picker-label').textContent,r.querySelector('.picker-hint').textContent]);
const sorted=choices.every(([label],i)=>i===0||collator.compare(choices[i-1][0],label)<0);
console.log(JSON.stringify([headers.map(b=>b.textContent),table.ids(),offered,sorted,choices,failures]));process.exit(0);""")
    headers, shown, offered, sorted_choices, choices, failures = got
    assert headers == ['Name', 'Room', 'Blank', 'Array', 'Fixed']
    assert shown == ['shown']
    assert offered == [False, True, True]
    assert sorted_choices
    assert dict(choices) == {'Room 2': '3', 'Room 10': '1', 'Étage': '1'}
    assert not failures
