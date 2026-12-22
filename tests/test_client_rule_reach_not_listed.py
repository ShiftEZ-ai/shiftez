"""Who a saved rule line reaches (rule_line_reach.ts, issue 373): when the server's detail read does not list the line, as
for a rule switched on after this week's rota was published, the page keeps the plain count; it never says "0 people"."""
from .test_client_rule_line_note import _run_node


def test_a_line_the_detail_read_does_not_list_keeps_its_plain_count(client_modules):
    module = (client_modules / 'rule_line_reach.js').as_uri()
    got = _run_node(client_modules, """
      const {lineReach}=await import(payload.module);
      const line={id:'l1',who:null,where:null,numbers:{max:{value:5,level:'mandatory'}}},ctx={catalogues:{people:[],memberships:[]}};
      const said=async(lines)=>{const r=lineReach(ctx,{day:'2026-12-22',line:()=>line,lines:()=>[line],saved:line,plain:39,label:(f,v)=>v,
        fromSaved:async()=>({lines,counted:true,period:'This week'})});await settle();const x=r.link('who');return typeof x==='string'?x:textOf(x);};
      console.log(JSON.stringify([await said([]),await said([{line_id:'l1',people:[]}]),await said([{line_id:'l1',people:[{person_id:'a'},{person_id:'b'}]}])]));""",
                    {'module': module})
    assert got == ['39 people', '0 people', '2 people']
