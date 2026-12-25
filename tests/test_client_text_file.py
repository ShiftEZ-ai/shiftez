"""The one reader of chosen text files (text_file.ts): the bytes of real files, the names shown before anything is sent,
and the question before unreadable letters are applied (issue 4623)."""
import base64
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_client_shared_form_controls import HARNESS

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
NAMES = 'display_name;title\r\nJörg Ångström;"Señor; O’Brien"\r\n'
ARABIC = 'display_name\r\nمريم التجريبية\r\n'


def run(client_modules, body, payload):
    script = (HARNESS + 'const p=JSON.parse(process.argv[1]);const m=await import(%s);' % json.dumps((client_modules / 'text_file.js').as_uri())
              + "const bytes=b=>new Uint8Array(Buffer.from(b,'base64'));" + body)
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(payload)], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def b64(data):
    return base64.b64encode(data).decode()


READ = """console.log(JSON.stringify(p.map(b=>{try{return m.readBytes(bytes(b)).map(r=>[r.encoding,r.text]);}catch(e){return e.message;}})));"""


def test_every_kind_of_file_is_read_as_what_it_is(client_modules):
    already = 'display_name\r\nJÃ¶rg Â Example\r\n'  # letters that look like a wrong reading, really in the file
    cases = {
        'utf-8': (NAMES.encode(), [['UTF-8', NAMES]]),
        'utf-8 with a mark': (NAMES.encode('utf-8-sig'), [['UTF-8', NAMES]]),
        'arabic': (ARABIC.encode(), [['UTF-8', ARABIC]]),
        'letters that look wrong': (already.encode(), [['UTF-8', already]]),
        'plain letters': (b'display_name\r\nSam Example\r\n', [['UTF-8', 'display_name\r\nSam Example\r\n']]),
        'utf-16 le': (b'\xff\xfe' + ARABIC.encode('utf-16-le'), [['UTF-16', ARABIC]]),
        'utf-16 be': (b'\xfe\xff' + NAMES.encode('utf-16-be'), [['UTF-16', NAMES]]),
        'excel csv': (NAMES.encode('cp1252'), [['Windows-1252', NAMES]]),
        'empty': (b'', 'This file is empty.'),
        'only a mark': (b'\xef\xbb\xbf\r\n', 'This file is empty.'),
        'utf-16 without a mark': (NAMES.encode('utf-16-le'), 'This is not a text file. In Excel, save the sheet as “CSV UTF-8” and choose it again.'),
    }
    got = run(client_modules, READ, [b64(data) for data, _ in cases.values()])
    assert dict(zip(cases, got)) == {name: want for name, (_, want) in cases.items()}


def test_broken_bytes_are_never_taken_for_letters(client_modules):
    mixed = 'Jörg\n'.encode() + 'Åsa\n'.encode('cp1252')
    got = run(client_modules, """console.log(JSON.stringify(p.map(b=>m.readBytes(bytes(b)).map(r=>[r.encoding,m.lostLetters(r.text),m.telling(r.text)]))));""",
              [b64(mixed), b64(b'\xef\xbb\xbfJ\xf6rg'), b64(b'J\xf6rg \x81sa'), b64('J\ufffdrg,Åsa'.encode()), b64(b'\xff\xfeA\x00\x00\xd8B\x00')])
    assert got[0] == [['Windows-1252', False, ['JÃ¶rg', 'Åsa']], ['UTF-8', True, ['\ufffdsa', 'Jörg']]]  # two readings: the person chooses
    assert got[1] == [['UTF-8', True, ['J\ufffdrg']]]
    assert got[2] == [['Windows-1252', True, ['Jörg \x81sa']]]  # a byte with no letter in either
    assert got[3] == [['UTF-8', True, ['J\ufffdrg', 'Åsa']]]
    assert got[4] == [['UTF-16', True, ['A\ufffdB']]]


FIELD = r"""
const made=(later)=>{const f=m.textFile('CSV file',{accept:'.csv',limit:200,tooLarge:'Too large.',later});document.body.append(f.wrap);return f;};
const pick=(f,b)=>{const data=bytes(b);f.input.files=[{name:'staff.csv',size:data.length,arrayBuffer:async()=>data.buffer}];f.input.dispatchEvent(new FakeEvent('change',{bubbles:true}));};
const settle=()=>new Promise(r=>setTimeout(r,5)),text=f=>f.text().catch(e=>'refused: '+e.message);
const seen=f=>f.wrap.querySelectorAll('div').find(x=>x.getAttribute('role')==='status').textContent;
const box=(f,type)=>f.wrap.querySelectorAll('input').filter(x=>x.type===type);
const tick=x=>{x.checked=true;x.dispatchEvent(new FakeEvent('change',{bubbles:true}));};
"""


def test_the_field_shows_the_reading_and_asks_before_unreadable_letters(client_modules):
    mixed = 'Jörg\n'.encode() + 'Åsa\n'.encode('cp1252')
    files = {'utf8': NAMES.encode(), 'excel': NAMES.encode('cp1252'), 'lost': 'J\ufffdrg'.encode(), 'mixed': mixed, 'empty': b'', 'big': b'a' * 201}
    got = run(client_modules, FIELD + r"""
const out={},f=made(false);
pick(f,p.utf8);await settle();out.utf8=[seen(f),f.said(),await text(f)];
pick(f,p.excel);out.early=await text(f);out.excel=[seen(f),f.said(),await text(f)];
pick(f,p.lost);await settle();out.lost=[seen(f),await text(f)];tick(box(f,'checkbox')[0]);out.answered=await text(f);
pick(f,p.lost);await settle();out.askedAgain=await text(f);
pick(f,p.mixed);await settle();out.mixed=[await text(f),box(f,'radio').map(x=>[x.value,x.checked])];
tick(box(f,'radio')[1]);out.utf8Chosen=await text(f);tick(box(f,'radio')[0]);out.olderChosen=await text(f);
for(const k of ['empty','big']){pick(f,p[k]);await settle();out[k]=[f.input.validationMessage,await text(f)];}
pick(f,p.utf8);await settle();out.after=await text(f);
const later=made(true);pick(later,p.lost);await settle();out.later=[seen(later),box(later,'checkbox').length,await text(later)];
console.log(JSON.stringify(out));""", {k: b64(v) for k, v in files.items()})
    assert got['utf8'] == ['', '', NAMES]
    assert got['early'] == 'refused: Check the names, then press again.'
    assert got['excel'][0].startswith('Read as Windows-1252. Are these names right?') and 'Jörg Ångström' in got['excel'][0]
    assert got['excel'][1:] == ['Read as Windows-1252.', NAMES]
    assert 'could not be read' in got['lost'][0] and 'J\ufffdrg' in got['lost'][0]
    assert got['lost'][1] == got['askedAgain'] == 'refused: Check the names first.' and got['answered'] == 'J\ufffdrg'
    assert got['mixed'] == ['refused: Choose the names that are right.', [['Windows-1252', False], ['UTF-8', False]]]
    assert got['utf8Chosen'] == 'refused: Check the names first.' and got['olderChosen'] == 'JÃ¶rg\nÅsa\n'
    assert got['empty'] == ['This file is empty.', 'refused: This file is empty.'] and got['big'] == ['Too large.', 'refused: Too large.']
    assert got['after'] == NAMES  # a good file after a refused one
    assert 'could not be read' in got['later'][0] and got['later'][1:] == [0, 'J\ufffdrg']  # its preview asks


def test_fields_refused_in_one_turn_are_all_shown_and_the_first_on_the_page_gets_the_focus(client_modules):
    """The timers decide whether two files are refused in one turn or in two: here they always are in one."""
    got = run(client_modules, FIELD + r"""
const first=made(false),second=made(false);
pick(second,p);pick(first,p);await settle();
console.log(JSON.stringify([first.wrap.contains(document.activeElement),first.input.getAttribute('aria-invalid'),second.input.getAttribute('aria-invalid'),
  first.input.validationMessage,second.input.validationMessage]));""", b64(b'a' * 201))
    assert got == [True, 'true', 'true', 'Too large.', 'Too large.']


def test_a_leave_table_reaches_the_server_as_utf8_or_is_refused(client_modules):
    got = run(client_modules, """const say=async([name,b])=>{const file=new File([bytes(b)],name);
  return m.asUtf8(file).then(async r=>[r.file===file,await r.file.text(),r.shown&&r.shown.textContent],e=>e.message);};
console.log(JSON.stringify(await Promise.all(p.map(say))));""", [
        ['leave.csv', b64(NAMES.encode())], ['leave.csv', b64(NAMES.encode('cp1252'))], ['leave.csv', b64('J\ufffdrg'.encode())], ['leave.xlsx', b64(b'PK\x03')]])
    assert got[0] == [True, NAMES, ''] and got[3] == [True, 'PK\x03', '']
    assert got[1][:2] == [False, NAMES] and 'Read as Windows-1252. Are these names right?Jörg Ångström' in got[1][2]
    assert got[2] == 'Some letters could not be read. In Excel, save the sheet as “CSV UTF-8” and choose it again.'


@pytest.mark.parametrize('module', ['staff_import', 'date_sets', 'rotation_board', 'app'])
def test_every_import_uses_the_one_reader(module):
    source = (SRC / f'{module}.ts').read_text(encoding='utf-8')
    assert "from './text_file.js'" in source
    assert not re.search(r'\b(f|picked|chosen|file)\.text\(\)', source.replace('await file.text()', '')) and 'readAsText' not in source
