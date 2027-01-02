"""One work_phone value carries one label everywhere (People table, person form, person card, bulk preview),
following the department's configured contact type for legacy_field='work_phone' and falling back cleanly
to the contract default when missing or retired, without ever leaking restricted contacts or types."""
import json
from pathlib import Path
import subprocess

from packages.contracts import schemas as s
from tests.test_client_form_answers import FORM_DOM

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PHONE_LABEL = next(t['name'] for t in s.DEFAULT_CONTACT_TYPES if t['legacy_field'] == 'work_phone')


def _run_contacts(client_modules, expression, payload):
    script = (
        f"globalThis.document={{cookie:''}};"
        f"const m=await import({json.dumps((client_modules / 'contacts.js').as_uri())});"
        f"const input=JSON.parse((await import('node:fs')).readFileSync(0,'utf8'));"
        f"console.log(JSON.stringify({expression}));"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _run_person_form(client_modules, payload):
    body = r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
globalThis.fetch=()=>Promise.resolve(json({}));
const input=JSON.parse((await import('node:fs')).readFileSync(0,'utf8'));
const {catalogueForm}=await import(FORMS);
const {setBulkContext}=await import(BULK);
const {bulkFieldLabel}=await import(BULK_CHANGE);
const labelsOf=(contactTypes,row)=>{
  const c={...ctx,me:{...ctx.me,person_id:'other-person',roles:['coordinator']},
    catalogues:{contact_types:contactTypes,tags:[],people:[]}};
  catalogueForm(c,'people',row);
  const dlg=[...document.querySelectorAll('dialog')].at(-1);
  const phoneInput=dlg.querySelectorAll('input').find(i=>i.attrs.type==='tel');
  const phoneLabel=phoneInput?.parentElement?.querySelector('label')?.textContent??null;
  const allLabels=dlg.querySelectorAll('label').map(l=>l.textContent);
  dlg.remove();
  setBulkContext({conditionFields:()=>[],choices:()=>undefined,permits:()=>true,labelOf:(_,id)=>id,contactTypes:()=>contactTypes});
  const bulkLabel=bulkFieldLabel('people','work_phone');
  return {phoneLabel,bulkLabel,hasHardcodedWorkPhone:allLabels.includes('Work phone')};
};
const out=Object.fromEntries(input.cases.map(c=>[c.name,labelsOf(c.contactTypes,c.row)]));
console.log(JSON.stringify({out,failures}));process.exit(0);
"""
    script = (
        FORM_DOM
        + body.replace('FORMS', json.dumps((client_modules / 'forms.js').as_uri()))
        .replace('BULK_CHANGE', json.dumps((client_modules / 'bulk_change.js').as_uri()))
        .replace('BULK', json.dumps((client_modules / 'bulk.js').as_uri()))
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_contract_bulk_and_default_contact_labels_agree_on_work_phone(client_modules):
    """Contract defaults and generated client defaults expose one label for work_phone (Mobile, never Work phone)."""
    assert DEFAULT_PHONE_LABEL == 'Mobile'
    assert s.BULK_COLLECTIONS['people']['actions']['edit']['fields']['work_phone']['label'] == DEFAULT_PHONE_LABEL
    got = _run_contacts(
        client_modules,
        '{defaultMap:m.DEFAULT_LEGACY_CONTACT_LABELS,defaultCall:m.legacyContactLabel("work_phone")}',
        {},
    )
    assert got['defaultMap']['work_phone'] == DEFAULT_PHONE_LABEL
    assert got['defaultCall'] == DEFAULT_PHONE_LABEL


def test_legacy_contact_label_follows_active_department_contact_type_and_falls_back(client_modules):
    """One shared helper resolves custom active names and falls back cleanly when missing, retired or ended."""
    payload = {
        'day': '2026-12-14',
        'defaultType': [{'legacy_field': 'work_phone', 'name': DEFAULT_PHONE_LABEL, 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}],
        'renamedDept': [{'legacy_field': 'work_phone', 'name': 'Department phone', 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}],
        'renamedOnCall': [{'legacy_field': 'work_phone', 'name': 'On-call mobile', 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}],
        'retired': [{'legacy_field': 'work_phone', 'name': 'Retired phone', 'active': False, 'starts_on': '0001-01-01', 'ends_on': None}],
        'ended': [{'legacy_field': 'work_phone', 'name': 'Ended phone', 'active': True, 'starts_on': '0001-01-01', 'ends_on': '2026-12-14'}],
        'future': [{'legacy_field': 'work_phone', 'name': 'Future phone', 'active': True, 'starts_on': '2027-01-01', 'ends_on': None}],
        'blank': [{'legacy_field': 'work_phone', 'name': '   ', 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}],
        'missing': [{'legacy_field': 'work_extension', 'name': 'Extension', 'active': True}],
        'disclosedCustom': [{'legacy_field': 'work_phone', 'name': 'On-call mobile'}],
    }
    got = _run_contacts(
        client_modules,
        '{'
        'defaultFromType:m.legacyContactLabel("work_phone",[],input.defaultType,undefined,input.day),'
        'renamedDept:m.legacyContactLabel("work_phone",[],input.renamedDept,undefined,input.day),'
        'renamedOnCall:m.legacyContactLabel("work_phone",[],input.renamedOnCall,undefined,input.day),'
        'retired:m.legacyContactLabel("work_phone",[],input.retired,undefined,input.day),'
        'ended:m.legacyContactLabel("work_phone",[],input.ended,undefined,input.day),'
        'future:m.legacyContactLabel("work_phone",[],input.future,undefined,input.day),'
        'blank:m.legacyContactLabel("work_phone",[],input.blank,undefined,input.day),'
        'missing:m.legacyContactLabel("work_phone",[],input.missing,undefined,input.day),'
        'staffDisclosed:m.legacyContactLabel("work_phone",input.disclosedCustom,[],undefined,input.day),'
        'staffHidden:m.legacyContactLabel("work_phone",[],[],undefined,input.day)'
        '}',
        payload,
    )
    assert got == {
        'defaultFromType': DEFAULT_PHONE_LABEL,
        'renamedDept': 'Department phone',
        'renamedOnCall': 'On-call mobile',
        'retired': DEFAULT_PHONE_LABEL,
        'ended': DEFAULT_PHONE_LABEL,
        'future': DEFAULT_PHONE_LABEL,
        'blank': DEFAULT_PHONE_LABEL,
        'missing': DEFAULT_PHONE_LABEL,
        'staffDisclosed': 'On-call mobile',
        'staffHidden': DEFAULT_PHONE_LABEL,
    }


def test_person_form_and_bulk_labels_follow_department_work_phone_contact_type(client_modules):
    """New/Edit person form and bulk diff labels use the department's work_phone contact type and fall back cleanly."""
    default_type = {'legacy_field': 'work_phone', 'name': DEFAULT_PHONE_LABEL, 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}
    renamed_dept = {'legacy_field': 'work_phone', 'name': 'Department phone', 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}
    renamed_oncall = {'legacy_field': 'work_phone', 'name': 'On-call mobile', 'active': True, 'starts_on': '0001-01-01', 'ends_on': None}
    retired = {'legacy_field': 'work_phone', 'name': 'Old line', 'active': False, 'starts_on': '0001-01-01', 'ends_on': None}
    existing_person = {'id': 'p1', 'display_name': 'Synthetic Person', 'work_phone': '+1 555 0100'}

    got = _run_person_form(
        client_modules,
        {
            'cases': [
                {'name': 'default_new', 'contactTypes': [default_type], 'row': None},
                {'name': 'default_edit', 'contactTypes': [default_type], 'row': existing_person},
                {'name': 'renamed_new', 'contactTypes': [renamed_dept], 'row': None},
                {'name': 'renamed_edit', 'contactTypes': [renamed_oncall], 'row': existing_person},
                {'name': 'retired', 'contactTypes': [retired], 'row': existing_person},
                {'name': 'missing', 'contactTypes': [], 'row': existing_person},
            ]
        },
    )
    assert got['failures'] == []
    expected = {
        'default_new': DEFAULT_PHONE_LABEL,
        'default_edit': DEFAULT_PHONE_LABEL,
        'renamed_new': 'Department phone',
        'renamed_edit': 'On-call mobile',
        'retired': DEFAULT_PHONE_LABEL,
        'missing': DEFAULT_PHONE_LABEL,
    }
    for name, want in expected.items():
        case = got['out'][name]
        assert case['phoneLabel'] == want, (name, case)
        assert case['bulkLabel'] == want, (name, case)
        assert case['hasHardcodedWorkPhone'] is False, (name, case)


def test_people_list_and_person_form_share_single_work_phone_label_helper():
    """People table and person form both delegate work_phone labelling to legacyContactLabel without hardcoded Mobile fallback."""
    people_ts = (ROOT / 'apps' / 'web' / 'src' / 'people_page.ts').read_text(encoding='utf-8')
    forms_ts = (ROOT / 'apps' / 'web' / 'src' / 'forms.ts').read_text(encoding='utf-8')
    assert "legacyContactLabel('work_phone',allContacts,configuredContactTypes)" in people_ts
    assert "legacyContactLabel('work_phone',allContacts,configuredContactTypes,'Mobile')" not in people_ts
    assert "legacyContactLabel('work_phone'," in forms_ts
    assert "field('Work phone'" not in forms_ts


def test_renaming_or_retiring_work_phone_contact_type_updates_api_labels_and_preserves_privacy(h):
    """Renaming work_phone updates catalogues, directory and card labels; restricting or retiring hides it from staff."""
    person = h.configure(
        'people',
        {'display_name': 'Synthetic Contact Label Person', 'work_phone': '+1 555 0142'},
    )['record']
    typ = next(t for t in h.get('admin', '/api/contact-types')['contact_types'] if t['legacy_field'] == 'work_phone')
    assert typ['name'] == DEFAULT_PHONE_LABEL

    def update_type(current, **changes):
        payload = {**{k: current[k] for k in s.ContactTypeInput.model_fields}, **changes}
        return h.configure('contact_types', payload, current['id'], current['revision'])['record']

    # Rename to a department-specific label: coordinator catalogues, staff directory, and card all report the new name.
    typ = update_type(typ, name='Department phone')
    cat_type = next(t for t in h.get('coordinator', '/api/catalogues')['contact_types'] if t['legacy_field'] == 'work_phone')
    assert cat_type['name'] == 'Department phone'
    assert cat_type['active'] is True

    staff_dir = next(p for p in h.get('staff', '/api/directory')['people'] if p['id'] == person['id'])
    staff_phone = next(c for c in staff_dir['contacts'] if c['legacy_field'] == 'work_phone')
    assert staff_phone['name'] == 'Department phone'
    assert staff_phone['value'] == '+1 555 0142'

    card = h.get('staff', f"/api/people/{person['id']}/card")
    card_phone = next(c for c in card['contacts'] if c['legacy_field'] == 'work_phone')
    assert card_phone['name'] == 'Department phone'

    # Restrict visibility to self_and_admins and rename: staff sees neither the phone value nor the renamed type.
    typ = update_type(typ, name='Admin only line', visibility={'mode': 'self_and_admins', 'roles': []})
    staff_dir_restricted = next(p for p in h.get('staff', '/api/directory')['people'] if p['id'] == person['id'])
    assert 'work_phone' not in staff_dir_restricted
    assert not any(c['legacy_field'] == 'work_phone' for c in staff_dir_restricted.get('contacts', ()))
    card_restricted = h.get('staff', f"/api/people/{person['id']}/card")
    assert not any(c['legacy_field'] == 'work_phone' for c in card_restricted['contacts'])

    # Retire the contact type: directory and card stop disclosing it, and catalogues mark it inactive for clean fallback.
    typ = update_type(typ, name='Retired line', visibility={'mode': 'everyone', 'roles': []}, active=False)
    cat_retired = next(t for t in h.get('coordinator', '/api/catalogues')['contact_types'] if t['legacy_field'] == 'work_phone')
    assert cat_retired['active'] is False
    staff_dir_retired = next(p for p in h.get('staff', '/api/directory')['people'] if p['id'] == person['id'])
    assert not any(c['legacy_field'] == 'work_phone' for c in staff_dir_retired.get('contacts', ()))
