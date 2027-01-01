"""Icon-only controls (DESIGN.md › Visual contract, icons): every icon sits in the centre of its control (≤ 0.5 px on
both axes), at an even size (no half-pixel offsets), in a square box. Swept over the main pages for several roles, on a
desktop rail and on a phone with its drawer open."""
import pytest
from playwright.sync_api import expect
from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401
from .test_browser_message_room import home_drawn

pytestmark = pytest.mark.browser

# Every visible control whose only visible content is one icon (an <svg> or the brand <img>): text a screen reader alone
# reads (.sr-only) does not count. Returns the controls that break the rule, described for the failure message.
MEASURE = r"""() => {
  const bad=[],seen=new Set();
  const textShown=c=>{const walk=document.createTreeWalker(c,NodeFilter.SHOW_TEXT);let n;
    while((n=walk.nextNode())){if(!n.textContent.trim()||n.parentElement.closest('.sr-only,svg'))continue;
      const r=document.createRange();r.selectNodeContents(n);if(r.getBoundingClientRect().width>0)return true;}return false;};
  for(const c of document.querySelectorAll('button,a[href],[role=button],.status-icon')){
    const r=c.getBoundingClientRect();
    if(!r.width||!r.height||r.bottom<=0||r.top>=innerHeight||r.right<=0||r.left>=innerWidth)continue;
    if(getComputedStyle(c).visibility==='hidden'||c.closest('[inert],.fade-out'))continue;
    const glyphs=[...c.querySelectorAll('svg,img')].filter(g=>g.getBoundingClientRect().width>0);
    if(glyphs.length!==1||textShown(c)||c.querySelector('.avatar'))continue;
    const g=glyphs[0].getBoundingClientRect();
    const dx=g.left+g.width/2-(r.left+r.width/2),dy=g.top+g.height/2-(r.top+r.height/2);
    const name=c.getAttribute('aria-label')||c.dataset.tip||c.className;
    const key=name+'@'+Math.round(r.left)+','+Math.round(r.top);if(seen.has(key))continue;seen.add(key);
    const problems=[];
    if(Math.abs(dx)>0.5||Math.abs(dy)>0.5)problems.push(`off centre by ${dx.toFixed(1)},${dy.toFixed(1)}`);
    if(glyphs[0].tagName==='svg'&&(Math.round(g.width)%2||Math.round(g.height)%2))problems.push(`odd icon ${g.width}x${g.height}`);
    if(Math.abs(r.width-r.height)>0.5)problems.push(`box ${r.width}x${r.height} not square`);
    if(problems.length)bad.push(`${name} [${String(c.className).slice(0,40)}]: ${problems.join('; ')}`);
  }
  return bad;
}"""

PAGES = {
    'coordinator': ['home', 'schedule', 'requests', 'people', 'programmes', 'insights', 'rules', 'configuration'],
    'staff': ['home', 'schedule', 'requests', 'inbox'],
    'admin': ['home', 'access', 'system', 'configuration'],
    'approver': ['home', 'requests'],
}


def sweep(page, role, width):
    found = []
    for key in PAGES[role]:
        navigate(page, key)
        home_drawn(page)
        found += [f'{role} {width} #{key}: {line}' for line in page.evaluate(MEASURE)]
        if width < 720:
            # The phone drawer: its head (logo, Close menu), search and navigation.
            page.get_by_role('button', name='Menu', exact=True).click()
            expect(page.locator('.sidebar.navigation-open')).to_be_visible()
            found += [f'{role} {width} drawer: {line}' for line in page.evaluate(MEASURE)]
            page.keyboard.press('Escape')
            expect(page.locator('.sidebar.navigation-open')).to_have_count(0)
    return found


@pytest.mark.parametrize('width', [1440, 390])
@pytest.mark.parametrize('role', list(PAGES))
def test_icons_sit_centred_in_square_controls(browser, live_server, role, width):
    context, page = sign_in(browser, live_server, role, viewport={'width': width, 'height': 900 if width > 720 else 844})
    try:
        found = sweep(page, role, width)
        assert not found, '\n'.join(sorted(set(found)))
    finally:
        context.close()


# Phone touch targets (WCAG 2.2 SC 2.5.5; DESIGN.md › Visual contract): every visible interactive element on the phone
# pages is at least 44 × 44 CSS px. A pill or footer control may keep its look and take its target from a centred
# absolute ::after (app.css › Touch targets), a switch from its ::before (its ::after is the knob); both count. Not measured, each for a reason:
# - a person's name (.person-link) and display:inline links: targets in running text (SC 2.5.8 Inline exception);
# - checkboxes and radios: their label or row is the target;
# - the search input: its field (.dt-search-wrap) is the target and is measured instead;
# - visually hidden controls (a skip link until focused): no box to tap.
TARGETS = r"""() => {
  const bad=[],seen=new Set();
  const sel='button,a[href],[role=button],[role=tab],[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=switch],summary,select,input:not([type=hidden],[type=checkbox],[type=radio])';
  for(let c of document.querySelectorAll(sel)){
    if(c.matches('.dt-search'))c=c.closest('.dt-search-wrap')||c;
    if(c.matches('.person-link')||getComputedStyle(c).display==='inline'||c.closest('.sr-only,[inert],.fade-out'))continue;
    const r=c.getBoundingClientRect();
    if(r.width<=1||r.height<=1||getComputedStyle(c).visibility==='hidden')continue;
    // Layout size, not the drawn box: a popover still in its opening scale (0.98) must not read 43 px.
    let w=c.offsetWidth||r.width,h=c.offsetHeight||r.height;
    for(const a of [getComputedStyle(c,'::after'),getComputedStyle(c,'::before')])if(a.content!=='none'&&a.position==='absolute'){
      w=Math.max(w,w-parseFloat(a.left)-parseFloat(a.right));h=Math.max(h,h-parseFloat(a.top)-parseFloat(a.bottom));}
    const name=(c.getAttribute('aria-label')||c.textContent||c.className||c.tagName).trim().slice(0,40);
    const key=name+'@'+Math.round(r.left)+','+Math.round(r.top);if(seen.has(key))continue;seen.add(key);
    if(w<43.5||h<43.5)bad.push(`${name} [${String(c.className).slice(0,40)}]: ${w.toFixed(0)}x${h.toFixed(0)}`);
  }
  return bad;
}"""


def targets(page, where):
    return [f'{where}: {line}' for line in page.evaluate(TARGETS)]


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_phone_targets_are_44px(browser, live_server, h, scheme):
    """L6: the top bar, the Schedule and Requests toolbars, the Inbox, the account menu and the phone Fix list."""
    found = []
    for role in ('staff', 'coordinator'):
        context, page = sign_in(browser, live_server, role, viewport={'width': 390, 'height': 844})
        page.emulate_media(color_scheme=scheme)
        try:
            for key in ('home', 'schedule', 'requests', 'inbox'):
                navigate(page, key)
                home_drawn(page)
                found += targets(page, f'{role} #{key}')
            page.locator('.topbar .mobile-account').click()
            expect(page.get_by_role('menuitem', name='Send feedback')).to_be_visible()
            found += targets(page, f'{role} account menu')
            page.keyboard.press('Escape')
            if role == 'coordinator':
                from .test_browser_fix_list import serve
                w = h.shift(h.workspace('Phone targets'), people=[])['workspace']
                serve(page, w['id'])
                navigate(page, f'schedule/issues?draft={w["id"]}')
                expect(page.locator('#main .fix-page')).to_be_visible()
                found += targets(page, f'{role} Fix list')
        finally:
            context.close()
    assert not found, '\n'.join(sorted(set(found)))


def test_phone_drawer_rows_and_search_fields_are_44px(browser, live_server, h):
    """W-13 (WCAG 2.2 SC 2.5.5): at 390 x 844, navigation drawer menu rows and search fields each measure >= 44 px
    tall with zero horizontal overflow."""
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    try:
        navigate(page, 'home')
        page.get_by_role('button', name='Menu', exact=True).click()
        expect(page.locator('.sidebar.navigation-open')).to_be_visible()
        drawer_items = page.evaluate("""() => [...document.querySelectorAll(
          '.sidebar.navigation-open .nav button, .sidebar.navigation-open .search-trigger, .sidebar.navigation-open .brand-home, .sidebar.navigation-open .drawer-close'
        )].filter(el => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
        }).map(el => ({
          name: (el.getAttribute('aria-label') || el.textContent || el.className).trim().slice(0, 40),
          height: el.getBoundingClientRect().height,
        }))""")
        assert drawer_items, 'expected visible drawer menu rows'
        short_drawer = [item for item in drawer_items if item['height'] < 44]
        assert not short_drawer, short_drawer
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        page.keyboard.press('Escape')
        expect(page.locator('.sidebar.navigation-open')).to_have_count(0)

        for key in ('requests', 'people'):
            navigate(page, key)
            expect(page.locator('#main input[type=search]').first).to_be_visible()
            search_boxes = page.evaluate("""() => [...document.querySelectorAll('#main input[type=search], #main .dt-search-wrap')]
              .filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
              }).map(el => ({
                label: (el.getAttribute('aria-label') || el.className || el.tagName).trim().slice(0, 40),
                height: el.getBoundingClientRect().height,
              }))""")
            assert search_boxes, f'expected visible search field on #{key}'
            short_search = [box for box in search_boxes if box['height'] < 44]
            assert not short_search, f'#{key}: {short_search}'
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), f'#{key} horizontal overflow'
    finally:
        context.close()


TOPBAR_GEOMETRY = r"""() => {
  const rect = el => {
    const r = el.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
  };
  const topbar = document.querySelector('.topbar');
  const menu = topbar.querySelector('.mobile-menu');
  const titleWrap = topbar.querySelector('.page-title');
  const title = titleWrap.querySelector('h1');
  const pageActions = topbar.querySelector('.page-actions');
  const actionButtons = [...pageActions.querySelectorAll('button,a[href],[role=button]')].filter(el => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
  });
  const bell = topbar.querySelector('.actions .bell');
  const account = topbar.querySelector('.actions .mobile-account');
  const controls = [
    {role: 'menu', ...rect(menu)},
    ...actionButtons.map((b, i) => ({
      role: b.classList.contains('phone-primary') ? 'plus' : `page-action-${i}`,
      label: b.getAttribute('aria-label') || b.textContent.trim(),
      ...rect(b),
    })),
    {role: 'bell', ...rect(bell)},
    {role: 'account', ...rect(account)},
  ];
  const paStyle = getComputedStyle(pageActions);
  const titleStyle = getComputedStyle(title);
  return {
    innerWidth: window.innerWidth,
    topbar: {...rect(topbar), scrollWidth: topbar.scrollWidth, clientWidth: topbar.clientWidth},
    controls,
    title: rect(title),
    titleWrap: rect(titleWrap),
    pageActions: {flexGrow: paStyle.flexGrow, flexShrink: paStyle.flexShrink, justifyContent: paStyle.justifyContent},
    titleStyle: {
      fontSize: parseFloat(titleStyle.fontSize),
      overflow: titleStyle.overflow,
      textOverflow: titleStyle.textOverflow,
      whiteSpace: titleStyle.whiteSpace,
      webkitLineClamp: titleStyle.webkitLineClamp,
    },
  };
}"""


def _boxes_overlap(a: dict, b: dict, tol: float = 0.5) -> bool:
    return (
        a['right'] > b['left'] + tol
        and b['right'] > a['left'] + tol
        and a['bottom'] > b['top'] + tol
        and b['bottom'] > a['top'] + tol
    )


@pytest.mark.parametrize(
    ('viewport', 'root_font_size'),
    [
        pytest.param({'width': 195, 'height': 422}, None, id='195px'),
        pytest.param({'width': 390, 'height': 844}, None, id='390px'),
        pytest.param({'width': 390, 'height': 844}, '200%', id='390px-200pct-text'),
    ],
)
def test_phone_topbar_controls_never_overlap_at_195_and_390_with_200pct_text(
    browser, live_server, viewport, root_font_size
):
    """Issue 313: at 195 CSS px (200% phone zoom) and 390 CSS px (default and 200% font size), top-bar controls
    (Menu, '+' primary action, Inbox bell, Account) retain >= 44 px targets with zero bounding-box overlap and the
    page title truncates cleanly inside its slot."""
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    try:
        if root_font_size:
            page.evaluate("size => document.documentElement.style.setProperty('font-size', size)", root_font_size)
        for route in ('home', 'requests'):
            navigate(page, route)
            expect(page.locator('.topbar .mobile-menu')).to_be_visible()
            expect(page.locator('.topbar .page-actions .phone-primary')).to_be_visible()
            expect(page.locator('.topbar .page-title h1')).to_be_visible()
            page.evaluate(
                '() => document.fonts.ready.then(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))))'
            )
            data = page.evaluate(TOPBAR_GEOMETRY)
            controls = data['controls']
            by_role = {c['role']: c for c in controls}
            assert 'menu' in by_role and 'plus' in by_role, (route, controls)

            # Icon-only .page-actions stays non-flexible at phone width.
            assert data['pageActions']['flexGrow'] == '0', (route, data['pageActions'])
            assert data['pageActions']['flexShrink'] == '0', (route, data['pageActions'])

            # Topbar fits within the viewport without horizontal clipping or overflow.
            assert data['topbar']['scrollWidth'] <= data['topbar']['clientWidth'] + 1, (route, data['topbar'])
            assert data['topbar']['right'] <= data['innerWidth'] + 1, (route, data['topbar'])

            # Every top-bar control retains a >= 44 px touch target inside the viewport.
            for ctrl in controls:
                assert ctrl['width'] >= 43.5 and ctrl['height'] >= 43.5, (route, ctrl)
                assert ctrl['left'] >= -0.5 and ctrl['right'] <= data['innerWidth'] + 1, (route, ctrl, data['innerWidth'])

            # Zero bounding-box overlap between any pair of top-bar controls (especially Menu and '+').
            for i, left_ctrl in enumerate(controls):
                for right_ctrl in controls[i + 1:]:
                    assert not _boxes_overlap(left_ctrl, right_ctrl), (route, left_ctrl, right_ctrl)

            # Title remains visible, contained inside .page-title / viewport, and never overlaps any control.
            title = data['title']
            title_wrap = data['titleWrap']
            title_style = data['titleStyle']
            assert title_wrap['width'] >= (80 if viewport['width'] <= 300 else 100), (route, title_wrap)
            assert title['width'] >= 40 and title['height'] > 0, (route, title)
            assert title['right'] <= title_wrap['right'] + 1 <= data['innerWidth'] + 1, (route, title, title_wrap)
            for ctrl in controls:
                assert not _boxes_overlap(title, ctrl), (route, title, ctrl)

            if viewport['width'] <= 300:
                assert title_style['whiteSpace'] == 'nowrap', (route, title_style)
                assert title_style['overflow'] == 'hidden', (route, title_style)
                assert title_style['textOverflow'] == 'ellipsis', (route, title_style)
            elif root_font_size == '200%':
                assert title_style['fontSize'] >= 28, (route, title_style)
                assert title_style['overflow'] == 'hidden', (route, title_style)
                assert title_style['webkitLineClamp'] == '2', (route, title_style)
    finally:
        context.close()
