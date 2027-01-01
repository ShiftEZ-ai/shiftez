"""Home's list of what needs you and the Rules page's organisation floors, drawn by the compiled client in Node from a
given answer. That each is on its page is tested there: test_browser_fe_c4.py, test_browser_dept_org_floors.py."""
import json
import os
from pathlib import Path
import subprocess

from packages.contracts.schemas import ABSENCE_REPORT_LABEL

PAGE = Path(__file__).with_name('window_page.mjs').resolve().as_uri()


def run(client_modules, script):
    """The value `script` returns, in a page of window_page.mjs; `mod` loads a module of the client."""
    source = (f"import {{failures,settle,body}} from {json.dumps(PAGE)};import {{pathToFileURL}} from 'node:url';"
              "const mod=f=>import(new URL(f,pathToFileURL(process.env.CLIENT+'/')));"
              f"const out=await (async()=>{{{script}}})();if(failures.length)throw new Error(failures.join('\\n'));"
              "console.log(JSON.stringify(out));")
    done = subprocess.run(['node', '--input-type=module', '-e', source], capture_output=True, text=True, timeout=60,
                          env={**os.environ, 'CLIENT': str(client_modules)})
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout)


def test_one_reported_absence_is_one_home_row(client_modules):
    rows = run(client_modules, """const H=await mod('home.js');
      const ctx={me:{organisation:{timezone:'Etc/GMT-2'},person_id:'me'},catalogues:{people:[{id:'p1',display_name:'Hugo Young'}]},navigate(){},setWorkspace(){}};
      const x={person_id:'p1',person:'Hugo Young',start:'2026-11-06T10:00:00Z',end:'2026-11-06T13:00:00Z',shift_id:'s',publication_id:'pub'};
      const needs=conflict=>H.needsOf(ctx,{},{attention:[{key:'published_absence_conflicts',count:1,sample:[conflict],action:{key:'amend_publication'}},
        {key:'absence_reported',count:1,sample:[{...x,status:'approved',replace_action:{shift_id:'s',assignment_id:'a'}}]}],rotas:0,my_requests:[],recent_changes:[]});
      return [needs(x).map(r=>[r.title,r.action]),needs({...x,shift_id:'another'}).length,needs({...x,person_id:'p2'}).length];""")
    assert rows == [[[ABSENCE_REPORT_LABEL, 'Replace']], 2, 2]


FLOORS = """const V=await mod('org_floors_view.js');const host=document.createElement('div');body.append(host);
  const floor=(id,more={})=>({id,name:'Synthetic '+id,kind:'min_rest',status:'active',starts_on:'2020-01-01',ends_on:null,
    definition:{rule:{kind:'min_rest',hours:11},scope:{}},...more});
  const ctx={me:{organisation:{timezone:'Etc/GMT-2'}},catalogues:{},navigate(){}};
  const draw=async floors=>{host.replaceChildren();await V.mountOrganisationFloors(ctx,host,Promise.resolve({floors,can_manage:false}));await settle();
    return {groups:host.querySelectorAll('.org-floors-group').length,rows:host.querySelectorAll('.org-floor-row').map(n=>n.textContent),
      count:host.querySelector('.org-floor-count')?.textContent??null,open:!!host.querySelector('details')?.open};};"""


def test_rules_stays_quiet_when_no_active_org_floor(client_modules):
    drawn = run(client_modules, FLOORS + """return [await draw([]),await draw([floor('retired',{status:'retired'}),
      floor('future',{starts_on:'2099-01-01'}),floor('ended',{ends_on:'2021-01-01'})])];""")
    assert drawn == [{'groups': 0, 'rows': [], 'count': None, 'open': False}] * 2


def test_only_the_floors_in_force_are_listed(client_modules):
    drawn = run(client_modules, FLOORS + "return await draw([floor('rest'),floor('retired',{status:'retired'})]);")
    assert (drawn['groups'], drawn['count'], drawn['open'], len(drawn['rows'])) == (1, '1 active', True, 1)
    assert 'Synthetic rest' in drawn['rows'][0] and 'At least 11 hours rest between duties.' in drawn['rows'][0]
