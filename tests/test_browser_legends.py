"""Every legend is the shared key (legend() in dom.ts) and lists only what the view draws now: colours from the active
"Colour by", marks such as TL = Team lead, codes when names are hidden; it follows filters and layouts and hides when empty."""
import re
import pytest
from playwright.sync_api import expect
from .test_browser import browser, live_server, sign_in, navigate, pick_calendar_layout, pick_view, toolbar, close_popover, planner_filter, filter_pick, show_names, view_settings  # noqa: F401
from .legend_guard import assert_legend_matches, legend_entries
from .test_governed_leadership import activate, proposal, line
from .test_browser_fairness_dashboard import published_month, october, section

from .test_browser import DRAFT_CHIP, draft_chip  # noqa: F401
pytestmark = pytest.mark.browser
DESKTOP, PHONE = None, {'width': 390, 'height': 844}


def two_duties(h, name='Legend rota'):
    """Clinical review (Alex) on Sunday and a led Night cover (Jordan as team lead) on Monday."""
    a, b, _ = h.seed['people']
    night = h.configure('assignment_types', {'name': 'Night cover', 'starts_on': '2020-01-01', 'definition': {
        'colour': 'violet', 'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']
    activate(h, proposal(h, [line(night, [b])]))
    h.configure('assignment_types', {'name': 'Unused duty', 'starts_on': '2020-01-01', 'definition': {'colour': 'amber'}})
    w = h.shift(h.workspace(name), people=[a])['workspace']
    start, end = '2026-10-05T20:00:00+02:00', '2026-10-06T06:00:00+02:00'
    return h.shift(w, start, end, typ=night, people=[{'person_id': b, 'start': start, 'end': end, 'team_lead': True}])['workspace']


LEGEND = '#main .view-legend'


def key(page):
    return page.locator(LEGEND).filter(visible=True)


def rows_name_their_colours(page, *names, kind='t'):
    """Each duty's (or service's, `kind` s) name stands on the page in its own colour, so the key counts it as said there
    and does not list it."""
    expect(page.locator(LEGEND)).to_have_attribute('data-lg-said', re.compile(r'(\S*:(?:c:)?%s:.*){%d}' % (kind, len(names))))
    for name in names:
        expect(page.locator('#schedule-view').get_by_text(name).filter(visible=True).first).to_be_visible()
        expect(page.locator(LEGEND)).not_to_contain_text(name)


def colour_by(page, label):
    view_settings(page.locator('.planner-toolbar'), 'Colour by').get_by_role('radiogroup', name='Colour by', exact=True).get_by_role(
        'radio', name=label, exact=True).click()
    close_popover(page)


def duty_filter(page, label):
    filter_pick(planner_filter(page), 'Duty type', *([] if label == 'Any' else [label]), only=True)
    close_popover(page)


@pytest.mark.parametrize('viewport,scheme', [(DESKTOP, 'light'), (PHONE, 'dark')], ids=['desktop-light', 'phone-dark'])
def test_planner_legend_follows_filters_colour_by_names_and_layouts(browser, live_server, h, viewport, scheme):
    two_duties(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport)
    page.emulate_media(color_scheme=scheme)
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page, 'planner')
        if viewport:  # phones open the day list: each duty is named in its colour
            rows_name_their_colours(page, 'Clinical review session', 'Night cover')
            pick_calendar_layout(page, 'Grid')
        legend = key(page)
        expect(legend).to_have_count(1)
        with legend_entries(page, LEGEND) as entries:
            expect(entries.filter(has_text='Team lead')).to_have_count(1)
            expect(entries.locator('abbr.wk-tag.lead')).to_have_text('TL')  # the same tag as on the chip
            for text in ('Unused duty', 'Overtime', 'Trainee', 'Breaks a rule'):
                expect(entries.filter(has_text=text)).to_have_count(0)
        rows_name_their_colours(page, 'Clinical review session', 'Night cover')
        expect(page.locator('.wk-grid .pchip abbr.wk-tag.lead')).to_have_text('TL')
        # Filter to one duty type: its row names its colour and no team lead is drawn, so no key is left. Each day says
        # that its numbers are filtered.
        duty_filter(page, 'Clinical review session')
        expect(legend).to_have_count(0)
        rows_name_their_colours(page, 'Clinical review session')
        expect(page.locator('.wk-grid .wk-head').get_by_role('columnheader', name=re.compile('filtered'))).not_to_have_count(0)
        # Weekend columns remain drawn even when no duty matches the filter; a weekend's shading says itself (its column
        # is headed Sat or Sun), so nothing is left for the key and it takes no room.
        duty_filter(page, 'Unused duty')
        expect(page.locator('.wk-grid .pchip')).to_have_count(0)
        expect(legend).to_have_count(0)
        assert 'weekend' in page.locator(LEGEND).get_attribute('data-lg-said')
        weekend_rgb, weekday_rgb = page.evaluate("""() => {
            const parse = n => (getComputedStyle(n).backgroundColor.match(/\\d+/g) || []).slice(0, 3).map(Number);
            return [
                parse(document.querySelector('.wk-grid .wk-day.weekend:not(.today):not(.sd-ctx)')),
                parse(document.querySelector('.wk-grid .wk-day:not(.weekend):not(.today):not(.sd-ctx)')),
            ];
        }""")
        assert max(abs(a - b) for a, b in zip(weekend_rgb, weekday_rgb)) >= 15, (scheme, weekend_rgb, weekday_rgb)
        expect(view_settings(page.locator('.planner-toolbar'))).to_be_visible()
        close_popover(page)
        duty_filter(page, 'Any')
        with legend_entries(page, LEGEND) as entries:
            expect(entries.filter(has_text='Team lead')).to_have_count(1)
        # Colour by service, then rank: the key follows the drawn hue even when a group names it too.
        colour_by(page, 'Service')
        rows_name_their_colours(page, 'Continuity clinic', kind='s')
        expect(key(page)).not_to_contain_text('Clinical review session')
        colour_by(page, 'Rank')
        with legend_entries(page, LEGEND) as entries:
            expect(entries.filter(has_text='Demo practitioners')).to_have_count(1)
        # Colour by time of day (the department's defaults): 08:00 is Morning and 20:00 Evening; only drawn times are keyed.
        colour_by(page, 'Time of day')
        with legend_entries(page, LEGEND) as entries:
            for text in ('Morning from 06:00', 'Evening from 17:00'):
                expect(entries.filter(has_text=text)).to_have_count(1)
            for text in ('Afternoon from', 'Night from', 'Clinical review session'):
                expect(entries.filter(has_text=text)).to_have_count(0)
        colour_by(page, 'Duty type')
        # Codes recover full names on hover/focus/open, without a person dictionary in the key.
        with legend_entries(page, LEGEND) as entries:
            expect(entries.filter(has_text='Staff 01(test)')).to_have_count(0)
        show_names(page, 'code')
        with legend_entries(page, LEGEND) as entries:
            expect(entries.locator('.code-chip')).to_have_count(0)
            for text in ('Staff 01(test)', 'Staff 02(test)'):
                expect(entries.filter(has_text=text)).to_have_count(0)
        chip = page.locator(f'.wk-grid {draft_chip(h.seed["people"][0])}')
        chip.hover()
        expect(page.get_by_role('tooltip')).to_contain_text('Staff 01(test)')
        page.mouse.move(-1, -1)
        chip.focus()
        expect(page.get_by_role('tooltip')).to_contain_text('Staff 01(test)')
        chip.click()
        expect(page.locator('.wk-panel')).to_contain_text('Staff 01(test)')
        page.keyboard.press('Escape')
        with legend_entries(page, LEGEND) as entries:
            expect(entries.filter(has_text='Staff 03(test)')).to_have_count(0)
        show_names(page, 'full')
        with legend_entries(page, LEGEND) as entries:
            expect(entries.locator('.code-chip')).to_have_count(0)
        # People: duty codes with their names; Coverage: the cell states drawn.
        pick_view(page, 'People')
        with legend_entries(page, LEGEND) as entries:
            expect(entries.filter(has_text='Night cover')).to_have_count(1)
            expect(entries.locator('.pg-chip').filter(has_text='NC')).to_have_count(1)
            expect(entries.filter(has_text='Unused duty')).to_have_count(0)
        # By time of day each chip also carries its time's code, so colour is not the only cue.
        colour_by(page, 'Time of day')
        codes = page.locator('.people-grid .pg-chip > .tod-code')
        expect(codes).to_have_count(2)
        assert sorted(codes.all_inner_texts()) == ['E', 'M']
        colour_by(page, 'Duty type')
        expect(page.locator('.people-grid .tod-code')).to_have_count(0)
        pick_view(page, 'Coverage')
        rows_name_their_colours(page, 'Clinical review session', 'Night cover')
        expect(page.locator(LEGEND)).to_have_attribute('data-lg-said', re.compile(r':none\b'))  # an empty cell is no session
        duty_filter(page, 'Night cover')
        rows_name_their_colours(page, 'Night cover')
        expect(page.locator('#schedule-view')).not_to_contain_text('Clinical review session')
        assert not errors
    finally:
        context.close()


def test_empty_planner_has_no_legend(browser, live_server, h):
    h.workspace('Nothing yet')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        expect(page.locator('.wk-grid')).to_be_visible()
        # An empty grid draws only its weekend columns, which say themselves: no key.
        expect(page.locator(LEGEND)).to_have_attribute('data-lg-said', re.compile('weekend'))
        expect(key(page)).to_have_count(0)
        expect(view_settings(page.locator('.planner-toolbar'))).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('viewport,scheme', [(DESKTOP, 'dark'), (PHONE, 'light')], ids=['desktop-dark', 'phone-light'])
def test_published_rota_and_team_calendar_keys_name_the_team_lead(browser, live_server, h, viewport, scheme):
    h.publish(two_duties(h, 'Published legend'))
    context, page = sign_in(browser, live_server, 'coordinator', viewport)
    page.emulate_media(color_scheme=scheme)
    try:
        # Published sessions on the schedule (no draft): the week's key.
        navigate(page, 'schedule/week/2026-10-04?edit=none')
        if viewport:
            rows_name_their_colours(page, 'Clinical review session', 'Night cover')
            pick_calendar_layout(page, 'Grid')
        expect(key(page)).to_contain_text('Team lead')
        expect(key(page).locator('abbr.wk-tag.lead')).to_have_text('TL')
        rows_name_their_colours(page, 'Clinical review session', 'Night cover')
        show_names(page, 'code')
        chip = page.locator('.wk-grid button.pchip').filter(has=page.locator('.pchip-name')).filter(
            has_text=re.compile(r'.')).and_(page.get_by_role('button', name=re.compile(r'^Staff 01\(test\),')))
        # Move off the dismissed settings popover before entering the chip.
        page.mouse.move(0, 0)
        chip.hover()
        expect(page.get_by_role('tooltip')).to_contain_text('Staff 01(test)')
        page.mouse.move(-1, -1)
        chip.focus()
        expect(page.get_by_role('tooltip')).to_contain_text('Staff 01(test)')
        chip.click()
        expect(page.locator('.dock-panel')).to_contain_text('Staff 01(test)')
        expect(page.locator('.dock-panel').get_by_role('button', name='Edit session', exact=True)).to_have_count(0)
        page.keyboard.press('Escape')
        # The team calendar is the People view: its key names the duty codes drawn, not unused types.
        navigate(page, 'schedule/people/2026-10-05?edit=none')
        legend = key(page)
        expect(legend).to_contain_text('Night cover')
        expect(legend).to_contain_text('Clinical review session')
        expect(legend).not_to_contain_text('Unused duty')
    finally:
        context.close()


def test_fairness_keys_list_only_drawn_marks(browser, live_server, h):
    published_month(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page,'insights/fairness')
        october(page)
        score = section(page, 'score')
        expect(score.locator('.view-legend li')).to_have_count(score.locator('.fx-point').evaluate_all(
            "ps => new Set(ps.map(p => p.getAttribute('class'))).size"))
        dist = section(page, 'distribution')
        expect(dist.locator('.view-legend')).to_contain_text('Expected share')
        exposure = section(page, 'exposure')
        legend = exposure.locator('.view-legend')
        expect(legend).to_contain_text('Same person')
        expect(legend).to_contain_text(re.compile(r'\d+(–\d+)? sessions? together'))
        levels = exposure.locator('td[class^=heat-]:not(.heat-0)').evaluate_all("ts => new Set(ts.map(t => t.className)).size")
        expect(legend.locator('.lg-swatch')).to_have_count(levels)
    finally:
        context.close()


def test_score_trend_never_draws_a_score_in_the_running_blue(browser, live_server, h):
    """One status palette (audit I-25): blue means "running", so a score of 60–84 is plain (the score pill and the
    trend's point and key), and each drawn point is the colour its key says."""
    published_month(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'insights/fairness')
        october(page)
        score = section(page, 'score')
        expect(score.locator('.fx-point').first).to_be_attached()
        colours = score.evaluate("""async s => {
          const {scoreTone, scorePill} = await window.importBundle('score.js');
          const probe = document.createElement('i'); probe.style.setProperty('color', 'var(--info)'); s.append(probe);
          const blue = getComputedStyle(probe).color; probe.remove();
          const mid = {score: 72, uncapped_score: 72, publishable: true};
          const pill = scorePill('i25', mid, () => '', () => {}); s.append(pill);
          const pillColours = [getComputedStyle(pill).color, getComputedStyle(pill).backgroundColor]; pill.remove();
          const point = document.createElementNS('http://www.w3.org/2000/svg', 'circle'); point.setAttribute('class', 'fx-point ' + scoreTone(mid));
          s.querySelector('svg.fx-trend').append(point); const pointFill = getComputedStyle(point).fill; point.remove();
          const tone = n => [...n.classList].find(c => ['ok','warn','err','info','neutral'].includes(c)) || 'ok';
          const dots = Object.fromEntries([...s.querySelectorAll('.view-legend .lg-dot')].map(d => [tone(d), getComputedStyle(d).backgroundColor]));
          return {blue, midTone: scoreTone(mid), pillColours, pointFill,
                  points: [...s.querySelectorAll('.fx-point')].map(p => ({tone: tone(p), fill: getComputedStyle(p).fill, dot: dots[tone(p)]}))};
        }""")
        assert colours['midTone'] == 'neutral', colours
        assert colours['blue'] not in colours['pillColours'] and colours['pointFill'] != colours['blue'], colours
        for p in colours['points']:
            assert p['tone'] != 'info' and p['fill'] != colours['blue'], p
            assert p['fill'] == p['dot'], p  # the key shows the same colour as the point
    finally:
        context.close()


def test_a_day_says_how_full_it_is_without_a_key(browser, live_server, h):
    """S-36: a day's fullness is a tick or a few words ("1 open"), never a bare "3/4" that a key must explain; the count
    of places is its name and tip. With no number of places to fill, it says "1 session", never a bare "1"."""
    w = two_duties(h)
    free = h.configure('assignment_types', {'name': 'No places set', 'starts_on': '2020-01-01', 'definition': {
        'colour': 'amber', 'requirements': [{'minimum': 0, 'maximum': 2}]}})['record']['id']
    w = h.shift(w, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', typ=free, people=[])['workspace']
    h.shift(w, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner')
        assert_legend_matches(page, '#schedule-view')
        head = page.locator('.wk-grid .wk-head')
        gap = head.get_by_role('img', name=re.compile(r'1 open place'))
        expect(gap).to_have_count(1)
        expect(gap).to_have_text('1 open')
        expect(head).not_to_contain_text(re.compile(r'\d+/\d+'))
        expect(head.get_by_role('img', name='1 session', exact=True)).to_have_text('1 session')
        expect(key(page)).not_to_contain_text('Day numbers')
    finally:
        context.close()
