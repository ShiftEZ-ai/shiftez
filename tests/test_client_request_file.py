"""Save events are observable by the whole page. File reasons travel to the command only."""

from .test_client_read_recovery import run


def test_request_file_reason_never_reaches_save_events_including_refusals(client_modules):
    run(client_modules, r"""
{
const secret='Synthetic reason for a request',events=[],sent=[];
const body={reason:'Request file import',request_import:[{row:2,fingerprint:'a'.repeat(64)}],
  items:[{item_kind:'request.create',payload:{person_id:'p1',import_row_no:2,private_reason:secret}}]};
for(const name of ['rota-save-pending','rota-saving','rota-save-settled','rota-save-failed','rota-saved']){
  window.addEventListener(name,e=>events.push({name,detail:e.detail}));
}
globalThis.fetch=async(path,options)=>{
  assert.equal(path,'/api/commands');
  sent.push(JSON.parse(options.body));
  return sent.length===1?fail(409):json({items:[],counts:{},count:0,staged_count:0});
};
await assert.rejects(api.command('bulk.apply',body,undefined,undefined,'first'),e=>e.status===409);
await api.command('bulk.apply',body,undefined,undefined,'second');
assert.deepEqual(sent.map(x=>x.payload.items[0].payload.private_reason),[secret,secret]);
for(const name of ['rota-save-pending','rota-saving','rota-save-settled','rota-save-failed','rota-saved'])
  assert.ok(events.some(e=>e.name===name),name);
assert.equal(JSON.stringify(events).includes(secret),false);
assert.equal(JSON.stringify(events).includes(body.request_import[0].fingerprint),false);
}
""")
