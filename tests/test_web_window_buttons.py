"""A button whose press opens a window (a form or another dialog) says so before it is pressed: aria-haspopup, from
dom.ts formButton / opensForm. Reads the client's source for `button('…',()=>somethingDialog(…))`, and one step further:
a press that calls a function which opens the window whatever happens, in the same file or exported by another. It does not
see a window behind a condition, behind two functions, or opened by a listener."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
OPENER = r'(?:\w*(?:Dialog|Form)|(?!paint)\w+History|confirmAction|openFeedback|openStep|ruleReview)'
LABEL = r"(?:'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`|[^,()'`]|\([^()]*\))+(?:,\s*'\w+')?"
DECLARED = re.compile(r"(?m)^([ ]*)(export )?(?:(?:async )?function (\w+)\(|const (\w+)=(?:async )?\([^\n]*?\)(?::[^=\n]+)?=>)")
MAY_NOT = re.compile(r"\bif\(|\breturn\b|\b(?:button|iconButton|formButton|opensForm|menuItem|iconBtn)\(|\brun:|addEventListener\(|\bact:|\bgo:")


def pressed(opener):
    return re.compile(rf"(?<![\w.])(?:button|iconButton)\(({LABEL}),\s*(?:async\s*)?\(\)=>(?:\{{\s*(?:close\(\);\s*)*)?(?:void |await )?({opener})\(")


# The Rules pages' own files are rebuilt in #4030.
REBUILT = {'rule_catalogue.ts', 'rule_review.ts', 'rule_simplify.ts', 'rules_tree.ts'}
# Lines that open work changes, Rules (#4030), the person card (#4611) and the Sheet: to be said there, then taken out here.
OPEN_WORK = {'app.ts': {"'Group similar rules'"},
             'sheet.ts': {"'Paste from Excel'"},  # QA's own pull request
             'person_card.ts': {"'Edit '+label,'edit'", "'Add contact'"}}


def declared(source):
    """Each function of a file: where it starts, its name, whether it is exported, whether it always opens a window."""
    for m in DECLARED.finditer(source):
        end = re.compile(rf'\n{m[1]}\S').search(source, m.end())
        body = source[m.end():end.start() if end else len(source)]
        opens = re.search(rf'(?<![\w.]){OPENER}\(', body)
        yield m.start(), m[3] or m[4], bool(m[2]), bool(opens) and not MAY_NOT.search(body[:opens.start()])


def unsaid(source, exported=frozenset()):
    own = list(declared(source))
    found = [(m.start(), m[1]) for m in pressed(OPENER).finditer(source)]
    names = {name for _, name, _, opens in own if opens} | set(exported)
    for m in pressed('|'.join(map(re.escape, sorted(names)))).finditer(source) if names else ():
        # A name used twice in a file is the one declared last before the press.
        near = [opens for at, name, _, opens in own if name == m[2] and at < m.start()] or [opens for _, name, _, opens in own if name == m[2]][:1]
        if near[-1] if near else m[2] in exported:
            found.append((m.start(), m[1]))
    return [label for at, label in sorted(set(found)) if not source[:at].endswith('opensForm(')]


def test_a_button_that_opens_a_window_says_so():
    sources = {p.name: p.read_text(encoding='utf-8') for p in sorted(SRC.glob('*.ts'))}
    exported = {name for source in sources.values() for _, name, out, opens in declared(source) if out and opens}
    found = [f'{name}: {label}' for name, source in sources.items() if name not in REBUILT
             for label in unsaid(source, exported) if label not in OPEN_WORK.get(name, ())]
    assert not found, 'Use formButton, or opensForm(iconButton(…)):\n' + '\n'.join(found)


def test_the_check_sees_each_way_a_button_opens_a_window():
    assert unsaid("button('Edit',()=>catalogueForm(ctx,'people',p),'ghost')") == ["'Edit'"]
    assert unsaid("button('Change dates',()=>{close();catalogueForm(ctx,'rotations',r);})") == ["'Change dates'"]
    assert unsaid("button(`End ${x}`,()=>void confirmAction('End','',run))") == ['`End ${x}`']
    assert unsaid("iconButton('Edit','edit',()=>contactForm(p))") == ["'Edit','edit'"]
    assert not unsaid("formButton('Edit',()=>catalogueForm(ctx,'people',p))")
    assert not unsaid("opensForm(iconButton('Edit','edit',()=>contactForm(p)))")
    assert not unsaid("button('Save',()=>save(form))")


def test_the_check_sees_one_step_further():
    paste = "  const paste=(k:string)=>{\n    pasteDialog({k});\n  };\n"
    assert unsaid(paste + "button('Paste from Excel',()=>paste(key))") == ["'Paste from Excel'"]
    assert unsaid("button('Read',()=>readBlock(d))", {'readBlock'}) == ["'Read'"]
    # It may open none: whether it does is only known after the press.
    assert not unsaid("const paste=(k:string)=>{\n  if(!k)return;\n  pasteDialog({k});\n};\nbutton('Paste',()=>paste(key))")
    assert not unsaid("const paste=()=>{\n  save();\n};\nbutton('Paste',()=>paste())\n" + paste)
