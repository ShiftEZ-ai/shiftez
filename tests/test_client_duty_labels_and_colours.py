"""What the Schedule calls and colours a duty type, from the server's own answers in the real compiled client in Node:
planners read the catalogue and staff the light list of /api/me, and both get the same hue; an open draft says a renamed
type's new name and code, and an issued duty keeps the ones it was published with. Synthetic records only."""
import json
import subprocess

from .test_browser_schedule import at, checked
from .test_client_app_fragments import cut


def run(client_modules, body, data):
    script = ('const at=n=>import(process.argv[1]+n);const [dom,week,item]=await Promise.all(["dom.js","planner_week.js","schedule_item.js"].map(at));'
              'const {setTypeColours}=dom,i=JSON.parse(process.argv[2]);' + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, client_modules.as_uri() + '/', json.dumps(data)],
                         capture_output=True, text=True, timeout=15)
    assert not out.returncode, out.stderr[-2000:]
    return json.loads(out.stdout)


def test_planners_and_staff_see_each_duty_type_in_the_same_one_of_four_hues(client_modules, h):
    names = ('Distinguished Clinic', 'Urgent Care Walk-in', 'Teleconsultation', 'Otorhinolaryngology')
    w = h.workspace('Colourful week', '2026-10-11', '2026-10-18')
    for i, name in enumerate(names):
        typ = h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01', 'definition': {}})['record']['id']
        w = h.shift(w, *at(12 + i), people=[h.seed['people'][0]], typ=typ)['workspace']
    h.publish(w)
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    learns = {'coordinator': cut(app, r'\n +(setTypeColours\(catalogues\.assignment_types \|\| \[\]\);)'),
              'staff': cut(app, r'\n +(if \(!catalogues\.assignment_types\)\s+setTypeColours\(me\.duty_types \|\| \[\]\);)')}

    def hues(role):
        catalogues = h.get(role, '/api/catalogues') if role == 'coordinator' else {}
        shifts = h.get(role, '/api/schedule/sessions?start=2026-10-11&end=2026-10-18')['shifts']
        return run(client_modules, 'const {me,catalogues,shifts}=i;' + learns[role]
                   + 'console.log(JSON.stringify(Object.fromEntries(shifts.map(s=>[s.type_snapshot.name,week.dutyColour(s)]))));',
                   {'me': h.get(role, '/api/me'), 'catalogues': catalogues, 'shifts': shifts})
    planner = hues('coordinator')
    assert set(planner) == set(names) and len(set(planner.values())) == 4, planner
    assert hues('staff') == planner


def test_a_renamed_type_is_renamed_in_the_draft_and_keeps_its_issued_code(client_modules, h):
    value = {'name': 'Routine duty', 'short_code': '', 'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 1}]}}
    typ = h.configure('assignment_types', value)['record']
    h.publish(h.shift(h.workspace('Issued rota', '2026-10-04', '2026-10-05'), typ=typ['id'])['workspace'])
    draft = checked(h, h.shift(h.workspace('Draft rota', '2026-10-05', '2026-10-11'), *at(5), typ=typ['id'])['workspace'])
    h.configure('assignment_types', {**value, 'name': 'Extended duty', 'short_code': 'EXT'}, typ['id'], typ['revision'])
    shifts = {'whole': h.detail(draft)['shifts'],
              'schedule': h.get('coordinator', f"/api/workspaces/{draft['id']}?view=schedule")['shifts'],
              'issued': h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-05')['shifts']}
    assert all(len(found) == 1 for found in shifts.values()), shifts
    # The People chip's two words: the drawn code and the duty its accessible name starts with.
    assert run(client_modules, "const said=(s,key)=>item.itemParts(i,s,'','UTC',[{key,on:true,form:'chip'}],key==='code'?{only:item.ITEM_DRAWS.chip}:{}).map(p=>p.text);"
               'console.log(JSON.stringify(Object.fromEntries(Object.entries(i.shifts).map(([k,[s]])=>[k,[said(s,"code"),said(s,"duty")]]))));',
               {'catalogues': h.get('coordinator', '/api/catalogues'), 'shifts': shifts}) == {
        'whole': [['EXT'], ['Extended duty']], 'schedule': [['EXT'], ['Extended duty']], 'issued': [['RD'], ['Routine duty']]}
