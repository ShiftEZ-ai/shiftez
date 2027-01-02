"""Week map drawing cost should follow the visible lines, independent of weekday count."""
from .test_client_which_rule import PAGE, drawn

WEEK = PAGE + r"""
const {RULE_CATALOGUE_V2}=await load('generated_tables');
const service=(id,op='any')=>({field:'service_ids',op,values:[id]});
const duty=id=>({field:'assignment_type_ids',op:'any',values:[id]});
const group=(...conditions)=>({match:'all',conditions});
const row=(id,value,where,more={})=>({id,where,numbers:{min:{value,level:'mandatory'}},weekdays:[0],...more});
let visits=0,reads=0;
// Count accesses to unrelated clinics, including the untimed fallback's literal values.
const unrelated=Array.from({length:64},(_,i)=>row('other'+i,1,group({
  field:'service_ids',op:'any',get values(){reads++;return ['other'+i];}
},duty('shift'))));
const lines=[
  row('hidden',9,null),
  row('future',8,null,{starts_on:'2026-12-29'}),
  row('ended',7,null,{ends_on:entries.day}),
  row('first',2,group(service('b','none'),{match:'any',conditions:[service('b'),duty('shift')]})),
  row('second',3,group(service('a'),duty('shift'))),
  // A named clinic still contributes to Any time even if its predicate excludes the clinic.
  row('fallback',4,group(service('a','none'),duty('extra'))),
  row('next',5,group(service('a'),duty('extra'))),
  ...unrelated
];
const e={...RULE_CATALOGUE_V2.find(x=>x.id==='people_per_session'),rule:{definition:{rule:{lines,settings:{}}}}};
const visible=lines.slice(1).reverse().map((line,n)=>({n,get line(){visits++;return line;}}));
const opened=[];
desk.open=(rule,id)=>opened.push(id);
const rows=ids=>ids.map(id=>({id,name:id}));
Object.assign(ctx.catalogues,{services:rows(['a','b']),assignment_types:rows(['shift','extra']),
  recurring_series:[{assignment_type_id:'shift',definition:{service_ids:['a','b'],
    days:Array.from({length:7},(_,weekday)=>({weekday,start_time:'09:00',end_time:'17:00'}))}}]});
const root=week.weekMap(ctx,desk,[{e,hit:true,lines:visible}]);
const counts=()=>all(root,cls('wr-item-count')).map(n=>n.textContent);
const first=counts(),any=all(root,cls('wr-week-any'))[0],timed=all(root,cls('wr-week-body'))[0];
all(any,cls('wr-block'))[0].click();
all(timed,cls('wr-block')).find(b=>b.getAttribute('aria-label').startsWith('Monday,')).click();
const work={visits,reads,visible:visible.length,unrelated:unrelated.length};
all(root,cls('wr-place'))[1].click();
console.log(JSON.stringify({first,opened,second:counts(),work,
  any:all(root,cls('wr-week-any')).length,blocks:all(root,cls('wr-block')).length}));
process.exit(0);
"""


def test_week_selects_visible_lines_and_prepares_untimed_duties_once_per_draw(client_modules, tmp_path):
    result = drawn(client_modules, WEEK, tmp_path, entries={'entries': [], 'day': '2026-12-28'}, people=[])
    assert result['first'] == ['3']
    assert result['opened'] == ['fallback', 'first']
    assert result['second'] == ['1']
    assert result['any'] == 0
    assert result['blocks'] == 7
    work = result['work']
    assert work['visits'] <= work['visible']
    # One clinic predicate (membership and length) plus one read for fallback literals.
    assert work['reads'] <= 3 * work['unrelated']
