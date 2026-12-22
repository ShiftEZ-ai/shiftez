"""On a phone, swap duty selects lead with date and time so the chosen duty's date, start and end time stay visible
without opening the list (falling back to a full-duty hint line if the date and time still exceed a 320 px or
overnight single line).

Checks both swap forms ("Swap a duty" and "Offer a duty in return") across 320, 360 and 390 px widths,
light and dark themes, long clinic names, overnight duties, clinic-name search, desktop parity and zero sideways scroll."""
import os
import re
from datetime import date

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

# Verifies that every required part (date, start time, end time) of the chosen duty is visible without opening the
# list — either directly inside the single-line <select> (measured with canvas font metrics) or on the field's visible
# `.hint` fallback line when the single line is too narrow (e.g. overnight span at 320 px).
VISIBLE_DUTY_CHECK = """([id, mustShow, isPhone]) => {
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
  const cs = getComputedStyle(select);
  const ruler = document.createElement('canvas').getContext('2d');
  ruler.font = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
  const available = select.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight) - (cs.appearance === 'none' ? 0 : 24);
  const lastEnd = Math.max(...mustShow.map(part => fullText.indexOf(part) + part.length));
  const prefix = fullText.slice(0, lastEnd);
  const fitsInSelect = ruler.measureText(prefix).width <= available;

  const hint = select.closest('.field')?.querySelector('.hint:not([hidden])');
  const hintShown = !!hint && hint.getClientRects().length > 0 && getComputedStyle(hint).display !== 'none';
  if (fitsInSelect) {
    return {ok: true, via: 'select', fullText, hintShown};
  }
  if (hintShown) {
    const hintText = hint.textContent || '';
    for (const part of mustShow) {
      if (!hintText.includes(part)) return {ok: false, reason: `hint missing ${part}: ${hintText}`};
    }
    if (hint.scrollWidth > hint.clientWidth + 1) {
      return {ok: false, reason: `hint overflows horizontally: ${hint.scrollWidth} > ${hint.clientWidth}`};
    }
    const hRect = hint.getBoundingClientRect();
    if (hRect.right > window.innerWidth + 1) {
      return {ok: false, reason: `hint extends past viewport: ${hRect.right} > ${window.innerWidth}`};
    }
    return {ok: true, via: 'hint', fullText, hintText};
  }
  return {ok: false, reason: `select clips "${prefix}" (needs ${Math.round(ruler.measureText(prefix).width)}px, has ${Math.round(available)}px) and no full-duty hint is shown`};
}"""


def _seed_long_clinic_swap(h, *, overnight=False):
    colleague = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague)
    with transaction(h.app.state.engine, write=True) as db:
        atype = db.get(m.AssignmentType, h.seed['type'])
        atype.name = DUTY_NAME
        loc = db.get(m.Location, h.seed['locations'][0])
        loc.name = LONG_CLINIC
    w = h.workspace('Phone swap time rota', day(), day(7))
    if overnight:
        w = h.shift(w, f'{day()}T20:00:00+02:00', f'{day(1)}T08:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    else:
        w = h.shift(w, f'{day()}T08:00:00+02:00', f'{day()}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    w = h.shift(w, f'{day(2)}T13:00:00+02:00', f'{day(2)}T17:00:00+02:00', people=[colleague])['workspace']
    h.publish(w)
    return colleague


def _expected_date(offset=0):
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
        result = page.evaluate(VISIBLE_DUTY_CHECK, [duty_id, [_expected_date(0), '08:00', '12:00'], True])
        assert result['ok'], f'{width}px {scheme} offer form: {result}'
        assert result['via'] == 'select', f'date+time should fit on one line at {width}px: {result}'
        no_horizontal_scroll(page)

        # Search in the picker still finds the duty by clinic name.
        if width == 390 and scheme == 'light':
            duty.click()
            picker = page.locator('.picker')
            expect(picker).to_be_visible()
            picker.get_by_role('combobox').fill('Outpatient Consulting')
            expect(picker.get_by_role('option')).to_have_count(1)
            page.keyboard.press('Escape')
            page.keyboard.press('Escape')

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
        result = page.evaluate(VISIBLE_DUTY_CHECK, [ret_id, [_expected_date(2), '13:00', '17:00'], True])
        assert result['ok'], f'{width}px {scheme} return form: {result}'
        assert result['via'] == 'select', f'date+time should fit on one line at {width}px: {result}'
        no_horizontal_scroll(page)
    finally:
        context.close()


def test_overnight_swap_duty_shows_both_ends_at_320px_via_hint_fallback(browser, live_server, h):
    _seed_long_clinic_swap(h, overnight=True)
    shot_dir = os.environ.get('SWAP_SHOT_DIR')
    context, page = sign_in(browser, live_server, 'staff', {'width': 320, 'height': 568}, color_scheme='light')
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        expect(duty).to_be_visible()
        # Wait one frame for watchDutyFullHint to measure and reveal the full-duty hint.
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        if shot_dir:
            page.screenshot(path=f'{shot_dir}/offer-320-overnight.png')
        result = page.evaluate(
            VISIBLE_DUTY_CHECK,
            [duty.get_attribute('id'), [_expected_date(0), '20:00', _expected_date(1), '08:00'], True],
        )
        assert result['ok'], f'320px overnight offer form: {result}'
        no_horizontal_scroll(page)
    finally:
        context.close()


def test_swap_form_keeps_clean_single_line_select_on_desktop(browser, live_server, h):
    _seed_long_clinic_swap(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        expect(duty).to_be_visible()
        result = page.evaluate(VISIBLE_DUTY_CHECK, [duty.get_attribute('id'), [_expected_date(0), '08:00', '12:00'], False])
        assert result['ok'] and result['via'] == 'select' and not result['hintShown'], f'desktop offer form: {result}'
    finally:
        context.close()
