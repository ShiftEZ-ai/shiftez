"""maintenance (maintenance): a settings form saves on the revision its shown values were read at (settings_base.ts drawnBase), never
one read again at the click. A background refresh replaces the account (`me=account`, app.ts refreshOnce) before it
decides not to redraw a form in use; a revision read from `me` at the click then belongs to values the form never
showed, the server's stale check passes, and the form's old values overwrite the other person's save without a word.
The real compiled module in Node (no DOM), the forms' wiring (Names & codes in app.ts, every other section in settings_pages.ts), and the server's side of both outcomes."""
import json
import re
import subprocess
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts'
SECTIONS = APP.with_name('settings_pages.ts')


def test_the_save_sends_the_revision_the_form_was_drawn_at_after_the_account_is_replaced(client_modules):
    script = (f"const m=await import({json.dumps((client_modules/'settings_base.js').as_uri())});"
              "let me={department:{id:'d1',revision:5}};const base=m.drawnBase(me.department);"
              # The refresh replaces the account with the server's newer one while the form stays as drawn.
              "me={department:{id:'d1',revision:6}};const replaced=[base.id,base.revision,me.department.revision];"
              # A reply patched into the same object (settingsSaved, independentSaved) does not move it either.
              "const kept={id:'d1',revision:5},b=m.drawnBase(kept);kept.revision=7;"
              "console.log(JSON.stringify({replaced,patched:b.revision}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    # Read at the click the save would carry 6 (the last number): the drawn base still says 5, which the server refuses.
    assert json.loads(out.stdout) == {'replaced': ['d1', 5, 6], 'patched': 5}


def test_forms_that_send_drawn_display_values_save_on_their_drawn_base():
    source = APP.read_text(encoding='utf-8')
    # Names & codes: the department.display save whose payload is the whole draft the form showed.
    [line] = [line for line in source.splitlines() if "command('department.display',{...draft" in line]
    assert re.search(r"reason\},base\.id,base\.revision\)", line), line
    assert 'me!' not in line.split('notify(')[0], line
    assert source.count('const base=drawnBase(me!.department)') == 1
    # The other settings sections: each command carries the revisions its values were drawn at, never the account's.
    sections = SECTIONS.read_text(encoding='utf-8')
    assert sections.count('send:(now,reason)=>') == 4
    assert len(re.findall(r'base\.dept\.id,base\.(?:org|dept)\.revision\)', sections)) == 3
    assert sections.count('reason},base.org.id,base.org.revision)') == 1  # the organisation's own page
    assert not re.search(r'host\.me\(\)[^;\n]*\.revision', sections)
    assert sections.count('drawnBase(dept)') == 4
    # Refusals and deferred live updates share watchChangedWhileEditing (changed_while_editing.ts), not bare dialog errors.
    assert source.count('watchChangedWhileEditing(') == 1 and sections.count('watchChangedWhileEditing(') == 1
    assert source.count('stale?.refused(e)') == 1 and sections.count('stale.refused(e)') == 1
    # The pages drawn by the same function from their own modules send the revision they were drawn at too.
    auto = (APP.parent / 'autoschedule_settings.ts').read_text(encoding='utf-8')
    assert auto.count('department_revision:base.dept.revision') == 1 and 'reason},base.dept.id,base.org.revision)' in auto
    branding = (APP.parent / 'branding_settings.ts').read_text(encoding='utf-8')
    assert "...images,reason},undefined,b.revision)" in branding and "{reason},undefined,b.revision)" in branding


def test_the_server_refuses_the_drawn_revision_and_would_overwrite_on_the_newer_one(h):
    drawn = h.get('admin', '/api/me')['department']                       # admin A opens Display defaults
    shown = {'names_default': 'full', 'ignore_al_prefix': True, 'avoid_duplicate_codes': True, 'tags': []}
    theirs = h.command('admin', 'department.display', {**shown, 'names_default': 'code', 'reason': 'B changes names'},
                       drawn['id'], drawn['revision'])['department']      # admin B saves meanwhile
    mine = {**shown, 'avoid_duplicate_codes': False, 'reason': 'A saves the form as drawn'}
    # The fix: on the revision A's form was drawn at, the save is refused and B's change stands.
    refused = h.command('admin', 'department.display', mine, drawn['id'], drawn['revision'], status=409)
    assert 'STALE_REVISION' in json.dumps(refused)
    assert h.get('admin', '/api/me')['department']['display_settings']['names_default'] == 'code'
    # The defect: the same form sent on the refreshed account's revision passes and takes B's change back.
    h.command('admin', 'department.display', mine, drawn['id'], theirs['revision'])
    assert h.get('admin', '/api/me')['department']['display_settings']['names_default'] == 'full'
