"""Issue views keep long line facts separate and reuse the common collection spacing."""
import re
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag, line, shot
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_database import UNCLIPPED, open_issues
from .test_browser_toolbar_layout import GEOMETRY
from .test_rule_catalogue_conflicts import tag_people

pytestmark = pytest.mark.browser

PERSON = 'Dr. Jules Xu'
RANK = 'Senior Department A Training Registrar'
CLINIC = 'Department A Specialist Continuity Clinic'


def issue_fixture(h):
    flag(h)
    catalogues = h.get('admin', '/api/catalogues')
    for kind, ident, label in [('people', h.seed['people'][0], PERSON),
                               ('categories', h.seed['category'], RANK),
                               ('services', h.seed['services'][0], CLINIC)]:
        record = next(x for x in catalogues[kind] if x['id'] == ident)
        value = {'display_name': label} if kind == 'people' else {'name': label, 'starts_on': record['starts_on']}
        h.configure(kind, value, record['id'], record['revision'])
    today = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue')['day'])
    numbers = {'min': {'value': 111, 'level': 'mandatory'}, 'max': {'value': 222, 'level': 'mandatory'},
               'target': {'value': 166, 'level': 'medium'}}
    where = {'conditions': [{'field': 'service_ids', 'values': h.seed['services']}]}
    lines = [line(numbers, who={'conditions': [{'field': field, 'values': values}]}, where=where,
                  ends_on=str(today + timedelta(days=11)))
             for field, values in [('person_ids', h.seed['people'][:2]), ('category_ids', [h.seed['category']])]]
    catalogue_rule(h, 'duties_per_week', lines)
    issues = h.get('coordinator', '/api/rules/catalogue')['attention']
    # Both views have real issue rows. Proposal acknowledgements can also add multi-line rows to Acknowledged.
    rank_issue = next(x for x in issues if x['kind'] == 'ending' and x['line_ids'] == [lines[1]['id']])
    h.command('coordinator', 'rule.acknowledge', {'fingerprints': [rank_issue['fingerprint']], 'note': 'Layout fixture'})


def view(page, label):
    page.locator('#main button.dt-saved').click()
    page.get_by_role('menuitemradio', name=re.compile('^' + re.escape(label) + r'\b')).first.click()


def assert_collection_spacing(page):
    geometry = page.evaluate(GEOMETRY, ['#main .dt-toolbar', '#main .rt-body'])
    assert abs(geometry['left']) <= 1 and abs(geometry['right']) <= 1, geometry
    assert 12 <= geometry['gap'] <= 16, geometry


def assert_line_facts_are_separate(page):
    result = page.locator('.rt-iline').evaluate_all(r'''lines => {
      const failures=[];
      let facts=0;
      for (const [index,line] of lines.entries()) {
        const cell=line.closest('.rt-issue-say').getBoundingClientRect();
        const slots=[...line.children].map(n=>n.getBoundingClientRect());
        if(slots.some((r,i)=>i&&r.left<slots[i-1].right-1))
          failures.push({line:index,reason:'the line number and its sentence no longer scan in separate columns'});
        const said=line.querySelector('.rs-text');
        if(said.scrollWidth>said.clientWidth+1&&getComputedStyle(said).display!=='inline')
          failures.push({line:index,text:said.textContent.trim(),reason:'the sentence is cut'});
        const nodes=[...line.querySelectorAll(':scope > .rt-n, .rs-text, .rt-ln-after .rc-level')]
          .map(n=>({text:n.textContent.trim(),r:n.getBoundingClientRect()})).filter(n=>n.r.width&&n.r.height);
        facts+=nodes.length;
        const walker=document.createTreeWalker(said,NodeFilter.SHOW_TEXT);
        let text;
        while(text=walker.nextNode())for(const token of text.textContent.matchAll(/\d+(?:\.\d+)?[!↰]*/g)){
          const range=document.createRange();range.setStart(text,token.index);range.setEnd(text,token.index+token[0].length);
          if(range.getClientRects().length>1)failures.push({line:index,text:token[0],reason:'split number'});
        }
        for (let i=0;i<nodes.length;i++) {
          const a=nodes[i];
          if(a.r.left<cell.left-1||a.r.right>cell.right+1||a.r.top<cell.top-1||a.r.bottom>cell.bottom+1)
            failures.push({line:index,text:a.text,reason:'outside its cell'});
          for(let j=i+1;j<nodes.length;j++) {
            const b=nodes[j];
            if(Math.min(a.r.right,b.r.right)-Math.max(a.r.left,b.r.left)>1 &&
               Math.min(a.r.bottom,b.r.bottom)-Math.max(a.r.top,b.r.top)>1)
              failures.push({line:index,a:a.text,b:b.text,reason:'facts overlap'});
          }
        }
      }
      return {lines:lines.length,facts,failures,viewport:innerWidth,scrollWidth:document.documentElement.scrollWidth};
    }''')
    assert result['lines'] > 0 and result['facts'] >= 4, result
    assert not result['failures'], result
    assert result['scrollWidth'] <= result['viewport'], result


# The anti-diagonal (Design Lead, 10 Nov 2026): the test below runs the diagonal, so together the two issue-view tests
# cover all four width x theme cases for both roles. Spacing and geometry only; no colour is read.
@pytest.mark.parametrize('width,scheme', [(1440, 'dark'), (390, 'light')])
@pytest.mark.parametrize('role', ['coordinator', 'auditor'])
def test_issue_facts_and_collection_spacing_in_both_issue_views(browser, live_server, h, width, scheme, role):
    issue_fixture(h)
    context, page = sign_in(browser, live_server, role, {'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'rules')
        view(page, 'All rules')
        assert_collection_spacing(page)
        for label in ['Needs attention', 'Acknowledged']:
            view(page, label)
            open_issues(page)
            assert_collection_spacing(page)
            assert_line_facts_are_separate(page)
            # A short issue list keeps its natural height rather than stretching its rows to fill the Rules pane.
            short = page.locator('.rt-scroll').evaluate('''e => ({view:e.clientHeight,total:e.scrollHeight,
                content:[...e.children].reduce((n, c) => n + c.getBoundingClientRect().height, 0)})''')
            if short['total'] <= short['view'] + 1:
                assert short['view'] <= short['content'] + 2, short
            expect(page.locator('.rt-iline').filter(has_text=PERSON if label == 'Needs attention' else RANK).first).to_be_visible()
            expect(page.locator('.rt-ilines').first).to_contain_text(CLINIC)
            said = page.locator('.rt-iline-say').first
            expect(said.locator('.rs-text')).to_contain_text('between 111 and 222 duties per week, aiming for 166')
            expect(said.locator('.rc-level')).to_have_text(['Mandatory', 'Mandatory', 'Advisory · medium'])
            if role == 'auditor' or label == 'Acknowledged':
                choices = page.locator('.rt-choice')
                expect(choices.filter(has_text=re.compile('acknowledge', re.I))).to_have_count(0)
                expect(choices.filter(has_text=re.compile('^Let it end$'))).to_have_count(1)
                if label == 'Acknowledged':
                    # A person line outranking a rank line is an ordered exception, never an overlap to acknowledge.
                    expect(choices.filter(has_text=re.compile('^Keep lines$'))).to_have_count(0)
            if role == 'auditor':
                expect(page.locator('.tf-acts button, .rt-best > button, .rt-fixes button, .rt-acked button')).to_have_count(0)
            shot(page, f'attention-layout-{role}-{label.replace(" ", "-").lower()}-{width}-{scheme}')
            # A short list of names is said in full, never behind a "+N".
            expect(page.locator('.rt-ilines .pill-more')).to_have_count(0)
            if role == 'coordinator' and label == 'Needs attention':
                action = page.get_by_role('button', name='Let it end · acknowledge…', exact=True).first
                expect(action).to_have_text('Let it end · acknowledge…')
                expect(page.locator('.tf').get_by_role('button', name='Apply', exact=True)).to_have_count(0)
                action.click()
                confirmation = page.get_by_role('dialog', name='Acknowledge 1 issue', exact=True)
                expect(confirmation).to_be_visible()
                expect(confirmation).to_contain_text('The rules and rota checks do not change.')
                confirmation.get_by_role('button', name='Cancel', exact=True).click()
                expect(confirmation).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
@pytest.mark.parametrize('role', ['coordinator', 'auditor'])
def test_groups_open_one_by_one_and_stay_open_and_only_an_editor_gets_actions(browser, live_server, h, width, scheme, role):
    """To fix: what asks the same is one row with a picture. A group opens in place by keyboard, stays open through the
    Acknowledged view and back, and its issues say every line in full. Reading changes nothing."""
    issue_fixture(h)
    before = h.get('auditor', '/api/rules/catalogue')
    context, page = sign_in(browser, live_server, role, {'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'rules')
        view(page, 'Needs attention')
        groups = page.locator('#main .tf-group')
        expect(groups.first).to_be_visible()
        # Every section is named and counts its issues, and nothing is said as a table any more.
        shown = page.locator('#main .tf-section').evaluate_all("""ss => ss.map(s => [
            s.querySelector('h3 > span').textContent, String([...s.querySelectorAll('.tf-group')].length)])""")
        assert shown and all(int(issues) >= int(rows) > 0 for issues, rows in shown), shown
        expect(page.locator('#main .rt-body table')).to_have_count(0)
        ending = groups.filter(has=page.locator('.tf-what > strong', has_text='Ending soon'))
        expect(ending).to_have_count(1)
        more = ending.locator('.tf-more')
        if more.get_attribute('aria-expanded') == 'true':
            more.click()
        expect(ending.locator('.rt-issue')).to_have_count(0)
        more.focus()
        page.keyboard.press('Enter')
        expect(more).to_be_focused()
        expect(more).to_have_attribute('aria-expanded', 'true')
        expect(page.locator('#' + more.get_attribute('aria-controls'))).to_be_visible()
        # Each line's sentence names its whole scope: no name is behind a "+N".
        expect(ending.locator('.rt-iline .rs-text').filter(has_text=PERSON).filter(has_text=CLINIC).first).to_be_visible()
        expect(page.locator('.rt-ilines .pill-more')).to_have_count(0)
        assert_line_facts_are_separate(page)
        expect(page.locator('#main .rt-body input[type=checkbox]')).to_have_count(0)
        if role == 'auditor':
            expect(page.locator('.tf-acts button, .rt-rec button')).to_have_count(0)
        else:
            expect(ending.locator('.rt-rec button').first).to_be_visible()
        shot(page, f'attention-groups-{role}-{width}-{scheme}')
        view(page, 'Acknowledged')
        expect(groups.first).to_be_visible()
        view(page, 'Needs attention')
        expect(more).to_have_attribute('aria-expanded', 'true')
        assert h.get('auditor', '/api/rules/catalogue') == before
    finally:
        context.close()


def test_needs_attention_fits_actions_without_sideways_scroll_at_1024_and_docked_1440(browser, live_server, h):
    """Mid-width panes (1024 laptop and 1440 with a docked panel) keep every action unclipped with zero sideways scroll,
    and whole sentences (issue 1924)."""
    issue_fixture(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1024, 'height': 900})
    try:
        navigate(page, 'rules')
        view(page, 'Needs attention')
        open_issues(page)

        def assert_mid_width_fit():
            scroll = page.locator('#main .rt-scroll')
            assert scroll.evaluate('e => e.scrollWidth <= e.clientWidth + 1'), scroll.evaluate('e => [e.scrollWidth, e.clientWidth]')
            assert_line_facts_are_separate(page)
            actions = page.locator('.tf-acts button, .rt-issue .rt-recommended-action, .rt-issue .rt-fixes button')
            for found in [actions.evaluate_all(UNCLIPPED), page.locator('.rt-issue .rt-what-text').evaluate_all(UNCLIPPED)]:
                assert len(found) >= 1, found
                assert not [x for x in found if x['clipped'] or x['outside'] or x['covered']], found
            # An issue's lines read as whole sentences: nothing in them is cut or ellipsised.
            said = page.locator('.rt-iline .rs-text').evaluate_all(UNCLIPPED)
            assert said and not [x for x in said if x['clipped'] or x['outside'] or x['covered']], said

        assert_mid_width_fit()
        shot(page, 'attention-layout-1024-light')
        # Between a laptop and a wide screen the row is not stacked: its columns are at their tightest there.
        for width in (1180, 1280, 1366):
            page.set_viewport_size({'width': width, 'height': 900})
            assert_mid_width_fit()

        # Docked panel at 1440 narrows the Rules pane into the mid-width range: container-based stacking keeps all actions visible.
        page.set_viewport_size({'width': 1440, 'height': 900})
        page.get_by_role('button', name=re.compile('^More rule actions')).click()
        page.get_by_role('menu', name='More rule actions', exact=True).get_by_role('menuitem', name=re.compile('^Exceptions')).click()
        dock = page.locator('.dock-panel')
        expect(dock).to_be_visible()
        # Narrow the docked panel to its minimum (360 px) so the main pane lands in the 721-1080 px mid-width band.
        grip = dock.get_by_role('separator', name='Resize panel', exact=True)
        expect(grip).to_be_visible()
        grip.focus()
        page.keyboard.press('Home')
        pane_width = page.locator('#main .rt-scroll').evaluate('e => e.clientWidth')
        assert 720 < pane_width <= 1080, pane_width
        assert_mid_width_fit()
        shot(page, 'attention-layout-1440-docked-light')
    finally:
        context.close()


def test_two_lines_side_by_side_and_the_numbers_of_a_safety_line_stay_readable(browser, live_server, h):
    """Short numbers left the lines no width of their own, and a fixed strength left the number none."""
    flag(h, legacy=False)
    who = lambda field, value: {'conditions': [{'field': field, 'values': [value]}]}  # noqa: E731
    week = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
    tag = tag_people(h, 'exceptional_trainee', [h.seed['people'][0]])
    v2_rule(h, 'workload_limit', [line({'max': {'value': 6, 'level': 'mandatory'}}, **week),  # replaced for everyone: the longest sentence
                                  line({'max': {'value': 4, 'level': 'mandatory'}}, who=who('category_ids', h.seed['category']), **week),
                                  line({'max': {'value': 5, 'level': 'mandatory'}}, who=who('person_ids', tag), **week)])
    staffing = v2_rule(h, 'people_per_session', [line({'min': {'value': 3, 'level': 'mandatory'}}, where=who('service_ids', h.seed['services'][0]))])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'rules')
        view(page, 'Needs attention')
        open_issues(page)
        cards = page.locator('.rt-ilines-side .rt-iline-card')
        expect(cards).to_have_count(2)
        assert_line_facts_are_separate(page)
        assert min(cards.evaluate_all('nodes => nodes.map(n => n.getBoundingClientRect().width)')) >= 160
        expect(page.locator('.tf')).to_contain_text('applies to no one today')
        # The sentence wraps, so the actions stay in view beside it.
        assert page.locator('.rt-scroll').evaluate('pane => pane.scrollWidth <= pane.clientWidth + 1')
        keep = page.locator('.rt-issue').first.get_by_role('button', name='Keep', exact=False).first
        keep.scroll_into_view_if_needed()
        expect(keep).to_be_in_viewport(ratio=1)
        navigate(page, 'rules/people_per_session/' + staffing['definition']['rule']['lines'][0]['id'])
        minimum = page.locator('.rc-line-panel').get_by_label('Minimum', exact=True)
        expect(minimum).to_have_value('3')
        boxes = page.locator('.rc-lp-numbers').evaluate("""box => [...box.querySelectorAll('.rc-lp-num')].map(cell => {
            const of = node => node.getBoundingClientRect(), field = cell.querySelector('input[type=number]');
            return {room: field ? of(field).width : null, over: [...cell.querySelectorAll('*')].some(n => of(n).right > of(cell).right + 1)};})""")
        assert [one for one in boxes if one['over'] or one['room'] is not None and one['room'] < 80] == [], boxes
    finally:
        context.close()
