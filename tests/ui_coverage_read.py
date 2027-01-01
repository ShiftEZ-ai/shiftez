"""Reads what the full walk (ui_coverage_walk.py) left in UI_COVERAGE_DIR, or in a folder with the unpacked
"ui-coverage" artifacts of both halves:

    python -m tests.ui_coverage_read <folder>             # the numbers of each role, and the controls to look at
    python -m tests.ui_coverage_read <folder> --floors    # also keeps them as what the walk must reach again

The controls to look at changed nothing when they were pressed, or open a window without saying so (aria-haspopup). They
are lists to read, not failures.

ui_coverage_floors.json holds what each case of the walk reached: its pages, windows and side panels. A case that reaches
less fails, so a page that opens empty is not taken for a clean walk. Write it anew after a whole walk, when it reaches
more or when something was removed on purpose, and read the difference before you commit it."""
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
import sys

KINDS = ('pages', 'windows', 'panels')
FLOORS = Path(__file__).with_name('ui_coverage_floors.json')


def case(role, place, view):
    return f'{role} {place} {view}'


def floor(before):
    """A tenth of many windows may come and go with a list's rows; a few must all be there."""
    return before - before // 10


def below(reached, before, name):
    """What this case reached less of than before, in words."""
    assert name in before, f'{name} has no floor yet: see ui_coverage_read.py'
    return [f'{reached[kind]} {kind}, before {count}' for kind, count in zip(KINDS, before[name]) if reached[kind] < floor(count)]


def look_at(records):
    """Every control to look at, once each with every place it stands."""
    found = defaultdict(set)
    for record in records:
        for row in record['pressed']:
            for reason, holds in (('changed nothing', row['result'] == 'nothing'),
                                  ('gone before its turn', row['result'] == 'gone'),
                                  ('opens a window unsaid', row['result'] == 'window' and not row['said'])):
                if holds:
                    # A record's number differs from walk to walk.
                    names = [re.sub(r'\b[0-9a-f]{8}\b', '#', row[part]) for part in ('inside', 'control')]
                    found[reason, *names].add(' '.join(filter(None, (
                        row['role'], row['place'], row['tab'], str(row['width'])))))
    return sorted(((*control, sorted(places)) for control, places in found.items()), key=lambda row: (row[0], -len(row[3]), row))


def main(folder, floors=False):
    records = [json.loads(path.read_text(encoding='utf-8')) for path in sorted(Path(folder).rglob('*.json'))]
    cases = {name: counts for record in records for name, counts in record['reached'].items()}
    roles = defaultdict(Counter)
    for name, counts in cases.items():
        roles[name.split()[0]].update(counts)
    for role, counts in sorted(roles.items()):
        print(f'{role:20}', *(f'{counts[kind]:5} {kind}' for kind in KINDS))
    for reason, inside, control, places in look_at(records):
        print(f'{reason}: {inside + " > " if inside else ""}{control} ({len(places)}: {places[0]})')
    if floors:
        rows = (f' {json.dumps(name)}: {json.dumps([counts[kind] for kind in KINDS])}' for name, counts in sorted(cases.items()))
        FLOORS.write_text('{\n' + ',\n'.join(rows) + '\n}\n', encoding='utf-8')


if __name__ == '__main__':
    main(sys.argv[1], '--floors' in sys.argv[2:])
