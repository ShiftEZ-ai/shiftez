"""The picker asks for larger local pages but follows the server's actual page boundaries."""
from .test_client_autoschedule_live import CLICKS, FAKE_DOM, node
from .test_client_people_picker import NOTE_DOM, SELECT_DOM


def test_local_pages_follow_returned_count_even_when_an_older_server_ignores_the_hint(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + """
const roster=Array.from({length:401},(_,i)=>({id:String(i),name:'Person '+i}));
async function edit(sizes) {
  const calls=[];
  globalThis.fetch=async url=>{
    const p=new URLSearchParams(url.split('?')[1]),start=Number(p.get('offset'));
    calls.push(Object.fromEntries(p));
    const end=start+sizes.shift();
    return Response.json({people:roster.slice(start,end),sharing:false,has_more:end<roster.length,
      ...(p.has('shift_id')?{saved_people:{former:'Saved name'}}:{})});
  };
  const scope=m.peoplePickerScope('ws',undefined,'shift');
  const field=scope.picker('Participant',{value:'former',saved:{value:'former',label:'Unknown'}});
  await scope.load('2026-10-06');
  scope.requireReady('2026-10-06');
  return {calls,selected:field.input.selectedOptions[0].label,ids:field.input.options.map(o=>o.value).sort()};
}
console.log(JSON.stringify([await edit([401]),await edit([200,200,200]),await edit([201,200,200])]));
process.exit(0);
""")
    for actual, offsets in zip(result, ([0], [0, 199, 398], [0, 200, 399]), strict=True):
        assert actual['calls'] == [
            {'offset': str(offset), 'workspace_id': 'ws', 'day': '2026-10-06', 'local_batch': 'true', 'consistent': 'true',
             **({} if offset else {'shift_id': 'shift'})} for offset in offsets]
        assert actual['selected'] == 'Saved name'
        assert actual['ids'] == sorted([*map(str, range(401)), 'former'])


def test_a_shifted_or_stalled_page_blocks_selection_until_a_fresh_read(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + """
async function scenario(change) {
  const rows=['b','c','d','e','f'].map(id=>({id,name:id.toUpperCase()})),offsets=[];
  globalThis.fetch=async url=>{
    const start=Number(new URLSearchParams(url.split('?')[1]).get('offset'));
    offsets.push(start);
    if(offsets.length===2){
      if(change==='insert')rows.unshift({id:'a',name:'A'});
      if(change==='delete')rows.shift();
      if(change==='rename')rows.push({...rows.shift(),name:'Z'});
      if(change==='boundary')rows[2].name='Delta';
      if(change==='duplicate')return Response.json({people:[rows[2],rows[0]],sharing:false,has_more:false});
      if(change==='empty')return Response.json({people:[],sharing:false,has_more:true});
    }
    return Response.json({people:rows.slice(start,start+3),sharing:false,has_more:start+3<rows.length});
  };
  const scope=m.peoplePickerScope('ws'),field=scope.picker('Participant'),day='2026-10-06';
  document.body??=new N('body');
  document.body.append(scope.status);
  await scope.load(day);
  let blocked=false;
  try{scope.requireReady(day)}catch{blocked=true}
  const retry=scope.status.querySelector('.read-failed')?.kids.find(k=>k.tag==='button');
  const failed=[blocked,field.input.disabled,retry?.getAttribute('aria-label'),offsets.slice()];
  if(retry){retry.click();await scope.pending();}
  return {failed,restarted:offsets[2],ready:scope.ready(day),ids:field.input.options.map(o=>o.value).filter(Boolean)};
}
const result={};
for(const change of ['insert','delete','rename','boundary','duplicate','empty'])result[change]=await scenario(change);
console.log(JSON.stringify(result));process.exit(0);
""")
    for change, expected in {'insert': 'abcdef', 'delete': 'cdef', 'rename': 'cdefb',
                             'boundary': 'bcdef', 'duplicate': 'bcdef', 'empty': 'bcdef'}.items():
        assert result[change] == {'failed': [True, True, 'Retry loading the people list', [0, 2]],
                                  'restarted': 0, 'ready': True, 'ids': list(expected)}


def test_shift_failed_page_requires_manual_retry_then_batches_again_on_the_next_day(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + """
const calls=[];
globalThis.fetch=async url=>{
  const p=new URLSearchParams(url.split('?')[1]);
  calls.push([p.get('day'),p.get('offset'),p.has('local_batch')]);
  if(calls.length===2||calls.length===3)throw new TypeError('offline');
  const first=p.get('offset')==='0';
  return Response.json({people:[{id:first?'a':'b',name:first?'Alpha':'Bravo'}],sharing:false,has_more:first});
};
const scope=m.peoplePickerScope('ws'),field=scope.picker('Participant');
const day='2026-10-06',next='2026-10-07';
const status=()=>{
  let blocked=false;
  try{scope.requireReady(day)}catch{blocked=true}
  return [calls.length,blocked,field.input.disabled,!!scope.failed()];
};
await scope.load(day);
const failed=status();
await scope.again();
const retryFailed=status();
await scope.again();
const ready=status(),ids=field.input.options.map(o=>o.value).filter(Boolean);
await scope.load(next);
scope.requireReady(next);
console.log(JSON.stringify({calls,failed,retryFailed,ready,ids}));
process.exit(0);
""")
    day, next_day = '2026-10-06', '2026-10-07'
    assert result == {
        'calls': [[day, '0', True], [day, '1', True], [day, '0', False], [day, '0', False],
                  [day, '1', False], [next_day, '0', True], [next_day, '1', True]],
        'failed': [2, True, True, True], 'retryFailed': [3, True, True, True],
        'ready': [5, False, False, False], 'ids': ['a', 'b']}


def test_invite_profile_is_optional_when_the_second_page_fails(client_modules):
    from .test_client_read_recovery import run
    from .test_client_supervisor_options import ACCOUNT, SUPERVISION

    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {inviteDialog}=await mod('accounts.js');
const serve=globalThis.fetch,reads=[];
globalThis.fetch=async(path,opts)=>{
  if(!path.startsWith('/api/people-picker?'))return serve(path,opts);
  reads.push(Object.fromEntries(new URLSearchParams(path.split('?')[1])));
  if(reads.length===2)throw new TypeError('offline');
  return json({people:[{id:'p1',name:'Synthetic'}],sharing:false,has_more:true});
};
inviteDialog([],async()=>{},[{value:'staff',label:'Staff'}]);await settle();
const form=document.querySelectorAll('form').at(-1);
assert.equal(named(form,'Their staff profile').disabled,true);
assert.deepEqual(reads,[{offset:'0',local_batch:'true',consistent:'true'},{offset:'1',local_batch:'true',consistent:'true'}]);
change(named(form,'Name shown in the app'),'Synthetic');
change(named(form,'Email'),'synthetic@example.test');
form.querySelector('textarea').value='Synthetic test';
submit(form);await issued.promise;
assert.equal(writes.length,1);
assert.equal(writes[0].kind,'account.invite');
assert.equal(writes[0].payload.person_id,null);
""")


def test_snapshot_rejects_earlier_edits_even_when_count_and_boundary_match(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + """
async function edit(size,change) {
  const rows=Array.from({length:size},(_,i)=>({id:String(i),name:'Person '+String(i).padStart(5,'0')}));
  const calls=[],limit=size===401?200:4000;
  let snapshot=change==='upgrade'?undefined:'first',saved={former:'Original supervisor'};
  globalThis.fetch=async url=>{
    const p=new URLSearchParams(url.split('?')[1]),start=Number(p.get('offset'));
    calls.push([start,p.get('shift_id'),p.get('consistent')]);
    if(calls.length===2){
      if(change==='replace')rows[0].id='replacement';
      if(change==='rename')rows[0].name='Edited';
      if(change==='supervisor')saved={other:'Different supervisor'};
      snapshot=change==='downgrade'?undefined:'second';
    }
    return Response.json({people:rows.slice(start,start+limit),sharing:false,has_more:start+limit<size,snapshot,
      ...(p.has('shift_id')&&!start?{saved_people:saved}:{})});
  };
  const scope=m.peoplePickerScope('ws',undefined,'shift'),day='2026-10-06';
  const field=scope.picker('Supervisor',{value:'former',saved:{value:'former',label:'Initial'}});
  await scope.load(day);
  let refused=false;
  try{scope.requireReady(day)}catch{refused=true}
  const before=[refused,field.input.disabled,field.input.options.length,!!scope.failed(),calls.length];
  await scope.again();
  const labels=new Map(field.input.options.map(o=>[o.value,o.textContent]));
  return {size,change,before,calls,ready:scope.ready(day),first:labels.get('0')??null,
          replacement:labels.has('replacement'),saved:labels.get('former')??null};
}
const results=[];
for(const size of [401,8001])for(const change of ['replace','rename','supervisor','upgrade','downgrade'])
  results.push(await edit(size,change));
console.log(JSON.stringify(results));process.exit(0);
""")
    assert len(result) == 10
    for case in result:
        change = case['change']
        step = 199 if case['size'] == 401 else 3999
        assert case['before'] == [True, True, 1, True, 2], case
        first = [0, 'shift', 'true']
        tagged = ['shift', 'true']
        legacy = [None, 'true']
        retry = legacy if change == 'downgrade' else tagged
        assert case['calls'] == [first, [step, *(legacy if change == 'upgrade' else tagged)],
                                 first, [step, *retry], [2 * step, *retry]]
        assert case['ready']
        assert case['first'] == {'replace': None, 'rename': 'Edited'}.get(change, 'Person 00000')
        assert case['replacement'] == (change == 'replace')
        assert case['saved'] == (None if change == 'supervisor' else 'Original supervisor')


def test_retained_search_pages_share_the_load_snapshot_and_stop_sibling_reads(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + """
const calls=[],day='2026-10-06',next='2026-10-07';
let attempt=0,aborted=false;
globalThis.fetch=async (url,{signal})=>{
  const p=new URLSearchParams(url.split('?')[1]),q=p.get('q'),offset=Number(p.get('offset'));
  calls.push([q,offset,p.get('consistent'),p.get('shift_id')]);
  if(!q)attempt++;
  const page=(people,more=false,snapshot=String(attempt))=>Response.json({
    people,sharing:true,has_more:more,snapshot,...(!q?{saved_people:{saved:'Saved '+attempt}}:{})});
  if(!q)return page([{id:'local',name:'Local '+attempt}]);
  if(attempt===2&&q==='Beta')return await new Promise((_,reject)=>signal.addEventListener('abort',()=>{
    aborted=true;reject(new DOMException('Stopped','AbortError'));
  }));
  if(!offset&&q==='Alpha')return page([{id:'other',name:'Alpha other',ambiguous:false}],true);
  return page([{id:q,name:q+' refreshed',ambiguous:false}],false,attempt===2?'changed':String(attempt));
};
const scope=m.peoplePickerScope('ws',undefined,'shift');
const saved=scope.picker('Saved',{value:'saved',saved:{value:'saved',label:'Initial'}});
const fields=['Alpha','Beta'].map(name=>scope.picker(name));
await scope.load(day);
for(const [i,name] of ['Alpha','Beta'].entries()){
  const input=fields[i].input,option=new Option(name,name);
  option.dataset.searchOnly='';input.add(option);input.value=name;input.dispatchEvent(new Event('change'));
}
await scope.load(next);
const labels=()=>[saved,...fields].map(f=>f.input.selectedOptions[0]?.label);
const failed=[!!scope.failed(),aborted,fields.every(f=>f.input.disabled),labels()];
await scope.again();
console.log(JSON.stringify({failed,ready:scope.ready(next),labels:labels(),calls}));process.exit(0);
""")
    assert result['failed'] == [True, True, True, ['Saved 1', 'Alpha', 'Beta']]
    assert result['ready'] and result['labels'] == ['Saved 3', 'Alpha refreshed', 'Beta refreshed']
    assert result['calls'] == [[query, offset, 'true', 'shift'] for query, offset in
                               [(None, 0)] + [(None, 0), ('Alpha', 0), ('Beta', 0), ('Alpha', 1)] * 2]
