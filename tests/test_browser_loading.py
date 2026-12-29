"""Loading states (loading.ts; DESIGN.md › Loading): the timing rules on a paused clock, sign-in success / refusal /
slow start, page skeletons giving way to content, busy buttons that cannot be pressed twice, reduced motion, and the
same on a phone in dark mode. Also: optimistic batches that save, fail, revert and retry, and long-job progress."""
import json
import os
import re
import pytest
from playwright.sync_api import expect
from .conftest import TEST_PASSWORD
from .test_browser import browser, live_server, sign_in, new_context, open_app, navigate, open_rota, pause_clock, holding, wait_held, wait_until  # noqa: F401
from .test_browser_operator_footer import wait_for_held_route

pytestmark = pytest.mark.browser
MODES = [(1440, 'light'), (390, 'dark')]


def paused(page):
    """Stop the page clock where it is: timers then run only through run_for."""
    pause_clock(page)
    page.clock.run_for(1000)


def test_timing_rules_on_a_paused_clock(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        # Home's cards read in the background; start from an idle page so the top bar below is this test's alone.
        expect(page.locator('#main .loading')).to_have_count(0)
        expect(page.locator('.top-progress')).not_to_have_class(re.compile(r'\bon\b'))
        paused(page)
        page.evaluate("""async () => {const L=await window.importBundle('loading.js');window.L=L;window.log=[];window.ends={};
          window.quick=L.delayed(()=>log.push('quick show'),()=>log.push('quick hide'));
          window.slow=L.delayed(()=>log.push('slow show'),()=>log.push('slow hide'));}""")
        # Under 300 ms nothing is shown at all.
        page.clock.run_for(200)
        page.evaluate("void quick.end().then(v=>ends.quick=v)")
        page.clock.run_for(400)
        assert page.evaluate('ends.quick') is False
        assert page.evaluate('log') == ['slow show']
        # Shown at 300 ms and ended at 600 ms: it stays until 700 ms (400 ms minimum), then gives way.
        page.evaluate("void slow.end().then(v=>ends.slow=v)")
        page.clock.run_for(99)
        assert page.evaluate("ends.slow") is None
        page.clock.run_for(1)
        assert page.evaluate("ends.slow") is True and page.evaluate('log') == ['slow show', 'slow hide']

        # A skeleton: invisible for 300 ms, nothing drawn over it, then after 15 s one line with its elapsed time and no
        # Retry while the read is live (DL-045); settle() waits out the minimum.
        page.evaluate("""() => {const sk=L.skeleton('table','Loading test…');sk.id='sk';document.querySelector('#main').prepend(sk);}""")
        sk = page.locator('#sk')
        expect(sk).to_have_class(re.compile(r'\bsk-wait\b'))
        expect(sk).to_have_attribute('aria-busy', 'true')
        page.clock.run_for(300)
        expect(sk).not_to_have_class(re.compile(r'\bsk-wait\b'))
        expect(page.locator('#loading-live')).to_have_text('Loading test…')
        page.clock.run_for(14699)
        expect(sk.locator('.sk-slow, .spinner')).to_have_count(0)  # the moving skeleton alone (owner, 8 Nov 2026)
        page.clock.run_for(1)
        expect(sk.locator('.sk-slow')).to_have_text('Still loading · 0:15')
        expect(page.locator('#loading-live')).to_have_text('Still loading')  # said once, never the ticking clock
        page.clock.run_for(3000)
        expect(sk.locator('.sk-slow')).to_have_text('Still loading · 0:18')
        expect(sk.get_by_role('button')).to_have_count(0)  # no Retry during a live read
        page.evaluate("void L.settle(document.querySelector('#sk')).then(v=>ends.sk=v)")
        page.clock.run_for(1)
        assert page.evaluate('ends.sk') is True
        expect(sk).not_to_have_attribute('aria-busy', 'true')

        # Busy labels and the top progress bar.
        assert page.evaluate("['Apply 3 fixes','Save','Sign in','Publish…'].map(L.busyLabel)") == ['Applying 3 fixes…', 'Saving…', 'Sign in', 'Publishing…']
        page.evaluate("() => {window.work=new Promise(r=>window.finish=r);L.track(work);}")
        bar = page.locator('.top-progress')
        page.clock.run_for(299)
        expect(bar).not_to_have_class(re.compile(r'\bon\b'))
        page.clock.run_for(1)
        expect(bar).to_have_class(re.compile(r'\bon\b'))
        page.evaluate('finish()')
        page.clock.run_for(399)
        expect(bar).to_have_class(re.compile(r'\bon\b'))
        page.clock.run_for(1)
        expect(bar).not_to_have_class(re.compile(r'\bon\b'))
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', MODES, ids=['desktop-light', 'phone-dark'])
def test_button_busy_and_no_double_press(browser, live_server, width, scheme):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        page.evaluate("""async () => {const {button,withIcon}=await window.importBundle('dom.js');window.runs=0;
          const b=withIcon(button('Apply 3 fixes',()=>{runs++;return new Promise(r=>window.release=r);},'primary'),'check');
          b.id='apply';document.querySelector('#main').prepend(b);}""")
        apply = page.locator('#apply')
        apply.click()
        apply.dispatch_event('click')  # a second press while it works is ignored
        expect(apply).to_have_attribute('aria-busy', 'true')
        expect(apply).to_be_disabled()
        expect(apply).to_have_text('Applying 3 fixes…')
        expect(apply.locator('.spinner')).to_have_count(1)
        expect(apply.locator('svg')).to_have_count(0)
        assert page.evaluate('runs') == 1
        page.evaluate('release()')
        expect(apply).to_have_text('Apply 3 fixes')
        expect(apply.locator('svg')).to_have_count(1)
        expect(apply).to_be_enabled()
        expect(apply).not_to_have_attribute('aria-busy', 'true')
    finally:
        context.close()


def form(page):
    return page.get_by_label('Username or email', exact=True), page.get_by_label('Password', exact=True), page.get_by_role('button', name=re.compile('^Sign'))


@pytest.mark.parametrize('width,scheme', MODES, ids=['desktop-light', 'phone-dark'])
def test_sign_in_busy_then_frame_at_once_and_slow_start(browser, live_server, width, scheme):
    context = new_context(browser, {'width': width, 'height': 900})
    try:
        page = open_app(context, live_server)
        page.emulate_media(color_scheme=scheme)
        held, lists = [], []
        page.route('**/auth/login', lambda route: held.append(route))
        page.route('**/api/catalogues*', lambda route: lists.append(route))
        user, password, submit = form(page)
        user.fill('coordinator')
        page.get_by_role('button', name='Continue', exact=True).click()
        password.fill(TEST_PASSWORD)
        submit.click()
        wait_for_held_route(page, held)
        # Only the button changes: spinner and "Signing in…", fields locked, nothing pressed twice.
        expect(submit).to_have_text('Signing in…')
        expect(submit.locator('.spinner')).to_have_count(1)
        expect(user).to_have_attribute('readonly', '')
        expect(password).to_have_attribute('readonly', '')
        password.press('Enter')  # Enter while signing in sends nothing
        held.pop().continue_()
        # The app frame appears at once (name in the account button), the page as a skeleton under the top bar.
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
        wait_for_held_route(page, lists)
        skeleton = page.locator('#main .loading.page-sk')
        expect(skeleton).to_be_visible()
        expect(skeleton).to_have_attribute('aria-busy', 'true')
        expect(page.locator('.login-layout')).to_have_count(0)
        assert len(held) == 0  # Enter while signing in sent nothing
        page.clock.run_for(3000)
        expect(skeleton.locator('.sk-slow, .spinner')).to_have_count(0)  # nothing drawn over the skeleton
        page.clock.run_for(12000)
        expect(skeleton.locator('.sk-slow')).to_contain_text('Still loading · 0:1')  # its elapsed time
        expect(skeleton.get_by_role('button', name='Retry')).to_have_count(0)  # never Retry while the read is live
        lists.pop().continue_()
        expect(page.locator('#main[data-loaded-view=home]')).to_have_count(1)
        expect(page.locator('#main .loading.page-sk')).to_have_count(0)
        expect(page.locator('#main .fade-in').first).to_be_attached()
    finally:
        context.close()


def test_sign_in_refused_keeps_input_and_focuses_password(browser, live_server):
    context = new_context(browser)
    try:
        page = open_app(context, live_server)
        user, password, submit = form(page)
        user.fill('coordinator')
        page.get_by_role('button', name='Continue', exact=True).click()
        password.fill('not-the-password')
        submit.click()
        expect(page.locator('#login-error .notice')).to_be_visible()
        expect(submit).to_have_text('Sign in')
        expect(submit).to_be_enabled()
        expect(password).to_be_focused()
        expect(password).to_have_attribute('aria-invalid', 'true')
        expect(user).to_have_value('coordinator')
        expect(password).to_have_value('not-the-password')
        expect(user).not_to_have_attribute('readonly', '')
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', MODES, ids=['desktop-light', 'phone-dark'])
def test_page_skeleton_gives_way_to_content(browser, live_server, width, scheme):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        # Record polite live-region announcements as they occur so slow CI load cannot miss
        # 'Loading Requests…' after LIVE_CLEAR_MS clears it or RETRY_AFTER replaces it with 'Still loading'.
        page.evaluate("""() => {
          window.__loadingLive = [];
          let last = document.getElementById('loading-live')?.textContent || '';
          new MutationObserver(() => {
            const text = document.getElementById('loading-live')?.textContent || '';
            if (text !== last) { last = text; if (text) window.__loadingLive.push(text); }
          }).observe(document.body, {childList: true, subtree: true, characterData: true});
        }""")
        held = []
        page.route('**/api/requests/all*', lambda route: held.append(route))
        page.evaluate("location.hash='requests'")
        wait_held(page, held)
        skeleton = page.locator('#main .loading.page-sk.sk-table')
        expect(skeleton).to_be_visible()
        expect(skeleton).not_to_have_class(re.compile(r'\bsk-wait\b'))
        expect(page.locator('.topbar .top-progress.on')).to_have_count(1)
        page.wait_for_function("() => window.__loadingLive.includes('Loading Requests…')")
        said = page.evaluate('() => window.__loadingLive')
        if 'Still loading' in said:
            assert said.index('Loading Requests…') < said.index('Still loading'), said
        expect(page.locator('#loading-live')).to_have_attribute('aria-live', 'polite')
        # Header stays usable while the page loads.
        expect(page.get_by_role('button', name='Inbox')).to_be_enabled()
        page.route('**/api/requests/all*', lambda route: route.continue_())
        for route in held:
            route.continue_()
        expect(page.locator('#main[data-loaded-view=requests]')).to_have_count(1)
        expect(page.locator('#main .loading.page-sk')).to_have_count(0)
        expect(page.locator('.topbar .top-progress.on')).to_have_count(0)
    finally:
        context.close()


def test_reduced_motion_keeps_states_without_movement(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(reduced_motion='reduce')
        page.evaluate("""async () => {const L=await window.importBundle('loading.js');const sk=L.skeleton('cards');sk.id='sk';document.querySelector('#main').prepend(sk);
          L.track(new Promise(()=>{}));}""")
        sk = page.locator('#sk')
        expect(sk).not_to_have_class(re.compile(r'\bsk-wait\b'))
        expect(page.locator('.top-progress.on')).to_have_count(1)
        assert sk.locator('.sk').first.evaluate('n => getComputedStyle(n).animationName') == 'none'
        assert page.locator('.top-progress').evaluate("n => getComputedStyle(n,'::after').animationName") == 'none'
        assert page.locator('.top-progress').evaluate("n => getComputedStyle(n,'::after').left") == '0px'
    finally:
        context.close()


def unassign(page):
    """Unassign from the selection bar; a narrow bar folds it into ⋯ More."""
    bar = page.get_by_role('toolbar', name='Bulk actions')
    expect(bar).to_be_visible()
    if bar.get_by_role('button', name='Unassign').is_visible():
        bar.get_by_role('button', name='Unassign').click()
    else:
        bar.get_by_role('button', name='More actions').click()
        page.get_by_role('menu', name='More actions').get_by_role('menuitem', name='Unassign').click()


@pytest.mark.parametrize('width,scheme', MODES, ids=['desktop-light', 'phone-dark'])
def test_optimistic_batch_saving_failure_revert_and_retry(browser, live_server, h, width, scheme):
    from .test_browser_resolve_issues import conflicted, issues_page, group
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')
        main = issues_page(page)
        held = []
        page.route('**/api/commands', lambda route: held.append(route))
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        unassign(page)
        wait_for_held_route(page, held)
        # At once: the rows read as saving (spinner, dotted underline), before the server answers.
        expect(main.locator('.save-mark.saving').first).to_be_visible()
        # A refusal puts each row back with "Couldn't save · Retry".
        held.pop().fulfill(status=503, content_type='application/json', body=json.dumps({'error': {'code': 'CATALOGUE_BUSY', 'message': 'Busy, try again'}}))
        expect(main.locator('.save-mark.saving')).to_have_count(0)
        failed = main.locator('.save-mark.failed').first
        expect(failed).to_contain_text("Couldn't save")
        expect(page.locator('.toast').filter(has_text='Busy, try again')).to_be_visible()
        expect(main.locator('.issues-counts')).to_contain_text(' · 0 resolved')
        # Retry sends it again and the rows confirm with a tick.
        page.unroute('**/api/commands')
        failed.get_by_role('button', name='Retry').click()
        expect(main.locator('.issues-counts')).not_to_contain_text(' · 0 resolved')
        expect(main.locator('.save-mark.failed')).to_have_count(0)
        if width >= 768:  # the table's Fix column confirms with a tick (phone cards say it in their line)
            expect(main.locator('.save-mark.saved').first).to_contain_text('Unassigned')
        expect(page.locator('.toast').filter(has_text='issues resolved').last.get_by_role('button', name='Undo')).to_be_visible()
    finally:
        context.close()


def test_conflict_reverts_without_retry(browser, live_server, h):
    from .test_browser_resolve_issues import conflicted, issues_page
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')
        main = issues_page(page)
        page.route('**/api/commands', lambda route: route.fulfill(status=409, content_type='application/json',
                   body=json.dumps({'error': {'code': 'STALE_REVISION', 'message': 'This record changed meanwhile.'}})))
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        unassign(page)
        failed = main.locator('.save-mark.failed').first
        expect(failed).to_have_text("Couldn't save")
        expect(failed.get_by_role('button', name='Retry')).to_have_count(0)
        expect(page.locator('.toast').filter(has_text='changed while you were working')).to_be_visible()
    finally:
        context.close()


def test_long_job_progress_reads_percent_steps_and_time_used(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.evaluate("""async () => {const {generationProgress}=await window.importBundle('generation_options.js');
          const n=generationProgress({status:'running',progress:{stage:'finding',time_limit_seconds:120,elapsed_seconds:70,search_started_seconds:10}},70);
          n.id='job';document.querySelector('#main').prepend(n);}""")
        job = page.locator('#job')
        # FD-04: one line (step n/5 in the contract's stage words, percent, time used, and the allowance left said as a
        # ceiling, "up to": never a forecast, A4) over one bar. Times in duration words (83ae3d14b, one unit everywhere).
        expect(job.locator('.auto-stage')).to_have_text('3/5 Searching · 53% · 1 min used · up to 1 min left')  # ME-02: the footer's search clock
        expect(job.get_by_role('progressbar')).to_have_attribute('value', '53')
        expect(job.locator('ol, .muted:not(.auto-time)')).to_have_count(0)
        expect(job).not_to_contain_text('you can keep working')
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme,todays', [(1440, 'light', True), (390, 'dark', True), (1440, 'light', False)],
                         ids=['desktop-light', 'phone-dark', 'new-look'])
def test_schedule_forward_action_applies_in_place_with_two_requests(browser, live_server, h, width, scheme, todays):
    """Remove a person from a session (the footer's blocking list): the whole rota on the first session action (the draft
    opens on its window), then the command, whose delta patches the draft held — no session, lists in memory, rota list,
    published days or jobs; the grid is patched without a reload, scroll and selection kept."""
    from .test_leave_disclosure import rota
    from .test_browser_qa_planner_a2 import settled
    w, _ = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900}, todays_look=todays)
    scroll_states = []

    def record_scroll(stage):
        scroll_states.append(page.evaluate("""stage => ({stage,y:scrollY,
          active:{tag:document.activeElement?.tagName,name:document.activeElement?.getAttribute('aria-label')},
          layout:[...document.querySelectorAll('.topbar,.planner-bar,.app-footer,.planner-main')].map(n=>({
            class:n.className,top:n.getBoundingClientRect().top,height:n.getBoundingClientRect().height,fitted:n.dataset.fitted}))})""", stage))

    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'planner')
        if width < 768:
            open_rota(page, w['id']); settled(page)
        else:
            # a draft opens on its first day's week, which here ends before its one session: the forward action below
            # needs that session's week on screen.
            day = h.detail(w)['shifts'][0]['start'][:10]
            navigate(page, f"schedule/week/{day}?edit={w['id']}"); settled(page)
        expect(page.locator('.topbar .planner-bar')).to_have_attribute('data-fitted', '1')
        page.evaluate("document.querySelector('.topbar').dataset.mark='kept';window.scrollTo(0,40)")
        scrolled = page.evaluate('scrollY')
        record_scroll('baseline')
        with page.expect_response(re.compile(r'/rule-map$')):  # read on the first hover, not by the action
            page.locator('.planner-main').dispatch_event('pointerover')
        # From the keyboard: focusing a sticky footer control never scrolls the page (its scroll-margin, app.css).
        must = page.locator('.app-footer .fix-pills').get_by_role('button', name=re.compile(r'^\d+ must fix'))
        must.focus()
        assert page.evaluate('scrollY') == scrolled
        must.press('Enter')
        head = page.locator('.popover.fix-pop')
        expect(head).to_be_visible()  # the Fix list's head reads; it holds no buttons on its rows (D9)
        record_scroll('issues-open')
        page.keyboard.press('Escape')
        expect(head).to_have_count(0)
        if width < 768:
            return  # D10: planning edits stay on a desktop (the phone planner is an agenda without person chips)
        sent = []
        page.on('request', lambda r: sent.append(r.url.split('/api/')[1]) if '/api/' in r.url and not re.search(r'/api/(pulse|events)', r.url) else None)
        # The forward action, in place: a person taken off a session from the grid.
        page.locator('.planner-main .pchip').first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove from this session')).click()
        record_scroll('issues-closed')
        expect(page.locator('.toast').last.get_by_role('button', name='Undo')).to_be_visible()
        expect(page.locator('.planner-main .pchip.is-saving')).to_have_count(0)
        expect(page.locator('#main[data-loaded-view=schedule] .planner-main')).to_be_visible()
        # The whole rota for the first session action, then the edit: nothing else (no read after it; a hover over the
        # redrawn grid may read the new rule map, as any first hover).
        assert [u for u in sent if not u.endswith('/rule-map')] == ['workspaces/' + w['id'] + '?view=schedule', 'commands'], sent
        assert sent.count(f"workspaces/{w['id']}/rule-map") <= 1, sent
        assert page.evaluate("document.querySelector('.topbar')?.dataset.mark") == 'kept', 'redrawn in place, not a page reload'
        record_scroll('grid-ready')
        # The grid mounts before ResizeObserver fits the replacement header; scroll anchoring follows that layout.
        expect(page.locator('.topbar .planner-bar')).to_have_attribute('data-fitted', '1')
        try:
            page.wait_for_function('expected => scrollY === expected', arg=scrolled)
        finally:
            record_scroll('after-fit')
            print('Schedule scroll checkpoints: ' + json.dumps(scroll_states))
        assert page.evaluate('scrollY') == scrolled
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', MODES, ids=['desktop-light', 'phone-dark'])
def test_enter_submits_each_sign_in_step(browser, live_server, width, scheme):
    """QA-076: each step is a native form, so Enter in the field sends it like the button does. The username step sends
    /auth/identify, the password step /auth/login. (A CDP key event without text "\r" never submits a form; Playwright's
    press sends a real Enter.)"""
    context = new_context(browser, {'width': width, 'height': 900})
    try:
        page = open_app(context, live_server)
        page.emulate_media(color_scheme=scheme)
        user, password, _ = form(page)
        user.fill('coordinator')
        with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith('/auth/identify')):
            user.press('Enter')
        expect(password).to_be_visible()
        expect(password).to_be_focused()  # the password step takes focus, the username stays in the form (hidden)
        expect(page.locator('input[autocomplete=username]')).to_have_value('coordinator')
        password.fill(TEST_PASSWORD)
        with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith('/auth/login')):
            password.press('Enter')
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
    finally:
        context.close()


# The words of the page nobody could read: under an ancestor that is nearly invisible.
UNSEEN = """() => {const main=document.querySelector('#main'),walk=document.createTreeWalker(main,NodeFilter.SHOW_TEXT);let seen=0,faded=0;
  while(walk.nextNode()){if(!walk.currentNode.textContent.trim())continue;let n=walk.currentNode.parentElement;
    if(!n.checkVisibility())continue;for(;n&&Number(getComputedStyle(n).opacity)>.35;n=n.parentElement);n?faded++:seen++;}
  return {seen,faded};}"""


PRINTED = os.getenv('PRINTED_PDF')  # keeps the printed page for a look


def hold_frames(page):
    """No animation gets past its first frame, as when a busy browser goes on painting it."""
    page.emulate_media(reduced_motion='no-preference')
    session = page.context.new_cdp_session(page)
    session.send('Animation.enable')
    session.send('Animation.setPlaybackRate', {'playbackRate': 0})


def open_after_skeleton(page, route, read):
    """The page reloads and draws itself after a skeleton that showed, so it fades in."""
    with holding(page) as held:
        held.hold(read)
        page.reload()
        wait_held(page, held[read])
        expect(page.locator('#main .loading.page-sk:not(.sk-wait)')).to_be_visible()
        held.release(read)
    expect(page.locator(f'#main[data-loaded-view={route}]')).to_have_count(1)
    expect(page.locator('#main .fade-in').first).to_be_attached()


@pytest.mark.parametrize('route,read', [('people', '**/api/catalogues*'), ('requests', '**/api/requests/all*'), ('schedule', '**/api/workspaces?*')])
def test_a_page_is_seen_even_when_its_fade_never_runs(browser, live_server, h, route, read):
    """The page faded in from opacity 0: painted at its first frame, it was blank beside a full footer."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, route)
        hold_frames(page)
        open_after_skeleton(page, route, read)
        read_now = page.evaluate(UNSEEN)
        assert read_now['faded'] == 0 and read_now['seen'] > 5, read_now
    finally:
        context.close()


def test_a_page_does_not_fade_with_reduced_motion(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        page.emulate_media(reduced_motion='reduce')
        open_after_skeleton(page, 'people', '**/api/catalogues*')
        assert page.evaluate("() => document.getAnimations().length") == 0
    finally:
        context.close()


def test_the_next_week_is_seen_even_when_its_fade_never_runs(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', route='schedule')
    try:
        hold_frames(page)
        page.get_by_role('button', name=re.compile('^Next ')).first.click()
        expect(page.locator('.pv-next').first).to_be_attached()  # it slides in
        assert page.evaluate(UNSEEN)['faded'] == 0
    finally:
        context.close()


def test_a_rota_printed_while_it_comes_in_is_printed_in_full(browser, live_server, h):
    """Printed from the Schedule page itself with the entrance at its first frame: nothing on paper is pale or moved."""
    w = h.shift(h.workspace('Printed rota', '2026-10-04', '2026-10-11'))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    entering = """() => {const all=[...document.querySelectorAll('#main .fade-in,#main .pv-enter')];
      return {n:all.length,pale:all.filter(n=>getComputedStyle(n).opacity!=='1').length,moved:all.filter(n=>getComputedStyle(n).transform!=='none').length};}"""
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        hold_frames(page)
        open_after_skeleton(page, 'schedule', '**/api/workspaces?*')
        expect(page.locator('.wk-grid .pchip').first).to_be_visible()
        assert page.evaluate(entering)['pale'] > 0
        page.emulate_media(media='print', reduced_motion='no-preference')
        on_paper = page.evaluate(entering)
        assert on_paper['n'] > 0 and on_paper['pale'] == on_paper['moved'] == 0, on_paper
        if PRINTED:
            page.pdf(path=PRINTED, landscape=True, print_background=True)
        page.emulate_media(media='screen')
    finally:
        context.close()


def test_the_page_that_cannot_be_reached_is_seen_even_when_its_fade_never_runs(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        hold_frames(page)
        page.route('**/api/me*', lambda r: r.abort())
        page.reload()
        failed = page.locator('#main.boot-failed')
        expect(failed).to_contain_text('can’t be reached')
        assert failed.evaluate('n=>getComputedStyle(n).opacity') == '1'
        expect(failed.get_by_role('button', name='Retry', exact=True)).to_be_visible()
    finally:
        context.close()


START = "() => {const m=document.querySelector('#main.boot');return m&&{opacity:getComputedStyle(m.querySelector('h1')).opacity,logo:getComputedStyle(m.querySelector('.brand-logo')).opacity,words:m.querySelector('h1').textContent,moving:m.getAnimations().length};}"


@pytest.mark.parametrize('lost', [('start.js',), ('start.js', 'startup.js'), ()])
def test_the_start_screen_waits_without_an_animation_and_shows_without_a_script(browser, live_server, lost):
    """Its first 300 ms show only the logo. A timer ends them, never an animation; with no script it shows at once."""
    context = new_context(browser)
    page = context.new_page()
    hold_frames(page)
    # The start screen's 300 ms end only after the first look, however long a busy machine takes to get there.
    page.add_init_script("""const later = setTimeout; window.setTimeout = (run, ms, ...rest) => {
      if (ms !== 300 || window.__first) return later(run, ms, ...rest);
      window.__waits = true; return later(function due() {window.__first ? run() : later(due, 10);}, ms);};""")
    # The first look: once its body and its styles are there, the earliest it can be painted (the head's styles hold the
    # painting, not the parsing).
    page.add_init_script("""const look = () => {const styles = [...document.querySelectorAll('link[rel=stylesheet]')];
      if (!window.__first && document.querySelector('#main.boot h1') && styles.length && styles.every(l => l.sheet)) window.__first = (""" + START + """)();};
      new MutationObserver(look).observe(document, {childList: true, subtree: true}); document.addEventListener('load', look, true);""")
    if 'startup.js' in lost:
        page.route(re.compile(r'/assets/(?:[0-9a-f]{64}/)?startup\.js$'), lambda route: route.abort())
    # The app's own code waits for that look: running or failing sooner, it would have changed the screen.
    waiting, looked = [], []
    settle = lambda route: route.abort() if 'start.js' in lost else route.continue_()
    page.route(re.compile(r'/assets/(?:[0-9a-f]{64}/)?start\.js$'), lambda route: settle(route) if looked else waiting.append(route))
    page.route('**/api/me*', lambda route: None)  # never answers: the screen stays
    page.route('**/auth/config*', lambda route: None)
    try:
        page.goto(live_server, wait_until='commit')
        page.wait_for_function('() => window.__first')
        first = page.evaluate('() => window.__first')
        looked.append(True)
        for route in waiting:
            settle(route)
        assert first['opacity'] == ('1' if 'startup.js' in lost else '0') and first['moving'] == 0 and first['logo'] == '1', first
        assert bool(page.evaluate('() => window.__waits')) == ('startup.js' not in lost)  # the wait is 300 ms, by a timer
        wait_until(page, lambda: page.evaluate(START)['opacity'] == '1', 'the start screen stayed blank', 10)
        page.evaluate("() => document.documentElement.classList.add('starting')")  # the wait, set again by hand
        if lost == ('start.js',):  # a start that failed says so at once: it never waits
            expect(page.locator('#main.boot-failed')).to_have_count(1)
            assert page.evaluate(START)['opacity'] == '1'
            return
        # Printed during those 300 ms, it is on the paper.
        assert page.evaluate(START)['opacity'] == '0'
        page.emulate_media(media='print')
        assert page.evaluate(START)['opacity'] == '1'
    finally:
        context.close()


def test_a_failed_start_never_names_the_default_brand_first(browser, live_server):
    """No name until the deployment's own is known."""
    context = new_context(browser)
    page = context.new_page()
    page.add_init_script("""window.__seen=[];new MutationObserver(()=>{const m=document.querySelector('#main.boot'),t=m?.querySelector('h1')?.textContent;
      if(m&&getComputedStyle(m.querySelector('h1')).opacity!=='0'&&__seen.at(-1)!==t)__seen.push(t);}).observe(document,{childList:true,subtree:true,characterData:true,attributes:true});""")
    page.route(re.compile(r'/assets/(?:[0-9a-f]{64}/)?start\.js$'), lambda route: route.fulfill(status=502, body=''))
    page.route('**/api/branding', lambda route: route.fulfill(json={'short_name': 'Cedar', 'app_name': 'Cedar clinical rota'}))
    try:
        page.goto(live_server, wait_until='commit')
        expect(page.get_by_role('heading', name='Cedar can’t be reached', exact=True)).to_be_visible()
        wait_until(page, lambda: page.evaluate('() => __seen.length') > 0, 'the failure was never seen', 10)
        seen = page.evaluate('() => __seen')
        assert seen[-1] == 'Cedar can’t be reached' and not [t for t in seen if t.startswith('Rota can')], seen
    finally:
        context.close()


def test_a_shown_skeleton_does_not_dip_when_it_moves_and_a_menu_keeps_its_arrow(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        hold_frames(page)
        dip = page.evaluate("""() => {const main=document.querySelector('#main'),n=document.createElement('div');n.className='loading';main.append(n);
          n.getBoundingClientRect();n.remove();main.prepend(n);const o=getComputedStyle(n).opacity;n.remove();return o;}""")
        assert dip == '1'
        page.get_by_role('button', name=re.compile('^Sort')).first.click()
        gap = page.evaluate("""() => {const a=document.querySelector('.pop-arrow'),p=a.previousElementSibling,r=a.getBoundingClientRect(),b=p.getBoundingClientRect(),y=r.top+r.height/2;
          return {gap:a.classList.contains('top')?y-b.top:y-b.bottom,opacity:getComputedStyle(a).opacity,moving:[a,p].map(n=>getComputedStyle(n).animationDuration)};}""")
        assert abs(gap['gap']) <= 1 and gap['opacity'] == '1' and gap['moving'][0] == gap['moving'][1], gap  # one move, together
    finally:
        context.close()
