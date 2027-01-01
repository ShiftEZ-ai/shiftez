"""People × Days for a large department: a person's row away from the view is in the page but neither styled nor laid out,
and the rows go in together rather than one layout a batch. The columns still line up, the arrows still cross the grid,
and a printed page still has every row. Fixtures are fictional."""
from datetime import date
import uuid

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import PAGE_LOAD_MS, browser, live_server, navigate, route_fetch, sign_in  # noqa: F401
from .test_browser_new_schedule_people import show_new, tab
from .test_browser_operator_role_coverage import all_roles  # noqa: F401
from .test_browser_people_row_height import doubled  # noqa: F401
from .test_browser_schedule import settled

pytestmark = pytest.mark.browser
MANY = 120
VIEWS = ('People', 'People by rank')  # drawn by planner_people.ts and schedule_grid.ts
GRID = '#schedule-view .people-grid'
# Rows put into a grid that is already in the page, one entry a write.
WRITES = """window.rowWrites=[];new MutationObserver(l=>{for(const r of l)if(r.target.classList?.contains('people-grid')){
  const n=[...r.addedNodes].filter(x=>x.classList?.contains('person-group')).length;if(n)window.rowWrites.push(n);}})
  .observe(document,{childList:true,subtree:true});"""
# Where a key goes: the nearest drawn control that way (sideways distance counts three times), measuring every one.
NEXT = """key => {
  const grid = document.querySelector('.people-grid'), from = document.activeElement, box = n => n.getBoundingClientRect();
  const all = [...grid.querySelectorAll('button,a[href],input,select,textarea,[tabindex]')].filter(n => !n.classList.contains('dt-resize')
    && !n.closest('.wk-more,[hidden]') && !n.matches(':disabled') && n.getClientRects().length);
  const a = box(from), centre = r => [r.left + r.width / 2, r.top + r.height / 2], [ax, ay] = centre(a);
  if (key.startsWith('Control')) return key.endsWith('Home') ? all[0] : all.at(-1);
  if (key === 'Home' || key === 'End') {const row = all.filter(n => box(n).top < a.bottom - 2 && box(n).bottom > a.top + 2).sort((x, y) => box(x).left - box(y).left);
    return key === 'Home' ? row[0] : row.at(-1);}
  const [h, v] = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]}[key];
  let score = Infinity, to = from;
  for (const n of all) {if (n === from) continue; const [bx, by] = centre(box(n)), dx = bx - ax, dy = by - ay, along = dx * h + dy * v;
    if (along <= 1) continue; const d = along + 3 * (Math.abs(dx * v) + Math.abs(dy * h)); if (d < score) {score = d; to = n;}}
  return to;}"""
DRAWN = f"""() => [...document.querySelectorAll('{GRID}>.person-group>.pg-name')]
  .map(n => n.checkVisibility({{contentVisibilityAuto: true}}))"""


@pytest.fixture
def many(all_roles, doubled):
    h = all_roles
    dep = h.seed['department_id']
    people = [{'id': str(uuid.uuid4()), 'organisation_id': h.seed['organisation_id'], 'display_name': f'Zz Fictional Person {k:03}',
               'short_code': f'F{k:03}', 'rota_aliases': [], 'tags': [f'fictional long tag {k % 3}']} for k in range(MANY)]
    with transaction(h.app.state.engine, write=True) as db:
        rank = m.Category(department_id=dep, name='Zz fictional rank', starts_on=date(2020, 1, 1))
        db.add(rank); db.flush()
        db.execute(m.Person.__table__.insert(), people)
        db.execute(m.Membership.__table__.insert(), [{'id': m.uid(), 'department_id': dep, 'person_id': p['id'], 'category_id': rank.id,
                                                      'starts_on': date(2024, 1, 1), 'ends_on': None} for p in people])
    return doubled


def opened(browser, live_server, w, day, view):
    context, page = sign_in(browser, live_server, 'coordinator')
    context.add_init_script(WRITES)
    page.reload()
    if view == 'People':
        navigate(page, f"schedule/people/{day}?edit={w['id']}", alert=True)
    else:
        show_new(page, f"schedule/week/{day}?edit={w['id']}&look=new")
        tab(page, view)
    page.wait_for_function(f"n => document.querySelectorAll('{GRID}>.person-group').length >= n", arg=MANY, timeout=PAGE_LOAD_MS)
    settled(page)
    # Chrome gives a screen reader the cells of a row once it is near; each row says its place among all from the start.
    # Said a frame after the grid is drawn, so waited for: a live update may draw it again at any moment.
    page.wait_for_function(f'''() => {{const g = document.querySelector('{GRID}'), rows = [...g.querySelectorAll('[role=row]')];
      return g.getAttribute('aria-rowcount') === String(rows.length) && rows.every((r, i) => r.getAttribute('aria-rowindex') === String(i + 1));}}''')
    assert page.locator(GRID).evaluate('g => g.matches(".sg-grid")') == (view != 'People')
    return context, page


@pytest.mark.parametrize('view', VIEWS)
def test_rows_away_from_the_view_are_not_drawn_and_go_in_together(browser, live_server, many, view):
    w, person, day, _ = many
    context, page = opened(browser, live_server, w, day, view)
    try:
        page.wait_for_function(f'() => {{const d = ({DRAWN})(); return d.some(x => x) && d.some(x => !x);}}')
        drawn = page.evaluate(DRAWN)
        assert len(drawn) >= MANY and sum(drawn) < len(drawn) * .8, (sum(drawn), len(drawn))
        # The first rows are built before the grid is shown; every other row goes in with one write.
        assert len(page.evaluate('window.rowWrites')) <= 1, page.evaluate('window.rowWrites')
        # A row's own columns are the heading's, at the top and at the end of the grid.
        off = f"""last => {{const g = document.querySelector('{GRID}'), rows = [...g.querySelectorAll(':scope>.person-group')], row = last ? rows.at(-1) : rows[0];
          row.scrollIntoView({{block: 'center'}}); const at = r => [...r.children].map(n => n.getBoundingClientRect()).flatMap(b => [b.left, b.right]);
          const head = at(g.querySelector('.pg-head')), own = at(row); return Math.max(Math.abs(head.length - own.length), ...own.map((x, i) => Math.abs(x - head[i])));}}"""
        assert page.evaluate(off, False) <= .1 and page.evaluate(off, True) <= .1
    finally:
        context.close()


@pytest.mark.parametrize('view', VIEWS)
def test_the_keys_reach_a_row_that_is_not_drawn(browser, live_server, all_roles, many, view):
    h = all_roles
    w, person, day, _ = many
    with transaction(h.app.state.engine) as db:
        far = db.query(m.Person).filter_by(short_code=f'F{MANY - 1:03}').one().id
    w = h.detail(w)['workspace']
    h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[far])
    context, page = opened(browser, live_server, w, day, view)
    try:
        grid = page.locator(GRID)
        grid.locator('button.pg-chip').first.focus()
        rows = "() => [...document.querySelectorAll('.people-grid>.person-group')].indexOf(document.activeElement.closest('.person-group'))"
        for key in ('ArrowRight', 'ArrowDown', 'ArrowDown', 'ArrowLeft', 'ArrowUp', 'End', 'Home', 'Control+End', 'ArrowUp', 'ArrowUp', 'ArrowDown', 'Control+Home'):
            wanted = page.evaluate_handle(NEXT, key)
            page.keyboard.press(key)
            assert page.evaluate('n => document.activeElement === n', wanted), (key, page.evaluate(rows))
            expect(grid.locator(':focus')).to_be_in_viewport()
            if key == 'Control+End':
                assert page.evaluate(rows) >= MANY  # a row screens away
    finally:
        context.close()


@pytest.mark.parametrize('view', VIEWS)
def test_home_and_end_stay_in_the_row(browser, live_server, many, view):
    w, person, day, _ = many
    context, page = opened(browser, live_server, w, day, view)
    try:
        # Nobody here has a duty: the name is the row's first control, and its last one too where no total follows it (People).
        # The browser's own End would scroll the grid to its last row.
        row = page.locator(f'{GRID}>.person-group').nth(9)
        name, total = row.locator('.pg-name'), row.locator('.wg-tot')
        assert (total.count() > 0) == (view != 'People')
        ends = {'Home': name, 'End': total.last if total.count() else name}
        name.focus()
        top = "n => n.closest('.week-scroller').scrollTop"
        still = '''async n => {for (let k = 0; k < 15; k++) await new Promise(requestAnimationFrame);
          return [document.activeElement === n, n.closest('.week-scroller').scrollTop]}'''
        for key in ('End', 'Home', 'End'):
            at = name.evaluate(top)
            page.keyboard.press(key)
            assert ends[key].evaluate(still) == [True, at], key
        # Scrolled under the heading, the row is still its own.
        for key in ('Home', 'End'):
            name.evaluate('''n => {const s = n.closest('.week-scroller'), head = s.querySelector('.pg-head .pg-name');
              s.scrollTo({top: s.scrollTop + n.getBoundingClientRect().top - head.getBoundingClientRect().top - 10, behavior: 'instant'});}''')
            page.keyboard.press(key)
            assert ends[key].evaluate('n => document.activeElement === n'), key
            expect(ends[key]).to_be_in_viewport()
    finally:
        context.close()


@pytest.mark.parametrize('view', VIEWS)
def test_the_row_under_the_pointer_stays_when_the_rule_marks_arrive(browser, live_server, all_roles, many, view):
    """The marks come with the first hover, and one wraps a name to a second line in every row above the pointer."""
    w, person, day, _ = many
    with transaction(all_roles.app.state.engine, write=True) as db:
        for who in db.query(m.Person).filter(m.Person.short_code.like('F%')):
            who.tags = []
    context, page = opened(browser, live_server, w, day, view)
    marker = {'kind': 'person_value', 'text': 'fictional', 'rule_id': None, 'days': None, 'sessions': [], 'services': [], 'locations': [], 'types': []}

    def marked(route):
        answer = route_fetch(route)
        body = answer.json()
        ids = page.evaluate("() => [...document.querySelectorAll('.person-group')].map(r => r.dataset.rowPerson)")
        route.fulfill(response=answer, json={**body, 'markers': [{**marker, 'people': ids}]})
    try:
        page.route('**/rule-map*', marked)
        page.mouse.move(0, 0)
        page.reload()  # choosing the view was a first hover too
        page.wait_for_function(f"n => document.querySelectorAll('{GRID}>.person-group').length >= n", arg=MANY, timeout=PAGE_LOAD_MS)
        settled(page)
        # Far rows take their height as they come into view and push the end down again: scroll until it stands still there.
        page.wait_for_function('''g => {const last = [...document.querySelectorAll(g + '>.person-group')].at(-1), was = window.lastTop;
          last.scrollIntoView({block: 'nearest', behavior: 'instant'}); const at = last.getBoundingClientRect(); window.lastTop = at.top;
          return at.top === was && at.bottom <= innerHeight;}''', arg=GRID)
        row = page.locator(f'{GRID}>.person-group').nth(-4).locator('.pg-name')
        expect(row).to_be_in_viewport(ratio=1)
        top = 'n => n.getBoundingClientRect().top'
        before, box = row.evaluate(top), row.bounding_box()
        assert not page.locator('.rk-mark').count()
        page.mouse.move(box['x'] + 300, box['y'] + box['height'] / 2)
        expect(row.locator('.rk-mark')).to_have_count(1)
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        assert row.bounding_box()['height'] > box['height']  # it did wrap
        assert abs(row.evaluate(top) - before) <= 1
    finally:
        context.close()


@pytest.mark.parametrize('view', VIEWS)
def test_a_printed_page_has_every_row(browser, live_server, many, view):
    w, person, day, _ = many
    context, page = opened(browser, live_server, w, day, view)
    try:
        page.emulate_media(media='print')
        page.wait_for_function(f'() => ({DRAWN})().every(x => x)')
    finally:
        context.close()
