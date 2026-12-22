"""The one segmented choice (dom.ts segmented(); UX › controls S6), WAI-ARIA APG Radio Group: one Tab stop, arrows move
and (auto) choose, manual chooses with Space only, a disabled option is skipped, nothing chosen lands on the first."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, fonts_ready  # noqa: F401
from .test_browser_requests import published

pytestmark = pytest.mark.browser

MOUNT = """async () => {
  const {el, segmented} = await window.importBundle('dom.js');
  document.querySelectorAll('.seg-fixture').forEach(n => n.remove());
  window.__segSaid = [];
  const opts = [['a', 'Alpha'], ['b', 'Beta', {disabled: true, tip: 'Not allowed here'}], ['c', 'Gamma']];
  const auto = segmented('Auto choice', opts, 'a', v => window.__segSaid.push('auto:' + v), {cls: 'seg-fixture'});
  const manual = segmented('Manual choice', opts, null, v => window.__segSaid.push('manual:' + v), {cls: 'seg-fixture', activation: 'manual'});
  document.querySelector('#main').prepend(auto, manual);
}"""


def test_segmented_is_one_radio_group(browser, live_server, h):
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        navigate(page, "people")
        expect(page.locator("#main [data-row]").first).to_be_visible()
        page.evaluate(MOUNT)
        auto = page.get_by_role("radiogroup", name="Auto choice")
        expect(auto.get_by_role("radio", name="Alpha")).to_have_attribute("aria-checked", "true")
        auto.get_by_role("radio", name="Alpha").focus()
        page.keyboard.press("ArrowRight")  # Beta is disabled: skipped
        expect(auto.get_by_role("radio", name="Gamma")).to_be_focused()
        expect(auto.get_by_role("radio", name="Gamma")).to_have_attribute("aria-checked", "true")
        manual = page.get_by_role("radiogroup", name="Manual choice")
        expect(manual.locator("[aria-checked=true]")).to_have_count(0)
        page.keyboard.press("Tab")  # nothing chosen: the first option takes the group's one Tab stop
        expect(manual.get_by_role("radio", name="Alpha")).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(manual.get_by_role("radio", name="Gamma")).to_be_focused()
        expect(manual.get_by_role("radio", name="Gamma")).to_have_attribute("aria-checked", "false")  # manual: moved only
        page.keyboard.press("Space")
        expect(manual.get_by_role("radio", name="Gamma")).to_have_attribute("aria-checked", "true")
        manual.get_by_role("radio", name="Gamma").click()  # the same choice again: no change reported
        assert page.evaluate("window.__segSaid") == ["auto:c", "manual:c"]
    finally:
        context.close()


CHECK_SEG_FIT = r"""(selector) => {
  const seg = document.querySelector(selector);
  if (!seg) return ['missing segmented control: ' + selector];
  const problems = [];
  const doc = document.documentElement;
  if (doc.scrollWidth > doc.clientWidth + 1) {
    problems.push(`page scrolls sideways: ${doc.scrollWidth} > ${doc.clientWidth}`);
  }
  const sr = seg.getBoundingClientRect();
  if (seg.scrollWidth > seg.clientWidth + 1) {
    problems.push(`control overflows: scrollWidth=${seg.scrollWidth} > clientWidth=${seg.clientWidth}`);
  }
  const buttons = [...seg.querySelectorAll('button')];
  if (!buttons.length) return ['no option buttons in ' + selector];
  for (const b of buttons) {
    const label = (b.textContent || b.getAttribute('aria-label') || '').trim();
    const br = b.getBoundingClientRect();
    if (br.left < sr.left - 0.5 || br.right > sr.right + 0.5 || br.top < sr.top - 0.5 || br.bottom > sr.bottom + 0.5) {
      problems.push(`"${label}" box [${br.left.toFixed(1)},${br.right.toFixed(1)}] extends outside control [${sr.left.toFixed(1)},${sr.right.toFixed(1)}]`);
    }
    if (b.scrollWidth > b.clientWidth + 1) {
      problems.push(`"${label}" content overflows button: scrollWidth=${b.scrollWidth} > clientWidth=${b.clientWidth}`);
    }
    if (b.offsetWidth < 43.5 || b.offsetHeight < 43.5) {
      problems.push(`"${label}" touch target too small: ${b.offsetWidth}x${b.offsetHeight}`);
    }
    const walk = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walk.nextNode())) {
      if (!node.textContent.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const tr = range.getBoundingClientRect();
      if (tr.left < br.left - 0.5 || tr.right > br.right + 0.5) {
        problems.push(`"${label}" text [${tr.left.toFixed(1)},${tr.right.toFixed(1)}] extends outside button [${br.left.toFixed(1)},${br.right.toFixed(1)}]`);
      }
      if (tr.right > sr.right + 0.5 || tr.left < sr.left - 0.5) {
        problems.push(`"${label}" text [${tr.left.toFixed(1)},${tr.right.toFixed(1)}] extends outside control [${sr.left.toFixed(1)},${sr.right.toFixed(1)}]`);
      }
    }
  }
  return problems;
}"""


def test_segmented_fits_long_labels_on_phone(browser, live_server, h):
    """Issue #3933: on phones (320/360/390, light/dark), segmented controls with long labels such as
    Home › Calendar subscription › Shows ("Event and date") stay inside their control and never scroll the page."""
    published(h)
    context, page = sign_in(browser, live_server, "staff", viewport={"width": 390, "height": 844})
    try:
        navigate(page, "home")
        add = page.locator(".home-hero").get_by_role("button", name="Add to calendar", exact=True)
        expect(add).to_be_visible()
        add.click()
        panel = page.locator("#main .subscription")
        panel.get_by_role("button", name="Subscribe in my calendar", exact=True).click()
        shows = panel.get_by_role("radiogroup", name="Shows", exact=True)
        expect(shows).to_be_visible()
        fonts_ready(page)
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width in (390, 360, 320):
                page.set_viewport_size({"width": width, "height": 844})
                page.wait_for_function("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))")
                issues = page.evaluate(CHECK_SEG_FIT, ".subscription-detail .segmented")
                assert not issues, f"Shows control at {width}px ({scheme}): " + "; ".join(issues)

        # Other phone segmented controls: Home › Can't make it? (Reason) and Account › Appearance at 320px.
        page.emulate_media(color_scheme="light")
        page.set_viewport_size({"width": 320, "height": 844})
        page.locator(".home-hero").get_by_role("button", name="Can’t make it", exact=True).click()
        expect(page.locator("dialog .segmented")).to_be_visible()
        page.wait_for_function("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))")
        issues = page.evaluate(CHECK_SEG_FIT, "dialog .segmented")
        assert not issues, "Can't make it Reason control at 320px: " + "; ".join(issues)
        page.keyboard.press("Escape")
        expect(page.locator("dialog")).to_have_count(0)

        page.get_by_role("button", name="Account menu, SD, Staff · Demo").click()
        expect(page.locator(".popover .segmented")).to_be_visible()
        page.wait_for_function("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))")
        issues = page.evaluate(CHECK_SEG_FIT, ".popover .segmented")
        assert not issues, "Account Appearance control at 320px: " + "; ".join(issues)
        page.keyboard.press("Escape")

        # Shared control also fits arbitrary long labels at 320px without overflowing or scrolling sideways.
        page.set_viewport_size({"width": 320, "height": 844})
        page.evaluate("""async () => {
          const {segmented} = await window.importBundle('dom.js');
          document.querySelectorAll('.seg-long-fixture').forEach(n => n.remove());
          const opts = [['a', 'Short'], ['b', 'Medium option'], ['c', 'Event and date with extra words']];
          const control = segmented('Long labels', opts, 'c', () => {}, {cls: 'seg-long-fixture'});
          document.querySelector('#main').prepend(control);
        }""")
        page.wait_for_function("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))")
        issues = page.evaluate(CHECK_SEG_FIT, ".seg-long-fixture")
        assert not issues, "Long-label fixture at 320px: " + "; ".join(issues)
    finally:
        context.close()
