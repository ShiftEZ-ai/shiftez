"""The recurring wish picker reads a complete, date-bounded list before offering a draft."""
from tests.test_client_form_answers import run

PICKER = r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const {wishForRota}=await import(new URL('wishes.js',FORMS));
const {closeDialogs}=await import(new URL('dom.js',FORMS));
const draft=(id,starts_on='2024-02-29',ends_on='2024-03-01')=>({id,name:id,starts_on,ends_on,status:'draft'});
const pick=(starts_on,ends_on)=>wishForRota(ctx,{id:'w',person_id:'p',kind:'prefer_off',points:1,
  repeat:{starts_on,ends_on,weekdays:[3]}},ctx.refresh);
const wishes=()=>json({wishes:[],max_points:5,budget_points:4,period:'week'});
const result=()=>{
  const dialog=document.querySelector('dialog'),rota=dialog.querySelector('select');
  const answer=rota?{selected:rota.value,choices:rota.options.map(o=>o.value)}
    :dialog.textContent.includes('No draft rota covers this wish.')?'empty':'unexpected dialog';
  closeDialogs();
  return answer;
};
"""


def choices(*ids):
    return {'selected': ids[0], 'choices': list(ids)}


def test_wish_window_and_local_draft_filter_even_when_server_ignores_dates(client_modules):
    got = run(client_modules, PICKER + r"""
const rows=[draft('before','2024-02-01','2024-02-29'),draft('future','2040-01-01','2040-02-01'),
  draft('spanning','2024-02-01','2024-04-01'),draft('last'),draft('after','2024-03-01','2024-03-02'),
  {...draft('archived'),archived_at:'2024-01-01'}, {...draft('published'),status:'published'}];
const pages=[],reads=[];
globalThis.fetch=async path=>{
  if(path==='/api/wishes?person_id=p'){reads.push(path);return wishes();}
  const url=new URL(path,'https://example.test');
  pages.push([url.pathname,...['start','end'].map(k=>url.searchParams.get(k))]);
  return json({workspaces:rows,total:rows.length});
};
const answers=[];
for(const dates of [['2024-02-29','2024-02-29'],['2024-02-29',null],['2024-02-29','9999-12-31'],
                    ['2040-01-01','2040-01-31'],['2030-12-31','2030-12-31']]){
  await pick(...dates);answers.push(result());
}
console.log(JSON.stringify({pages,answers,reads:reads.length,failures}));process.exit(0);
""")
    assert got['pages'] == [
        ['/api/workspaces', '2024-02-29', '2024-03-01'],
        ['/api/workspaces', '2024-02-29', None],
        ['/api/workspaces', '2024-02-29', None],
        ['/api/workspaces', '2040-01-01', '2040-02-01'],
        ['/api/workspaces', '2030-12-31', '2031-01-01'],
    ]
    onward = choices('future', 'spanning', 'last', 'after')
    assert got['answers'] == [choices('spanning', 'last'), onward, onward, choices('future'), 'empty']
    assert got['reads'] == 5 and not got['failures']


def test_wish_pages_count_all_rows_and_never_offer_a_partial_result(client_modules):
    got = run(client_modules, PICKER + r"""
async function open(total,drop){
  const calls=[],held=[];
  globalThis.fetch=path=>new Promise((resolve,reject)=>{
    const q=new URL(path,'https://example.test').searchParams;
    if(path==='/api/wishes?person_id=p'){calls.push('wish');held.push(()=>resolve(wishes()));return;}
    const offset=Number(q.get('offset')),limit=Number(q.get('limit'));
    calls.push([offset,limit,q.get('start'),q.get('end')]);
    const workspaces=Array.from({length:Math.min(total-offset,limit)},(_,i)=>({...draft(String(i+offset)),
      status:i===0?'draft':'approved'}));
    held.push(()=>offset===drop?reject(new TypeError('dropped')):resolve(json({workspaces,total})));
  });
  const pending=pick('2024-02-01','2024-02-29').then(result,e=>e.code);
  await settle();
  const parallel=calls.length===2;
  let partial=false;
  while(held.length){
    partial||=!!document.querySelector('dialog');
    held.shift()();await settle();
  }
  return {calls,parallel,partial,answer:await pending,stillOpen:!!document.querySelector('dialog')};
}
const cases=[];
for(const args of [[0],[100],[101],[204],[101,0],[101,100]])cases.push(await open(...args));
console.log(JSON.stringify({cases,failures}));process.exit(0);
""")
    first, second, third = ([offset, 100, '2024-02-01', '2024-03-01'] for offset in (0, 100, 200))
    assert [case['calls'] for case in got['cases']] == [
        ['wish', first], ['wish', first], ['wish', first, second], ['wish', first, second, third],
        ['wish', first], ['wish', first, second],
    ]
    assert [case['answer'] for case in got['cases']] == [
        'empty', choices('0'), choices('0', '100'), choices('0', '100', '200'), 'READ_UNAVAILABLE', 'READ_UNAVAILABLE',
    ]
    assert all(c['parallel'] and not c['partial'] and not c['stillOpen'] for c in got['cases'])
    assert not got['failures']
