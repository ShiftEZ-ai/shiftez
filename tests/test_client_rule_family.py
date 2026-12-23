"""A policy family's conflicting versions in words, and the lines a consolidation leaves, from the compiled client in Node."""
import json
import subprocess


def run(client_modules, expr, data):
    script = (f"const m=await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const i=JSON.parse(process.argv[1]);"
              f"console.log(JSON.stringify({expr}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(data)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def version(**fields):
    return {'source': 'rota_only', 'name': 'Night cap', 'workspace_name': 'October rota', 'revision': 2, 'status': 'active',
            'effective_from': '2026-10-04', 'effective_to': '2026-10-11', 'reason': None, **fields}


def test_a_version_names_its_source_rota_revision_dates_and_why_it_stays(client_modules):
    rota, catalogue, stays = run(client_modules, 'i.map(m.familyVersionWords)', [
        version(), version(source='catalogue', name='Duties per week', workspace_name=None, effective_to=None, status='proposed'),
        version(source='legacy', workspace_name=None, reason='it has person exceptions')])
    assert rota.startswith('Rota-only rule “Night cap” · October rota · version 2 · ')
    assert '10 Oct' in rota and '11 Oct' not in rota  # the end is not included
    assert catalogue.startswith('This rule “Duties per week” · version 2 · ') and catalogue.endswith('waiting for approval')
    assert stays.startswith('Older rule “Night cap”') and stays.endswith('stays: it has person exceptions')


def test_a_replaced_line_says_its_old_and_its_new_number(client_modules):
    entry = {'id': 'duties_per_week', 'catalogue_version': 1, 'numbers': {'min': [], 'max': [], 'target': []}, 'unit': 'duties'}
    was, stricter = ({'id': ident, 'who': None, 'where': None, 'numbers': {'max': {'value': value, 'level': 'mandatory'}}}
                     for ident, value in (('a', 5), ('b', 3)))
    changed, kept, gone = run(client_modules, "i.lines.map(l=>m.replacedLineWords(i.entry,l,{label:(k,v)=>v,tag:()=>undefined}))", {
        'entry': entry, 'lines': [{'was': was, 'now': [stricter]}, {'was': was, 'now': [was]}, {'was': was, 'now': []}]})
    assert len(changed) == 1 and '5 → ' in changed[0] and '3' in changed[0].split('→')[1]
    assert kept[0].endswith('(kept)') and gone[0].endswith('→ no line for the same people, places and dates')


def test_the_joined_lines_keep_their_place_and_new_ones_follow(client_modules):
    saved = [{'id': 'a', 'n': 1}, {'id': 'b', 'n': 1}, {'id': 'c', 'n': 1}]
    lines = run(client_modules, 'm.familyLines(i.saved,i.resolution)', {'saved': saved, 'resolution': {
        'changed_lines': [{'id': 'd', 'n': 2}, {'id': 'a', 'n': 2}], 'removed_line_ids': ['b']}})
    assert lines == [{'id': 'a', 'n': 2}, {'id': 'c', 'n': 1}, {'id': 'd', 'n': 2}]
