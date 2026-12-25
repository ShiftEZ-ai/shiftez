"""Two people edit one record (two_editors.ts, issue 4626): what the other person changed is taken over or asked about,
field by field, and what this person typed is never dropped."""
import json
import re
import subprocess

from tests.test_client_form_answers import FORM_DOM

ROW = {'id': 'r1', 'revision': 3, 'name': 'North clinic', 'description': 'Old words', 'mode': 'physical', 'colour': '',
       'short_code': 'NC', 'starts_on': '2026-01-01', 'ends_on': None, 'active': True, 'calendar_id': None}
FORM = {k: v for k, v in ROW.items() if k not in ('id', 'revision')}


def run(client_modules, body, payload):
    script = (FORM_DOM + 'const p=JSON.parse(process.argv[1]);const mod=f=>import(%s+f);' % json.dumps(client_modules.as_uri() + '/')
              + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


MERGE = """const m=await mod('two_editors.js');console.log(JSON.stringify(p.map(c=>{const d=m.differences(c.kind,c.was,c.latest,c.opened,c.now,c.meant||[]);
return {asks:Object.fromEntries(d.map(x=>[x.path,x.asks])),mine:m.merged(c.kind,c.opened,c.now,d,()=>'mine'),theirs:m.merged(c.kind,c.opened,c.now,d,()=>'theirs')};})));process.exit(0);"""


def case(kind='services', was=ROW, latest=None, opened=FORM, now=None, meant=()):
    return {'kind': kind, 'was': was, 'latest': {**was, 'revision': 4, **(latest or {})}, 'opened': opened, 'now': {**opened, **(now or {})}, 'meant': list(meant)}


def test_only_the_fields_both_changed_are_asked_about(client_modules):
    got, = run(client_modules, MERGE, [case(latest={'name': 'North and east', 'mode': 'virtual', 'colour': 'teal'},
                                            now={'name': 'Clinic N', 'description': 'New words', 'colour': 'teal'})])
    assert got['asks'] == {'name': True, 'mode': False}  # the same new colour is no difference
    assert got['theirs'] == {**FORM, 'name': 'North and east', 'mode': 'virtual', 'description': 'New words', 'colour': 'teal'}
    assert got['mine']['name'] == 'Clinic N' and got['mine']['mode'] == 'physical' and got['mine']['description'] == 'New words'


def test_settings_that_belong_together_are_never_mixed_by_themselves(client_modules):
    duty = {**ROW, 'definition': {'colour': 'teal', 'minimum': 2, 'supervision': {'trainees_per_supervisor': 2}}}
    opened = {'name': duty['name'], 'definition': duty['definition']}
    dates, staff, colour, preset, today = run(client_modules, MERGE, [
        case(latest={'ends_on': '2026-07-01'}, now={'starts_on': '2026-03-01'}),
        case('assignment_types', duty, {'definition': {**duty['definition'], 'supervision': None}}, opened, {'definition': {**duty['definition'], 'minimum': 1}}),
        case('assignment_types', duty, {'definition': {**duty['definition'], 'minimum': 3}}, opened, {'definition': {**duty['definition'], 'colour': 'blue'}}),
        case(latest={'ends_on': '2026-07-01'}, opened={**FORM, 'ends_on': '2027-01-01'}, meant=['ends_on']),
        case(was={**ROW, 'active': False, 'configured_active': True}, latest={'active': True}),
    ])
    assert dates['asks'] == {'ends_on': True}
    assert staff['asks'] == {'definition.supervision': True} and staff['mine']['definition']['supervision'] == {'trainees_per_supervisor': 2}
    assert colour['asks'] == {'definition.minimum': False} and colour['theirs']['definition'] == {**duty['definition'], 'colour': 'blue', 'minimum': 3}
    assert preset['asks'] == {'ends_on': True}  # opened from "extend": those dates are this person's change
    assert today['asks'] == {}  # only today's state of a dated record moved, not its switch


def test_a_contact_the_form_leaves_out_stays_with_the_server(client_modules):
    was = {'id': 'p1', 'revision': 1, 'display_name': 'Sam Example', 'work_phone': '100', 'active': True}
    opened = {'display_name': 'Sam Example', 'active': True}  # JSON leaves an undefined work_phone out
    taken, typed = run(client_modules, MERGE.replace('p.map(c=>{', "p.map(c=>{c.opened.work_phone??=undefined;c.now.work_phone??=undefined;"), [
        case('people', was, {'work_phone': '200'}, opened), case('people', was, {'work_phone': '200'}, opened, {'work_phone': '300'})])
    assert taken['asks'] == {'work_phone': False} and 'work_phone' not in taken['theirs'] and taken['mine']['work_phone'] == '100'
    assert typed['asks'] == {'work_phone': True} and 'work_phone' not in typed['theirs'] and typed['mine']['work_phone'] == '300'


def test_the_form_shows_both_versions_and_notices_a_further_change(client_modules):
    later = [{**ROW, 'revision': 4, 'name': 'North and east', 'mode': 'virtual'}, {**ROW, 'revision': 5, 'name': 'North and west', 'mode': 'virtual'}]
    got = run(client_modules, r"""
document.getElementById=()=>null;globalThis.window=globalThis;
const m=await mod('two_editors.js'),dom=await mod('dom.js'),api=await mod('api.js');
let record=p.later[0];globalThis.fetch=async u=>json(String(u).includes('/api/catalogues')?{people:[],services:[record]}:{});
const form=dom.el('form',{}),typed={...p.form};document.body.append(form);
const both=m.twoEditors(form,'services',p.row,()=>({...typed}),(await mod('bulk_change.js')).bulkWords),stale=new api.ApiError('STALE_REVISION','Another session changed this record',409);
const slot=form.querySelector('.two-editors'),radios=()=>slot.querySelectorAll('input'),pick=r=>{for(const x of radios())if(x.attrs.name===r.attrs.name)x.checked=x===r;r.dispatchEvent(new Event('change',{bubbles:true}));};
const lines=()=>slot.querySelectorAll('tr').map(x=>x.textContent),out={hidden:slot.hidden,other:await both.refused(new api.ApiError('NAME_TAKEN','x',409))};
typed.name='Clinic N';
out.shown=[await both.refused(stale),slot.hidden,both.revision(),lines(),radios().map(r=>!!r.checked)];
pick(radios()[0]);out.mine=both.value();
record=p.later[1];await both.refused(stale);
out.again=[both.revision(),lines(),radios().map(r=>!!r.checked)];
pick(radios()[1]);out.theirs=both.value();out.typed=typed;out.failures=failures;
console.log(JSON.stringify(out));process.exit(0);""", {'row': ROW, 'form': FORM, 'later': later})
    assert got['hidden'] is True and got['other'] is False
    shown, hidden, revision, lines, checked = got['shown']
    assert (shown, hidden, revision) == (True, False, 4)
    assert [re.sub(r'\s+', ' ', x) for x in lines][1:] == ['NameClinic NNorth and east', lines[2]] and 'Mode' in lines[2] or 'mode' in lines[2]
    assert checked == [False, False, False, True]  # the name waits for an answer, the mode is taken over
    assert got['mine']['name'] == 'Clinic N' and got['mine']['mode'] == 'virtual'
    assert got['again'][0] == 5 and 'North and west' in got['again'][1][1] and got['again'][2] == [False, False, False, True]
    assert got['theirs']['name'] == 'North and west' and got['typed']['name'] == 'Clinic N' and got['failures'] == []
