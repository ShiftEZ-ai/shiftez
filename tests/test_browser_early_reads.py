"""The reads a start asks for before the app's code is here (startup.ts) are used only while nothing can have changed since."""
from contextlib import suppress
from datetime import timedelta
import re

import pytest
from playwright.sync_api import Error as PlaywrightError, expect

from .test_browser import PAGE_LOAD_MS, browser, bundle_file, expect_loaded, live_server, new_context, reads_settled, route_fetch, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_access_pages import Reader
from .test_browser_published_changes import local_today, published
from .test_browser_others_changes import SEND
from .test_browser_published_currency import RELOADED

pytestmark = pytest.mark.browser
KNOWN = "() => location.hash in (JSON.parse(localStorage.getItem('rota.first-reads'))?.reads || {})"
# The early reads not taken yet, and whether each is answered.
LEFT = "() => Object.fromEntries([...(globalThis.rotaEarly?.replies ?? [])].map(([path, r]) => [path, !!r.answered || path === '/api/publications']))"
PUBLICATIONS = re.compile(r'/api/publications$')
REPORTS = re.compile(r'/api/fairness/(?:distribution|exposure)\?')
GOALS = re.compile(r'/api/fairness/goals\?')
# A goal's own figures: they follow the rota that the goals follow, whose id is in the address.
GOAL = re.compile(r'/api/fairness/distribution\?.*\bgoal_id=.*\bworkspace_id=([\w-]+)')


def opened_before(page, address, name):
    page.evaluate('a => {location.hash = a;}', address)
    expect_loaded(page, name)
    page.reload()
    expect_loaded(page, name)
    page.wait_for_function(KNOWN)


def test_first_home_uses_the_department_lists_asked_for_before_the_app(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', route='home')
    scripts, asked = [], []
    path = '/api/catalogues?boot=true&people_scope=department'
    try:
        page.wait_for_function(KNOWN)
        page.evaluate("() => localStorage.removeItem('rota.first-reads')")
        page.route(bundle_file('app.js'), lambda route: scripts.append(route))
        page.on('request', lambda r: asked.append(r.url.removeprefix(live_server)) if '/api/catalogues?boot=' in r.url else None)
        page.reload(wait_until='commit')
        wait_until(page, lambda: scripts and page.evaluate(LEFT).get(path), lambda: str(page.evaluate(LEFT)))
        assert asked == [path]
        for route in scripts:
            route.continue_()
        page.unroute(bundle_file('app.js'))
        expect_loaded(page, 'home')
        reads_settled(page)
        assert asked == [path]
        assert page.evaluate(LEFT) == {}
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_retry_after_a_failed_start_asks_again(browser, live_server, h):
    """The lists fail, a rota is published, then Retry: the week shows it, not what was read before."""
    day = local_today() + timedelta(days=1)
    context, page = sign_in(browser, live_server, 'coordinator')
    scripts, done = [], []
    try:
        opened_before(page, f'#schedule/week/{day.isoformat()}', 'schedule')
        lists = re.compile(r'/api/(catalogues|leave-types)')
        page.route(lists, lambda route: route.fulfill(status=503, json={'error': {'code': 'X', 'message': 'Synthetic failure.'}}))
        page.route(bundle_file('app.js'), lambda route: scripts.append(route))
        page.on('response', lambda r: done.append(r.url))
        page.reload(wait_until='commit')
        wait_until(page, lambda: scripts and any('/api/schedule/sessions?' in url for url in done), lambda: str(done))
        scripts.pop().continue_()
        retry = page.get_by_role('button', name='Retry', exact=True).first
        expect(retry).to_be_visible(timeout=15000)
        published(h)
        page.unroute(lists)
        done.clear()
        retry.click()
        expect_loaded(page, 'schedule')
        expect(page.locator('#schedule-view .pchip').first).to_be_visible()
        assert any('/api/schedule/sessions?' in url for url in done), done
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def slow_fairness(page, also=()):
    """Fairness starting with its reports answered early, its first drawing held at the list of published rotas. `also`:
    addresses that are read ahead too. The page itself remembers those of its later reads only after a slow drawing."""
    opened_before(page, '#insights/fairness', 'insights')
    page.evaluate("""paths => { const known = JSON.parse(localStorage.getItem('rota.first-reads'));
        known.reads[location.hash] = [...new Set([...known.reads[location.hash], ...paths])];
        localStorage.setItem('rota.first-reads', JSON.stringify(known)); }""", list(also))
    scripts, held, asked, live = [], [], [], []
    page.route(PUBLICATIONS, lambda route: held.append(route))
    page.route(bundle_file('app.js'), lambda route: scripts.append(route))
    page.on('request', lambda r: asked.append(r.url) if REPORTS.search(r.url) else None)
    page.reload(wait_until='commit')
    page.on('request', lambda r: live.append(r) if '/api/events' in r.url else None)
    wait_until(page, lambda: scripts and (early := page.evaluate(LEFT)) and all(early.values()) and any(map(REPORTS.search, early)), lambda: str(page.evaluate(LEFT)))
    early = set(filter(REPORTS.search, page.evaluate(LEFT)))
    scripts.pop().continue_()
    # The app has taken over all that comes before the reports, and listens for changes.
    wait_until(page, lambda: held and live and '/api/publications' not in page.evaluate(LEFT), lambda: str(page.evaluate(LEFT)))
    assert early <= set(page.evaluate(LEFT))
    asked.clear()
    return early, held, asked


OLD = 4321
# Whether a figure marked by marked_as_old stands in `selector`; the page writes 4,321.
OLD_SHOWN = "selector => (document.querySelector(selector)?.textContent || '').replaceAll(',', '').includes('4321')"


def marked_as_old(value):
    """The answer with every person's figure set to OLD, so that it can be told on the page."""
    if isinstance(value, dict):
        return {key: OLD if key in ('actual', 'value') and 'person_id' in value else marked_as_old(part) for key, part in value.items()}
    return [marked_as_old(part) for part in value] if isinstance(value, list) else value


def goals_answers(page):
    answers = []
    page.on('response', lambda r: answers.append(r) if GOALS.search(r.url) else None)
    return answers


def of_the_rota_followed(url, answers):
    """The goal's figure for the rota that the last goals answer names: a publication can make the goals follow another."""
    return url.replace(match[1], answers[-1].json()['workspace']['id']) if (match := GOAL.search(url)) else url


def sections_drawn(page):
    """Every read has its reply and every section shows it: a skeleton that has appeared stays for a moment (loading.ts
    MIN_SHOWN), so on a slow machine the replies are all here while it still says "Loading…"."""
    reads_settled(page)
    expect(page.locator('#main [aria-busy=true]')).to_have_count(0)


@pytest.mark.parametrize('since', ['published elsewhere', 'own save', 'too old', 'nothing'])
def test_a_first_page_never_uses_what_was_read_before_a_change(browser, live_server, h, since):
    w = h.workspace('Later rota', '2026-10-18', '2026-10-25')
    at = {'start': '2026-10-20T13:00:00+02:00', 'end': '2026-10-20T16:00:00+02:00'}
    h.publish(h.shift(w, **at, people=[{'person_id': h.seed['people'][0], **at}])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator')
    answers = goals_answers(page)
    try:
        early, held, asked = slow_fairness(page)
        if since == 'published elsewhere':
            with page.expect_response(re.compile(r'/api/(me|catalogues)'), timeout=60000):  # the refresh after its live update
                published(h)
        elif since == 'own save':
            page.evaluate(SEND, ['availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                                         'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00'}])
        elif since == 'too old':
            page.evaluate('() => {for (const r of rotaEarly.replies.values()) r.at -= 60000;}')
        for route in held:
            route.continue_()
        page.unroute(PUBLICATIONS)
        page.unroute(bundle_file('app.js'))
        expect_loaded(page, 'insights')
        sections_drawn(page)
        if since != 'nothing':
            early = {of_the_rota_followed(url, answers) for url in early}
        again = early & {url.removeprefix(live_server) for url in asked}  # the page may also ask for what was not read early
        if since == 'nothing':
            # The goal's figure waits for the goals, and what was read ahead ends with the first drawing (app.ts boot): it
            # is asked for a second time unless that drawing was slow.
            assert not [url for url in again if not GOAL.search(url)], again
        else:
            assert again == early
        shown = page.locator('#main').inner_text()
        page.reload()
        expect_loaded(page, 'insights')
        sections_drawn(page)
        assert page.locator('#main').inner_text() == shown
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_fairness_built_twice_shows_its_figures_whichever_build_is_drawn_last(browser, live_server, h):
    """A live update builds Fairness again while its first build still waits for the published versions. The first build
    gets them last and is never shown; the page on screen still fills every part."""
    published(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    versions, figures = [], []
    try:
        page.route(PUBLICATIONS, lambda route: versions.append(route))
        page.evaluate("() => {location.hash = '#insights/fairness';}")
        wait_held(page, versions)
        h.publish(h.shift(h.workspace('Later rota', '2026-11-08', '2026-11-15'), start='2026-11-09T13:00:00+02:00',
                          end='2026-11-09T16:00:00+02:00')['workspace'])
        wait_held(page, versions, count=2)
        page.route(re.compile(r'/api/fairness/'), lambda route: figures.append(route))
        versions[1].continue_()
        wait_held(page, figures)
        expect(page.locator('.fx-page [aria-busy=true]')).not_to_have_count(0)
        versions[0].continue_()
        reads_settled(page, figures)
        page.unroute(PUBLICATIONS)
        page.unroute(re.compile(r'/api/fairness/'))  # lets the held ones through
        sections_drawn(page)
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('since', ['another rota', 'a later rota', 'nothing'])
def test_a_goals_early_figure_is_never_shown_after_a_publication(browser, live_server, h, since):
    """The goal's figure is asked for last, once the goals are there. Its early answer is marked here. After a
    publication the page says that it is loading, first without the goals and then without the figure, asks for the figure
    of the rota the goals name now, also when that is the same one, and shows only that. Without a publication every answer
    is marked, and the page shows it."""
    w = h.workspace('Later rota', '2026-10-18', '2026-10-25')
    at = {'start': '2026-10-20T13:00:00+02:00', 'end': '2026-10-20T16:00:00+02:00'}
    h.publish(h.shift(w, **at, people=[{'person_id': h.seed['people'][0], **at}])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator')
    figure, answers, seen = page.locator('.fx-page [data-section=distribution]'), goals_answers(page), []
    page.on('request', lambda r: seen.append(r.url.removeprefix(live_server)) if GOAL.search(r.url) else None)

    def marked(route):
        response = route_fetch(route)
        body = marked_as_old(response.json())
        assert OLD in {person.get('actual') for person in body['people']}, body
        route.fulfill(response=response, json=body)
    try:
        opened_before(page, '#insights/fairness', 'insights')
        sections_drawn(page)
        page.route(GOAL, marked)
        early, held, asked = slow_fairness(page, also=seen[-1:])
        before, = filter(GOAL.search, early)
        goals, figures, waiting, later, let_go = [], [], [], [], []
        page.on('request', lambda r: later.append(r.url.removeprefix(live_server)[:150]) if '/api/' in r.url else None)
        if since != 'nothing':
            page.unroute(GOAL, marked)
            def hold(route, held):
                if held is goals and let_go:
                    return route.continue_()
                held.append(route)
                waiting.append(route)
            page.route(GOALS, lambda route: hold(route, goals))
            page.route(GOAL, lambda route: hold(route, figures))
            with page.expect_response(re.compile(r'/api/(me|catalogues)'), timeout=60000):
                if since == 'another rota':
                    published(h)
                else:
                    h.publish(h.shift(h.workspace('November rota', '2026-11-08', '2026-11-15'), start='2026-11-09T13:00:00+02:00',
                                      end='2026-11-09T16:00:00+02:00')['workspace'])
        if since == 'another rota':
            # Let the refresh draw first. The older build resumes while the visible page still needs its goals.
            wait_held(page, held, count=2)
            held.pop(1).continue_()
            wait_held(page, goals)
        page.unroute(PUBLICATIONS)
        for route in held:
            route.continue_()
        page.unroute(bundle_file('app.js'))
        expect_loaded(page, 'insights')
        if since == 'nothing':
            sections_drawn(page)
            page.wait_for_function(OLD_SHOWN, arg='.fx-page [data-section=distribution]')
            return
        for waits in (goals, figures):
            wait_until(page, lambda: waits, lambda: f"{'goals' if waits is goals else 'figure'} never asked for: {later}")
            reads_settled(page, waiting)
            phase = 'goals' if waits is goals else 'figure'
            expect(figure, f'Distribution while the {phase} request is held').to_have_attribute('aria-busy', 'true')
            assert not page.evaluate(OLD_SHOWN, '#main')
            if waits is goals:
                assert not figures, later
                if since == 'another rota':
                    assert len(goals) == 1, later
                let_go.extend(goals)
                for route in goals:
                    route.continue_()
        now, = {route.request.url.removeprefix(live_server) for route in figures}
        assert now == of_the_rota_followed(before, answers)
        assert (now == before) == (since == 'a later rota'), (before, now)  # so is a change to the same rota: it is published under a new id
        for route in figures:
            route.continue_()
        page.unroute(GOAL)
        page.unroute(GOALS)
        sections_drawn(page)
        expect(figure).to_contain_text('Staff 01')
        assert not page.evaluate(OLD_SHOWN, '#main')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('opened,kept', [('from another page', 'every figure'), ('anew', "the goal's figure")])
def test_an_answer_from_before_a_publication_that_comes_last_is_never_shown(browser, live_server, h, opened, kept):
    """The worst order: a figure is asked for, a rota is published, the page asks again and shows the new answer, and only
    then the first one arrives."""
    w = h.workspace('Later rota', '2026-10-18', '2026-10-25')
    at = {'start': '2026-10-20T13:00:00+02:00', 'end': '2026-10-20T16:00:00+02:00'}
    h.publish(h.shift(w, **at, people=[{'person_id': h.seed['people'][0], **at}])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator')
    held, answers, fresh = [], [], []
    wanted = re.compile(r'/api/fairness/') if kept == 'every figure' else GOAL

    def hold(route):
        if fresh:
            return route.continue_()
        response = route_fetch(route)
        body = marked_as_old(response.json())
        held.append(route)
        answers.append(lambda: route.fulfill(response=response, json=body))
    try:
        if opened == 'anew':
            opened_before(page, '#insights/fairness', 'insights')
            sections_drawn(page)
        page.route(wanted, hold)
        page.reload(wait_until='commit') if opened == 'anew' else page.evaluate("() => {location.hash = '#insights/fairness';}")
        wait_until(page, lambda: len(held) >= (4 if kept == 'every figure' else 1), lambda: str([r.request.url for r in held]))
        reads_settled(page, held)
        expect(page.locator('.fx-page [aria-busy=true]')).not_to_have_count(0)
        page.evaluate("""() => { const said = window.oldFigures = [], look = () => { const old = document.querySelector('#main').textContent.replaceAll(',', '').includes('4321');
            if (old !== (said.at(-1) ?? false)) said.push(old); requestAnimationFrame(look); }; look(); }""")
        with page.expect_response(re.compile(r'/api/(me|catalogues)'), timeout=60000):
            fresh.append(True)
            h.publish(h.shift(h.workspace('November rota', '2026-11-08', '2026-11-15'), start='2026-11-09T13:00:00+02:00',
                              end='2026-11-09T16:00:00+02:00')['workspace'])
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=PAGE_LOAD_MS)
        reads_settled(page, held)
        for answer in answers:
            with suppress(PlaywrightError):  # the page may have let go of it
                answer()
        reads_settled(page)
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        shown, now = page.evaluate('window.oldFigures'), page.evaluate(OLD_SHOWN, '#main')
        assert not shown and not now, (shown, now)
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true')
        expect(page.locator('.fx-page [data-section=distribution]')).to_contain_text('Staff 01')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_role_lost_before_the_first_page_drops_what_was_read_with_it(browser, live_server, h):
    published(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator')
    page = reader.page
    try:
        early, held, asked = slow_fairness(page)
        reader.lose('coordinator')
        expect(page.get_by_role('button', name=re.compile('^Account menu, .*Coordinator'))).to_have_count(0, timeout=RELOADED)
        assert page.evaluate(LEFT) == {}
        for route in held:
            route.continue_()
        page.unroute(PUBLICATIONS)
        page.unroute(bundle_file('app.js'))
        expect_loaded(page, 'insights')
        reads_settled(page)
        assert asked
    finally:
        page.unroute_all(behavior='ignoreErrors')
        reader.context.close()


def test_a_page_drawn_without_a_start_ends_the_early_reads(browser, live_server, h):
    context = new_context(browser)
    page = context.new_page()
    try:
        page.goto(live_server + '/#agent-consent?error=invalid')
        expect(page.locator('.login-form')).to_be_visible()
        reads_settled(page)
        assert page.evaluate('() => rotaEarly.replies.size') == 0
    finally:
        context.close()


def test_a_read_only_a_draft_has_is_never_asked_for_ahead(browser, live_server, h):
    """What changed in the department since a draft began is refused once the draft is submitted or published (409)."""
    draft = h.workspace('Early draft', '2026-10-04', '2026-10-11')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.evaluate('a => {location.hash = a;}', f"#schedule/week/2026-10-04?edit={draft['id']}")
        expect_loaded(page, 'schedule')
        with page.expect_response(re.compile('/baseline/refresh-preview$')):
            page.reload()
        expect_loaded(page, 'schedule')
        page.wait_for_function(KNOWN)
        reads = page.evaluate("() => JSON.parse(localStorage.getItem('rota.first-reads')).reads[location.hash]")
        assert any(draft['id'] in path for path in reads)
        assert not [path for path in reads if path.endswith('/baseline/refresh-preview')]
    finally:
        context.close()


@pytest.mark.parametrize('look', ['new', 'today'])
def test_the_schedule_opened_by_its_address_asks_for_its_days_beside_the_lists_and_is_drawn_once(browser, live_server, h, look):
    """A first start there, nothing remembered: the rota list and the days in view wait for no other read, and opening
    the page's view starts no second drawing, which would ask for the list again."""
    published(h)
    day = local_today() + timedelta(days=1)
    context, page = sign_in(browser, live_server, 'coordinator')
    lists, asked = [], []
    try:
        page.evaluate("() => localStorage.removeItem('rota.first-reads')")
        page.goto('about:blank')
        page.on('request', lambda r: asked.append(r.url.split('/api/')[-1]) if '/api/' in r.url else None)
        page.route(re.compile(r'/api/catalogues'), lambda route: lists.append(route))
        address = f'#schedule/week/{day.isoformat()}?look={look}'
        page.goto(live_server + '/' + address, wait_until='commit')
        count = lambda start: sum(url.startswith(start) for url in asked)
        wait_until(page, lambda: lists and count('schedule/sessions?') and count('workspaces?') and count('table-views?'), lambda: str(asked))
        for route in lists:
            route.continue_()
        page.unroute_all(behavior='ignoreErrors')
        expect_loaded(page, 'schedule')
        expect(page.locator('#schedule-view .pchip').first).to_be_visible()
        reads_settled(page)
        assert [count(start) for start in ('schedule/sessions?', 'workspaces?')] == [1, 1], asked
        reads = page.evaluate("() => JSON.parse(localStorage.getItem('rota.first-reads')).reads")[address]
        assert any('/api/schedule/sessions?' in path for path in reads), reads
    finally:
        context.close()


def test_a_default_year_view_keeps_the_controls_of_the_draft_its_address_names(browser, live_server, h):
    """Today's look: the draft was being read whole when the default view turned the page to its year."""
    draft = h.workspace('Year draft', '2026-10-04', '2026-10-11')
    view = h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'scope': 'personal', 'name': 'My year',
                                                          'definition': {'planner': {'mode': 'year'}}})['view']
    h.command('coordinator', 'table_view.set_default', {'table_key': 'planner', 'scope': 'personal', 'view_id': view['id']})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.goto('about:blank')
        page.goto(live_server + f"/#schedule/week/2026-10-04?edit={draft['id']}")
        expect_loaded(page, 'schedule')
        expect(page.locator('#schedule-view[data-view-key*="|year|"]')).to_have_count(1)
        expect(page.locator('.planner-bar').get_by_role('button', name='Auto-schedule')).to_be_visible()
    finally:
        context.close()


def test_a_goal_answer_arriving_during_the_publication_refresh_is_never_shown(browser, live_server, h):
    """Hold the refresh itself. The old page can still paint while its replacement waits for the lists."""
    w = h.workspace('Later rota', '2026-10-18', '2026-10-25')
    at = {'start': '2026-10-20T13:00:00+02:00', 'end': '2026-10-20T16:00:00+02:00'}
    h.publish(h.shift(w, **at, people=[{'person_id': h.seed['people'][0], **at}])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator')
    figures, refresh = [], []
    lists = re.compile(r'/api/(me$|catalogues|publications$)')

    def hold_first(route):
        figures.append(route.request.url)
        if len(figures) > 1:
            return route.continue_()
        response = route_fetch(route)
        body = marked_as_old(response.json())
        assert OLD in {person.get('actual') for person in body['people']}
        release.append(lambda: route.fulfill(response=response, json=body))

    release = []
    try:
        page.route(GOAL, hold_first)
        page.evaluate("() => {location.hash = '#insights/fairness';}")
        wait_until(page, lambda: release, 'No goal figure requested')
        page.route(lists, lambda route: refresh.append(route))
        h.publish(h.shift(h.workspace('November rota', '2026-11-08', '2026-11-15'), start='2026-11-09T13:00:00+02:00',
                          end='2026-11-09T16:00:00+02:00')['workspace'])
        wait_until(page, lambda: refresh, 'Publication refresh did not start')
        release[0]()
        reads_settled(page, refresh)
        assert not page.evaluate(OLD_SHOWN, '#main')
        for route in refresh:
            route.continue_()
        page.unroute(lists)
        sections_drawn(page)
        expect(page.locator('.fx-page [data-section=distribution]')).to_contain_text('Staff 01')
        assert not page.evaluate(OLD_SHOWN, '#main')
        assert len(figures) == 2 and figures[0] == figures[1]
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
