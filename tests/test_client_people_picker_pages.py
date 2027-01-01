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
console.log(JSON.stringify([await edit([401]),await edit([200,200,200]),await edit([201,200])]));
process.exit(0);
""")
    for actual, offsets in zip(result, ([0], [0, 200, 400], [0, 201]), strict=True):
        assert actual['calls'] == [
            {'offset': str(offset), 'workspace_id': 'ws', 'day': '2026-10-06', 'local_batch': 'true',
             **({} if offset else {'shift_id': 'shift'})} for offset in offsets]
        assert actual['selected'] == 'Saved name'
        assert actual['ids'] == sorted([*map(str, range(401)), 'former'])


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
assert.deepEqual(reads,[{offset:'0',local_batch:'true'},{offset:'1',local_batch:'true'}]);
change(named(form,'Name shown in the app'),'Synthetic');
change(named(form,'Email'),'synthetic@example.test');
form.querySelector('textarea').value='Synthetic test';
submit(form);await issued.promise;
assert.equal(writes.length,1);
assert.equal(writes[0].kind,'account.invite');
assert.equal(writes[0].payload.person_id,null);
""")
