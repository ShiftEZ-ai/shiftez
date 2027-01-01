"""Small faults of a phone's screens (issues 4269 to 4277, 4301), at 320 and 390 px, light and dark: nothing shows through, runs into,
covers or cuts what stands beside it."""
import io

from PIL import Image, ImageChops
import pytest
from playwright.sync_api import expect

from .governance_support import identity, swap_automation
from .test_browser import browser, live_server, navigate, new_context, reads_settled, sign_in  # noqa: F401
from .test_browser_message_room import home_drawn
from .test_browser_requests import new_request, published
from .test_home import agreed_home_swap

pytestmark = pytest.mark.browser
SCREENS = [pytest.param(width, height, theme, id=f'{width}-{theme}') for width, height in ((320, 640), (390, 844)) for theme in ('light', 'dark')]
FRAMES = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))'
# The room a field has for its words, and the widest words it may have to show (every day of a leap year for a date).
FITS = """n => {const s = getComputedStyle(n), c = document.createElement('canvas').getContext('2d'); c.font = s.font;
    const wide = t => c.measureText(t).width + (parseFloat(s.letterSpacing) || 0) * t.length;
    const words = n.matches('.date-text') ? [...Array(366).keys()].map(d => {const day = new Date(Date.UTC(2028, 0, 1 + d)), part = o => day.toLocaleDateString('en-GB', {timeZone: 'UTC', ...o});
        return `${part({weekday: 'short'})} ${day.getUTCDate()} ${part({month: 'short'}).slice(0, 3)} 2028`;}) : n.matches('select') ? [...n.options].map(o => o.text) : [n.value];
    return {room: n.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight), need: Math.max(...words.map(wide)), right: parseFloat(s.paddingRight)};}"""


def on_phone(browser, live_server, width, height, theme, role='staff', **options):
    return sign_in(browser, live_server, role, viewport={'width': width, 'height': height}, color_scheme=theme, reduced_motion='reduce', **options)


@pytest.mark.parametrize('width,height,theme', SCREENS)
def test_page_text_never_shows_through_a_tab_row_that_stays(browser, live_server, h, width, height, theme):
    """Issue 4269: scrolled to its last tab, the row's faded end is its own ground; whatever passes behind it changes no pixel."""
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        page.evaluate("id => {location.hash = '#people?open=' + id}", h.seed['people'][0])
        panel = page.locator('.dock-panel')
        panel.get_by_role('tab', name='Access', exact=True).click()
        expect(panel.get_by_text('Sessions and devices')).to_be_visible()
        reads_settled(page)
        strip, body = panel.locator('.page-tabs'), panel.locator('.dock-body')
        assert strip.evaluate('n => n.scrollWidth > n.clientWidth'), 'every tab fits: the row has no end to fade'
        # Enough lines to pass behind the row, whatever this person's sign-in shows.
        body.evaluate("n => {for (let i = 0; i < 40; i++) n.append(Object.assign(document.createElement('p'), {textContent: 'Text behind the tabs '.repeat(4)}));}")
        for end in ('n.scrollWidth', '0'):
            strip.evaluate(f'n => {{n.scrollLeft = {end}}}')
            seen = []
            for down in (40, 64, 88, 112):
                body.evaluate('(n, top) => {n.scrollTop = top}', down)
                page.evaluate(FRAMES)
                assert body.evaluate('n => n.scrollTop') == down
                box = strip.bounding_box()
                # Inside its border: the round corners stand on the page.
                shot = page.screenshot(clip={'x': round(box['x']) + 1, 'y': round(box['y']) + 8, 'width': round(box['width']) - 2, 'height': round(box['height']) - 16})
                seen.append(Image.open(io.BytesIO(shot)).convert('RGB'))
            # A colour may be rounded one step differently; text behind the row changes far more.
            changed = [max(high for _, high in ImageChops.difference(seen[0], one).getextrema()) for one in seen[1:]]
            assert max(changed) <= 2, f'the page shows through the tab row ({end}): {changed}'
        # The fade takes no press from the tab under it.
        strip.evaluate('n => {n.scrollLeft = 24}')
        page.evaluate(FRAMES)
        assert strip.evaluate("""n => {const r = n.getBoundingClientRect(), y = r.top + r.height / 2;
            return [r.left + 12, r.right - 12].every(x => document.elementFromPoint(x, y)?.closest('[role=tab]'));}""")
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
def test_a_dropdowns_words_end_before_its_arrow(browser, live_server, h, width, height, theme):
    """Issue 4270: My hours' longest period, and every dropdown a phone page draws with the shared arrow."""
    published(h)
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        navigate(page, 'insights')
        home_drawn(page)
        period = page.get_by_label('Period', exact=True)
        expect(period).to_be_visible()
        fits = period.evaluate(FITS)
        assert fits['need'] <= fits['room'], fits
        for route in ('insights', 'requests', 'people', 'home'):
            navigate(page, route)
            home_drawn(page)
            for one in page.locator('select:visible').all():
                if one.evaluate("n => getComputedStyle(n).backgroundImage.includes('gradient')"):
                    assert one.evaluate(FITS)['right'] >= 22, (route, one.evaluate('n => n.outerHTML.slice(0, 120)'))
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
@pytest.mark.parametrize('kind', ['Other request', 'Swap a duty'])
def test_a_date_beside_a_time_can_be_read_whole(browser, live_server, h, width, height, theme, kind):
    """Issue 4271: every day of the year, weekday to last digit, and the time beside it."""
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])  # someone who can receive a swap offer
    published(h, days=2)
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, kind)
        if kind == 'Other request' and dialog.get_by_label('All day').is_checked():
            dialog.get_by_label('All day').uncheck()
        boxes = dialog.locator('.datetime-box:visible')
        expect(boxes.first).to_be_visible()
        for box in boxes.all():
            for one in box.locator('.date-text,.time-text').all():
                fits = one.evaluate(FITS)
                assert fits['need'] <= fits['room'], fits
            # A phone this narrow keeps both on one row.
            tops = box.evaluate("n => ['.date-text', '.time-text'].map(q => Math.round(n.querySelector(q).getBoundingClientRect().top))")
            assert abs(tops[0] - tops[1]) <= 2, tops
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
def test_the_signed_out_card_keeps_the_same_space_on_both_sides(browser, live_server, width, height, theme):
    """Issue 4272: a remembered account with a long name and a long user name."""
    context = new_context(browser, {'width': width, 'height': height}, color_scheme=theme)
    context.add_init_script("localStorage.setItem('rota.account', JSON.stringify({identity: 'x', name: 'Bartholomew-Alexander Featherstonehaugh (test)', username: 'bartholomew-alexander-featherstonehaugh'}))")
    try:
        page = context.new_page()
        page.goto(live_server)
        expect(page.locator('.login-account')).to_be_visible()
        left, right, inside = page.locator('.login-form').evaluate("""n => {const r = n.getBoundingClientRect(), edge = document.documentElement.clientWidth;
            return [r.left, edge - r.right, [...n.querySelectorAll('.login-account, .login-account *')].every(x => x.getBoundingClientRect().right <= r.right)];}""")
        assert abs(left - right) <= 1 and right >= 16 and inside, (left, right, inside)
        cut = page.locator('.login-account .who').evaluate("n => [...n.children].filter(x => x.scrollWidth > x.clientWidth || getComputedStyle(x).textOverflow === 'ellipsis').map(x => x.textContent)")
        assert cut == [], cut  # whose account it is, read whole
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
def test_a_panel_titles_focus_ring_cuts_no_line_beside_it(browser, live_server, h, width, height, theme):
    """Issue 4274: a colleague's profile and a request's details, with a line above or below their title."""
    published(h)
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        page.evaluate("id => {location.hash = '#people?open=' + id}", h.seed['people'][1])
        text = page.locator('.dock-panel .side-head-text')
        expect(text.locator('small').last).to_be_visible()
        page.keyboard.press('Shift')
        text.locator('h2').evaluate('n => n.focus({focusVisible: true})')
        drawn = text.evaluate("""n => {const ring = [n, ...n.querySelectorAll('*')].filter(x => getComputedStyle(x).outlineStyle === 'solid');
            const edge = x => {const s = getComputedStyle(x), r = x.getBoundingClientRect(), o = parseFloat(s.outlineOffset); return [r.top - o, r.bottom + o, parseFloat(s.outlineWidth)];};
            const lines = [...n.children].map(x => {const g = document.createRange(); g.selectNodeContents(x); const r = g.getBoundingClientRect(); return [r.top, r.bottom];});
            return ring.map(x => {const [top, bottom, wide] = edge(x); return lines.some(([a, b]) => a < top && b > top - wide || a < bottom + wide && b > bottom);});}""")
        assert drawn == [False], drawn  # one ring, and no line of text in it
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
def test_inbox_messages_take_one_place_on_a_phone(browser, live_server, h, width, height, theme):
    """Issue 4275: the newest message says how many more there are; another kind of message keeps its own place."""
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        page.evaluate("""async () => {const {notify} = await importBundle('dom.js'), open = {label: 'Open inbox', run: () => {window.__opened = true}};
            for (const title of ['Swap: duty offered in return', 'Swap rota change in review', 'Rota published']) notify(title, 'info', open, undefined, undefined, {group: 'inbox'});
            notify('Saved', 'success', {label: 'Undo', run: () => {}});}""")
        page.evaluate(FRAMES)
        shown = page.locator('#toast-tray .toast:visible')
        expect(shown).to_have_count(2)
        expect(shown.nth(0)).to_contain_text('Saved')
        expect(shown.nth(1).locator('span').first).to_have_text('Rota published · 2 more')
        shown.nth(1).get_by_role('button', name='Open inbox', exact=True).click()
        assert page.evaluate('window.__opened')
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
@pytest.mark.parametrize('prepared', [False, True], ids=['confirmed', 'in-review'])
def test_home_shows_a_confirmed_swap_until_it_is_decided(browser, live_server, h, width, height, theme, prepared):
    """Issue 4277: both people said yes and nobody has approved it, so it is not finished; Requests lists it too."""
    swap_automation(h, prepare=prepared, publish=False)
    swap = agreed_home_swap(h)
    assert swap['status'] == ('reviewing' if prepared else 'accepted')
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        navigate(page, 'home')
        mine = page.get_by_role('region', name='My requests')
        expect(mine).to_contain_text('1 waiting')
        expect(mine.locator('.home-request-list li')).to_have_count(1)
        expect(mine.locator('.home-request-list li .badge')).to_have_text('Waiting for approval')
        other = next(p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people'] if p['id'] == swap['recipient_person_id'])
        expect(mine.locator('.home-request-list li')).to_contain_text('Swap with ' + other)  # what it is and with whom; never the reader's own name
    finally:
        context.close()


@pytest.mark.parametrize('width,height,theme', SCREENS)
@pytest.mark.parametrize('kind', ['Unavailable every week', 'Leave'])
def test_a_forms_buttons_stay_at_the_bottom_when_a_message_comes_and_goes(browser, live_server, h, width, height, theme, kind):
    """Issue 4273: the room for a message lies above the form's buttons, so they never move up over a blank area."""
    context, page = on_phone(browser, live_server, width, height, theme)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, kind)
        expect(dialog.locator('.form-footer')).to_be_visible()
        reads_settled(page)
        body = dialog.locator('.dialog-body')

        def gap():
            page.evaluate(FRAMES)
            return body.evaluate("n => Math.round(n.getBoundingClientRect().bottom - n.querySelector('.form-footer').getBoundingClientRect().bottom)")

        before = gap()
        page.evaluate("""async () => {const {notify} = await importBundle('dom.js'); notify('Swap rota change in review', 'info', {label: 'Undo', run: () => {}});}""")
        assert before == gap() == 0
        for _ in range(2):  # to its end, also once the message has its room
            body.evaluate('n => {n.scrollTop = n.scrollHeight}')
            assert gap() == 0
        # Scrolled to the end, the message lies over the room and no field.
        assert dialog.evaluate("""n => {const over = n.querySelector('.toast').getBoundingClientRect();
            return [...n.querySelectorAll('.dialog-body :is(input, select, textarea, button)')].filter(x => x.checkVisibility() && x.getBoundingClientRect().height > 1)
                .every(x => {const r = x.getBoundingClientRect(); return r.bottom <= over.top || r.top >= over.bottom;});}""")
        dialog.locator('#toast-tray').get_by_role('button', name='Dismiss message', exact=True).click()
        assert gap() == 0
    finally:
        context.close()


# Each control of the footer: the points 21 px from its middle that miss it, and the room its 44 px target takes.
TARGETS = """() => [...document.querySelectorAll('.app-footer :is(button,a[href])')].filter(n => n.checkVisibility({visibilityProperty: true}) && n.getBoundingClientRect().width).map(n => {
    const r = n.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2, w = Math.max(44, r.width) / 2;
    const missed = [[0, -21], [0, 21], [-21, 0], [21, 0]].filter(([dx, dy]) => !n.contains(document.elementFromPoint(x + dx, y + dy)));
    return {name: n.getAttribute('aria-label') || n.innerText, key: n.classList.contains('footer-key'), missed, left: x - w, right: x + w};})"""


@pytest.mark.parametrize('width,height,theme', SCREENS)
@pytest.mark.parametrize('role', ['staff', 'coordinator'])
def test_every_footer_control_is_hit_44_px_wide_and_high(browser, live_server, h, width, height, theme, role):
    """Issue 4301: "1 more status item" was hit on its 24 px only; no target reaches into the next one's."""
    published(h)
    context, page = on_phone(browser, live_server, width, height, theme, role)
    try:
        for screen in ('schedule', 'requests'):
            navigate(page, screen)
            reads_settled(page)
            status = page.locator('.app-footer .page-status > .footer-status')
            # A count, a control among the words and one item more than a phone's row holds.
            status.evaluate("""s => {const words = document.createElement('span'), more = document.createElement('span'), act = document.createElement('button');
                act.type = 'button'; act.className = 'link-button'; act.textContent = 'Try again'; words.append('12 people ', act); more.textContent = 'One more'; s.prepend(words); s.append(more);}""")
            expect(status.locator('.footer-key')).to_be_visible()
            page.evaluate(FRAMES)
            found = page.evaluate(TARGETS)
            assert any(t['key'] for t in found) and any(t['name'] == 'Try again' for t in found), found
            assert not [t for t in found if t['missed']], (screen, found)
            found.sort(key=lambda t: t['left'])
            assert all(a['right'] <= b['left'] + 1 for a, b in zip(found, found[1:])), (screen, found)
    finally:
        context.close()
