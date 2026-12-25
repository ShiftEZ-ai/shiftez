"""Real compiled client helper in Node (logic only): a control's accessible name holds the words it shows, in the order
shown, then what they leave out (WCAG 2.5.3 Label in Name). Fictional names only."""
import re

import pytest
from tests.test_client_codes_and_credentials import run


@pytest.mark.parametrize('shown,more,name', [
    (['Filter', '1 from the view'], '', 'Filter, 1 from the view'),
    (['Filter: Leave', 3], '2 active, 1 from the view', 'Filter: Leave, 3: 2 active, 1 from the view'),
    (['Sort', '2 active'], 'Name, ascending, then Date, descending', 'Sort, 2 active: Name, ascending, then Date, descending'),
    (['SAO'], 'short code for Staff One', 'SAO: short code for Staff One'),
    (['Ward block', '4 wk'], 'Ward block, 4 Oct – 31 Oct 2026', 'Ward block, 4 wk: 4 Oct – 31 Oct 2026'),  # not said twice
    (['Ward', '4 wk'], 'Wards A and B, 4 Oct 2026', 'Ward, 4 wk: Wards A and B, 4 Oct 2026'),  # another word, so it stays
    ([2], '2 sessions, Mon', '2 sessions, Mon'),
    (['Staff One', None, '', '—', 'Year 1'], 'open', 'Staff One, Year 1: open'),  # parts that are not drawn
    ([], 'open', 'open'),
])
def test_a_name_holds_every_visible_word_in_order_then_the_rest(client_modules, shown, more, name):
    got = run(client_modules, 'dom.js', 'm.shownName(input.shown,input.more)', {'shown': shown, 'more': more})
    assert got == name
    words = re.findall(r'\w+', ' '.join(str(part) for part in shown if part and part != '—'))
    assert re.findall(r'\w+', got)[:len(words)] == words, 'a visible word is missing or out of order'
