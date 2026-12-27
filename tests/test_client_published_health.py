"""The footer of a published rota never says "All clear" beside something that waits (#4574)."""
import json

import pytest

from .test_client_app_fragments import cut
from .test_client_fix_list_unread_rota import run_node


@pytest.mark.parametrize('counts,absent,problem,clear', [
    ({}, 0, False, True),
    ({'could': 2}, 0, False, True),
    ({}, 1, False, False),
    ({'could': 2}, 1, False, False),   # somebody is missing from a duty while something could improve
    ({'could': 2}, 0, True, False),
    ({'could': 2, 'extra_cover_sessions': 1}, 0, False, False),
    ({'extra_cover_sessions': 1}, 0, False, False),
    ({'must': 1}, 1, False, False),
], ids=['nothing', 'could improve', 'absent', 'absent, could improve', 'rule problem', 'extra cover, could improve', 'extra cover', 'must fix'])
def test_all_clear_stands_alone(client_modules, counts, absent, problem, clear):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_node(client_modules, r"""
const {el,icon}=await loadModule('dom.js'),{fixPills}=await loadModule('fix_list.js');
const pill=words=>el('button',{class:'health-pill err'},words);
const rotaRows=[],openNotice=()=>{},proposalShown=()=>false,ruleProblemPill=()=>""" + ("pill('A rule does nothing')" if problem else 'null') + r""";
const absencePill=absent=>pill(absent.length+' unavailable on duty'),healthPill=(data,tone,name,text)=>pill(text),EXTRA_COVER_OPEN=String;
const mustWords=String,shownScore=()=>null;
""" + cut(source, r'\n(function healthPills\(.*?\n\})\n') + r"""
const data={workspace:{id:'r1',status:'published',starts_on:'2027-03-01',ends_on:'2027-03-08',validation:{}},shifts:[{id:'s1'}]};
const counts={must:0,could:0,sessions_with_gaps:0,blocking:0,advisory:0,extra_cover_sessions:0,...""" + json.dumps(counts) + r"""};
const said=fresh=>healthPills(data,fresh,counts,Array.from({length:""" + str(absent) + r"""},(_,n)=>({shift_id:'s1',person_id:'p'+n}))).textContent;
console.log(JSON.stringify([said(true).includes('All clear'),said(false).includes('Was clear'),said(true)]));""")
    assert got[:2] == [clear, clear], got
    assert ('unavailable on duty' in got[2]) == bool(absent)
