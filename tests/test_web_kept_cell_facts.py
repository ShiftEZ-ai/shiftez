"""What a kept cell shows is compared before it is kept (apps/web/src/kept_cells.ts). What a cell reads from the hooks, the
account, the lists and the rota is watched in tests/test_browser_kept_cells.py; a variable of the module itself is not
seen there, so its names are read from the source."""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / 'apps/web/src'
SOURCE = (WEB / 'planner_week.ts').read_text(encoding='utf-8')
STATE = (WEB / 'week_state.ts').read_text(encoding='utf-8')  # the Week's own settings, in a module of their own
# Module state that a cell may read, and where its change is noticed.
ENTERED = {'expanded': 'cellInputs, by cell', 'weekView': 'compared as a whole (CELL_FACTS.whole)',
           'lockWhySerial': 'numbers an id, shows nothing'}


def module_state(source):
    """What the module can change while the page is open: every `let`, and each list, map or object that is no CONSTANT."""
    names = set()
    for line in re.findall(r'^(?:export )?let (.+)$', source, re.M):
        depth, start = 0, True  # each name of `let a=f(x,y),b:Map<string,Row>;` stands outside every bracket
        for i, c in enumerate(line):
            if start and not depth and (name := re.match(r'[A-Za-z_]\w*', line[i:])):
                names.add(name[0])
            start = c == ',' and not depth
            depth += (c in '([{<') - (c in ')]}' or c == '>' and line[i - 1] != '=')
            if c == ';' and not depth:
                break
    names |= set(re.findall(r'^(?:export )?const ([A-Za-z_]\w*)(?::[^=\n]+)?=(?:new (?:Map|Set)\b|\{|\[)', source, re.M))
    return {n for n in names if n != n.upper()}


def cell_reads(source, state):
    start, end = source.index('/** How many chips cellContent draws'), source.index('// Weekend columns (Friday and Saturday)')
    code = re.sub(r'/\*.*?\*/|//[^\n]*', '', source[start:end], flags=re.S)
    own = set(re.findall(r'\b(?:const|let) (\w+)', code)) | set(re.findall(r'(?:const|let) [^;\n]*?,(\w+)=', code))  # a name of its own
    return {n for n in state - own if re.search(rf"(?<![\w.'\"-]){n}\b(?!['\"-]|:)", code)}


def test_a_cell_reads_no_module_state_that_is_not_compared():
    read = cell_reads(SOURCE, module_state(SOURCE) | module_state(STATE))
    assert {'weekView', 'lockWhySerial'} <= read, sorted(read)  # the guard sees them
    unknown = read - set(ENTERED)
    assert not unknown, f'{sorted(unknown)}: a cell reads this module state. Enter it in CELL_FACTS or cellInputs, then here'


def test_the_guard_names_new_module_state():
    added = SOURCE.replace("const usual=usualAbsenceWords(s);", "const usual=usualAbsenceWords(s)||newMood;", 1)
    assert added != SOURCE and cell_reads(added, module_state("let first=1,newMood='';\n" + added)) - set(ENTERED) == {'newMood'}
    assert cell_reads(added, module_state(STATE + "\nexport let newMood='';\n")) - set(ENTERED) == {'newMood'}
