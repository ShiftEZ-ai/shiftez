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


def test_invite_dropped_page_blocks_save_and_manual_retry_restarts_with_small_pages(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + """
const calls=[];
globalThis.fetch=async url=>{
  const p=new URLSearchParams(url.split('?')[1]);
  calls.push(Object.fromEntries(p));
  if(calls.length===2)throw new TypeError('offline');
  const first=p.get('offset')==='0';
  return Response.json({people:[{id:first?'a':'b',name:first?'Alpha':'Bravo'}],sharing:false,has_more:first});
};
const scope=m.peoplePickerScope(),field=scope.picker('Invite');
await scope.load();
let blocked=false;
try{scope.requireReady()}catch{blocked=true}
const disabled=field.input.disabled;
await scope.again();
scope.requireReady();
console.log(JSON.stringify({calls,blocked,disabled,ids:field.input.options.map(o=>o.value).filter(Boolean)}));
process.exit(0);
""")
    assert result == {'calls': [{'offset': '0', 'local_batch': 'true'}, {'offset': '1', 'local_batch': 'true'},
                                {'offset': '0'}, {'offset': '1'}],
                      'blocked': True, 'disabled': True, 'ids': ['a', 'b']}
