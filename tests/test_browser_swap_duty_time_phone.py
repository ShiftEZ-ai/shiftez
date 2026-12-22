"""On a phone, swap duty pickers show the chosen duty's full date and time without opening the list.

Checks both swap forms ("Swap a duty" and "Offer a duty in return") across 320, 360 and 390 px widths,
light and dark themes, long clinic names and enlarged text, plus desktop parity (single-line select)
and zero sideways scroll."""
import os
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_requests import day, new_request, no_horizontal_scroll

pytestmark = pytest.mark.browser

LONG_CLINIC = 'North Regional Specialist Outpatient Consulting Suite'
DUTY_NAME = 'Clinical review session'

# Verifies that the visible rendering of a select's chosen value displays `must_show` (every required substring,
# e.g. date, start time, end time) without clipping, keeps a >= 44px touch target on phones, and preserves the full
# option text on the native <select> for assistive technology.
VISIBLE_VALUE_CHECK = """([id, mustShow, isPhone]) => {
  const select = document.getElementById(id);
  if (!select) return {ok: false, reason: 'missing select'};
  const opt = select.selectedOptions?.[0] ?? select.options?.[select.selectedIndex] ?? null;
  const fullText = opt?.textContent || '';
  for (const part of mustShow) {
    if (!fullText.includes(part)) return {ok: false, reason: `option text missing ${part}: ${fullText}`};
  }
  const selectRect = select.getBoundingClientRect();
  if (isPhone && (selectRect.width < 44 || selectRect.height < 44)) {
    return {ok: false, reason: `touch target too small: ${selectRect.width}x${selectRect.height}`};
  }
  const box = select.closest('.select-box');
  const display = box?.querySelector('.select-value');
  const displayShown = !!display && display.getClientRects().length > 0 && getComputedStyle(display).display !== 'none';
  if (!isPhone) {
    if (displayShown) return {ok: false, reason: 'desktop should keep native single-line select'};
    return {ok: true, fullText, wrapped: false};
  }
  if (displayShown) {
    const shownText = display.textContent || '';
    for (const part of mustShow) {
      if (!shownText.includes(part)) return {ok: false, reason: `display missing ${part}: ${shownText}`};
    }
    const cs = getComputedStyle(display);
    if (cs.whiteSpace === 'nowrap' || cs.textOverflow === 'ellipsis') {
      return {ok: false, reason: `display is single-line/ellipsized: whiteSpace=${cs.whiteSpace} textOverflow=${cs.textOverflow}`};
    }
    if (display.scrollWidth > display.clientWidth + 1 || display.scrollHeight > display.clientHeight + 1) {
      return {ok: false, reason: `display overflows: scroll ${display.scrollWidth}x${display.scrollHeight} > client ${display.clientWidth}x${display.clientHeight}`};
    }
    const dRect = display.getBoundingClientRect();
    if (dRect.right > window.innerWidth + 1) {
      return {ok: false, reason: `display extends past viewport: ${dRect.right} > ${window.innerWidth}`};
    }
    return {ok: true, fullText, shownText, wrapped: true, height: Math.round(dRect.height)};
  }
  // Fallback when no wrapping display is present: measure whether the native single-line <select> clips the required parts.
  const cs = getComputedStyle(select);
  const ruler = document.createElement('canvas').getContext('2d');
  ruler.font = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
  const available = select.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight) - (cs.appearance === 'none' ? 0 : 24);
  const lastEnd = Math.max(...mustShow.map(part => fullText.indexOf(part) + part.length));
  const prefix = fullText.slice(0, lastEnd);
  const needed = ruler.measureText(prefix).width;
  if (needed > available) {
    return {ok: false, reason: `native select clips "${prefix}" (needs ${Math.round(needed)}px, has ${Math.round(available)}px)`};
  }
  return {ok: true, fullText, wrapped: false};
}"""


def _seed_long_clinic_swap(h):
    colleague = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague)
    with transaction(h.app.state.engine, write=True) as db:
        atype = db.get(m.AssignmentType, h.seed['type'])
        atype.name = DUTY_NAME
        loc = db.get(m.Location, h.seed['locations'][0])
        loc.name = LONG_CLINIC
    w = h.workspace('Phone swap time rota', day(), day(7))
    w = h.shift(w, f'{day()}T08:00:00+02:00', f'{day()}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    w = h.shift(w, f'{day(1)}T13:00:00+02:00', f'{day(1)}T17:00:00+02:00', people=[colleague])['workspace']
    h.publish(w)
    return colleague


def _expected_date(offset=0):
    from datetime import date
    d = date.fromisoformat(day(offset))
    return f'{d.day} {d.strftime("%b %Y")}'


@pytest.mark.parametrize('width,height,scheme', [
    (390, 844, 'light'),
    (390, 844, 'dark'),
    (360, 800, 'light'),
    (320, 568, 'light'),
    (320, 568, 'dark'),
])
def test_swap_forms_show_full_duty_date_and_time_on_phones(browser, live_server, h, width, height, scheme):
    colleague = _seed_long_clinic_swap(h)
    shot_dir = os.environ.get('SWAP_SHOT_DIR')
    viewport = {'width': width, 'height': height}

    context, page = sign_in(browser, live_server, 'staff', viewport, color_scheme=scheme)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        expect(duty).to_be_visible()
        duty_id = duty.get_attribute('id')
        if shot_dir:
            page.screenshot(path=f'{shot_dir}/offer-{width}-{scheme}.png')
        result = page.evaluate(VISIBLE_VALUE_CHECK, [duty_id, [_expected_date(0), '08:00', '12:00'], True])
        assert result['ok'], f'{width}px {scheme} offer form: {result}'
        no_horizontal_scroll(page)

        # Enlarged text (125% root font-size) still shows the full date and time without sideways scroll.
        if width == 390 and scheme == 'light':
            page.evaluate("document.documentElement.style.fontSize = '125%'")
            if shot_dir:
                page.screenshot(path=f'{shot_dir}/offer-{width}-{scheme}-large-text.png')
            large_result = page.evaluate(VISIBLE_VALUE_CHECK, [duty_id, [_expected_date(0), '08:00', '12:00'], True])
            assert large_result['ok'], f'390px large text offer form: {large_result}'
            no_horizontal_scroll(page)
            page.evaluate("document.documentElement.style.fontSize = ''")

        # Send the offer so the colleague can open "Offer a duty in return".
        dialog.get_by_label('Swap with', exact=True).select_option(colleague)
        dialog.get_by_role('button', name='Send offer', exact=True).click()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()

    context, page = sign_in(browser, live_server, 'staff_two', viewport, color_scheme=scheme)
    try:
        navigate(page, 'requests')
        page.locator('#main').get_by_role('button', name=re.compile(r'^Offer a duty in return:')).click()
        dialog = page.get_by_role('dialog', name='Offer a duty in return')
        ret_duty = dialog.get_by_label('Your duty in return', exact=True)
        expect(ret_duty).to_be_visible()
        ret_id = ret_duty.get_attribute('id')
        if shot_dir:
            page.screenshot(path=f'{shot_dir}/return-{width}-{scheme}.png')
        result = page.evaluate(VISIBLE_VALUE_CHECK, [ret_id, [_expected_date(1), '13:00', '17:00'], True])
        assert result['ok'], f'{width}px {scheme} return form: {result}'
        no_horizontal_scroll(page)
    finally:
        context.close()


def test_swap_form_keeps_single_line_select_on_desktop(browser, live_server, h):
    _seed_long_clinic_swap(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        expect(duty).to_be_visible()
        result = page.evaluate(VISIBLE_VALUE_CHECK, [duty.get_attribute('id'), [_expected_date(0), '08:00', '12:00'], False])
        assert result['ok'], f'desktop offer form: {result}'
    finally:
        context.close()
