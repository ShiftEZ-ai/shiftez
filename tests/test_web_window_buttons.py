"""A button whose press opens a window (a form or another dialog) says so before it is pressed: aria-haspopup, from
dom.ts formButton / opensForm. Reads the client's source for the direct case, `button('…',()=>somethingDialog(…))`."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
OPENER = r'(?:\w*(?:Dialog|Form)|confirmAction|openFeedback|openStep|ruleReview)'
LABEL = r"(?:'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`|[^,()'`]|\([^()]*\))+(?:,\s*'\w+')?"
UNSAID = re.compile(rf"(?<![\w.])(?:button|iconButton)\(({LABEL}),\s*(?:async\s*)?\(\)=>(?:\{{\s*(?:close\(\);\s*)*)?(?:void |await )?{OPENER}\(")
# The Rules pages' own files are rebuilt in #4030.
REBUILT = {'rule_catalogue.ts', 'rule_review.ts', 'rule_simplify.ts', 'rules_tree.ts'}
# Lines that open work changes, Configuration (#4026), Rules (#4030) and the person card (#4611): to be said there, then
# taken out here.
OPEN_WORK = {'accounts.ts': {"'Edit session settings'"}, 'app.ts': {"'Save defaults'", "'Edit'", "'Group similar rules'"},
             'person_card.ts': {"'Edit '+label,'edit'", "'Add contact'"}}


def unsaid(source):
    return [m[1] for m in UNSAID.finditer(source) if not source[:m.start()].endswith('opensForm(')]


def test_a_button_that_opens_a_window_says_so():
    found = [f'{p.name}: {label}' for p in sorted(SRC.glob('*.ts')) if p.name not in REBUILT
             for label in unsaid(p.read_text(encoding='utf-8')) if label not in OPEN_WORK.get(p.name, ())]
    assert not found, 'Use formButton, or opensForm(iconButton(…)):\n' + '\n'.join(found)


def test_the_check_sees_each_way_a_button_opens_a_window():
    assert unsaid("button('Edit',()=>catalogueForm(ctx,'people',p),'ghost')") == ["'Edit'"]
    assert unsaid("button('Change dates',()=>{close();catalogueForm(ctx,'rotations',r);})") == ["'Change dates'"]
    assert unsaid("button(`End ${x}`,()=>void confirmAction('End','',run))") == ['`End ${x}`']
    assert unsaid("iconButton('Edit','edit',()=>contactForm(p))") == ["'Edit','edit'"]
    assert not unsaid("formButton('Edit',()=>catalogueForm(ctx,'people',p))")
    assert not unsaid("opensForm(iconButton('Edit','edit',()=>contactForm(p)))")
    assert not unsaid("button('Save',()=>save(form))")
