"""The floors and lists of the full walk (ui_coverage_read.py), without a browser."""
from collections import Counter
import json

import pytest

from . import ui_coverage_read as walk


def pressed(control, result, *, said=True, inside='', width=1440):
    return {'role': 'staff', 'place': 'home', 'tab': '', 'width': width, 'inside': inside, 'control': control,
            'result': result, 'said': said}


def test_a_case_that_reaches_less_than_before_says_what_is_missing():
    before = {'staff home 1440': [2, 30, 1]}
    reached = Counter(pages=2, windows=27, panels=1)  # A tenth of many may come and go.
    assert walk.below(reached, before, 'staff home 1440') == []
    assert walk.below(reached + Counter(windows=9), before, 'staff home 1440') == []
    assert walk.below(Counter(pages=2, windows=26), before, 'staff home 1440') == [
        '26 windows, before 30', '0 panels, before 1']
    with pytest.raises(AssertionError, match='staff people 1440 has no floor yet'):
        walk.below(reached, before, 'staff people 1440')


def test_what_the_walk_reached_is_kept_only_when_asked_for(tmp_path, monkeypatch):
    for half, name, counts in ((1, 'staff home 1440', (1, 9, 0)), (2, 'admin people 390', (2, 40, 1))):
        (tmp_path / f'ui-coverage-{half}').mkdir()  # As the two jobs' artifacts unpack.
        (tmp_path / f'ui-coverage-{half}/one.json').write_text(
            json.dumps({'pressed': [], 'reached': {name: dict(zip(walk.KINDS, counts))}}))
    monkeypatch.setattr(walk, 'FLOORS', tmp_path / 'floors')
    walk.main(tmp_path)
    assert not walk.FLOORS.exists()
    walk.main(tmp_path, floors=True)
    assert json.loads(walk.FLOORS.read_text()) == {'admin people 390': [2, 40, 1], 'staff home 1440': [1, 9, 0]}


def test_each_control_to_look_at_is_listed_once_with_every_place_it_stands():
    assert walk.look_at([{'pressed': [
        pressed('Dead', 'nothing'), pressed('Dead', 'nothing', width=390), pressed('Sort', 'state'), pressed('Reload', 'request'),
        pressed('More', 'window'), pressed('Quiet', 'window', said=False), pressed('Item', 'gone', inside='More')]}]) == [
            ('changed nothing', '', 'Dead', ['staff home 1440', 'staff home 390']),
            ('gone before its turn', 'More', 'Item', ['staff home 1440']),
            ('opens a window unsaid', '', 'Quiet', ['staff home 1440'])]
