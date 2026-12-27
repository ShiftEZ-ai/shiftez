"""The screen capture itself (tests/route_screens.py), on a few screens. scripts/route_screens.py captures them all."""
from dataclasses import replace

import pytest

from .browser_route_screens import department, listed, schedule_look  # noqa: F401 -- a fixture
from .route_screens import AXE, IN_THE_FREE, THEMES, Studio, axe_faults, sign_in_all
from .test_browser import browser, live_server  # noqa: F401 -- fixtures

pytestmark = pytest.mark.browser
# One screen of each kind: a page, a phone page, a page of tabs, one outside the app's shell.
SAMPLE = (("inbox", "phone"), ("system-operations", "desktop"), ("sign-in", "phone"))

# Faults the product has today on these screens: (kind, what its markup holds). Delete a line once it is fixed.
KNOWN = ()


def unknown(row):
    return [fault for fault in row["findings"] if not any(fault["kind"] == kind and part in fault["detail"] for kind, part in KNOWN)]


def test_every_page_has_a_capture_and_two_captures_are_the_same(h, browser, request, tmp_path):  # noqa: F811
    with department(h, "populated", tmp_path) as records:
        origin = request.getfixturevalue("live_server")
        sessions = sign_in_all(browser, origin)
        first, second = (Studio(browser, origin, tmp_path / name, sessions) for name in ("first", "second"))
        found = {screen.name: screen for screen in listed(first, records)}  # fails on a page it cannot capture
        for name, viewport in SAMPLE:
            (row,), _ = (studio.capture(found[name], viewport) for studio in (first, second))
            assert set(row["images"]) == set(THEMES) and not unknown(row), str(row)  # a string is never shortened
            for image in row["images"].values():
                same = (first.out / image).read_bytes() == (second.out / image).read_bytes()
                assert same, f"{image} differs"  # a plain yes or no: pytest needs minutes to compare two pictures' bytes
            assert row["texts"] and not any("\n" in text for text in row["texts"]), row
            assert row["usable_ms"] and row["requests"] and row["bytes"], row
        # What opens by default is what is photographed: the new Rules page with its rules, and the new Schedule.
        for name, shows in (("rules", ".wr .wr-card"), ("schedule-week", ".wb-bar [role=tab]")):
            row, = first.capture(replace(found[name], ready=f"#main {shows}"), "desktop")
            assert set(row["images"]) == set(THEMES), row
        for row in first.capture(found["people"], "desktop", ("loading", "error")):
            assert set(row["images"]) == set(THEMES) and not unknown(row), str(row)
        # A phone offers no system administration: the app says so, and the record repeats it.
        row, = first.capture(found["system-operations"], "phone")
        assert row["reason"].startswith("desktop only") and not row["images"], row


# A long list under a fixed footer that has a button of its own. `room`: the space the page keeps free below the list.
LISTED = """<!doctype html><html lang="en"><title>Synthetic list</title><style>body{margin:0;font:14px sans-serif}
  li{display:flex;justify-content:end;height:40px} button{width:32px;height:32px;margin:0;padding:0}
  footer{position:fixed;inset:auto 0 0;height:36px;background:#fff;display:flex;justify-content:end}</style>
  <main><h1>List</h1><ul style="margin:0 0 {room}px;padding:0">{rows}</ul></main><footer><button aria-label="Report">!</button></footer></html>"""


def test_a_control_is_measured_in_the_free_and_one_no_scrolling_frees_is_covered(browser):  # noqa: F811
    """A row behind the footer at this scroll position only is no fault; a button that stays behind it is one, and so is a
    target that is small wherever it stands."""
    context = browser.new_context(viewport={"width": 800, "height": 600})
    try:
        page = context.new_page()
        axe = AXE.read_text(encoding="utf-8")
        rows = "".join(f'<li><button aria-label="Open {n}">&gt;</button></li>' for n in range(40))
        listed = LISTED.replace("{rows}", rows)
        page.set_content(listed.replace("{room}", "60"))
        page.evaluate(axe)
        # Row 20 stands wholly behind the footer, row 19 half: what axe says of a row there does not hold elsewhere.
        page.evaluate("() => scrollTo(0, scrollY + document.querySelectorAll('li')[20].getBoundingClientRect().top - (innerHeight - 36))")
        at = page.evaluate("scrollY")
        said = [{"kind": "axe target-size", "where": f"li:nth-child({n}) > button", "detail": "synthetic"} for n in (20, 21)]
        assert page.evaluate(IN_THE_FREE, said) == []
        assert axe_faults(page, axe) == []
        assert page.evaluate("scrollY") == at  # left as it was found
        # Without room below the list, the footer lies over the last row wherever the page is scrolled to.
        page.set_content(listed.replace("{room}", "0"))
        page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
        fault, = axe_faults(page, axe)
        assert fault["kind"] == "covered" and "Open 39" in fault["detail"] and "footer" in fault["detail"], fault
        # Two targets of 10 px side by side are too small in the middle of the page as well.
        small = '<style>.s button{width:10px;height:10px}</style><p class="s"><button aria-label="A"></button><button aria-label="B"></button></p>'
        page.set_content(listed.replace("{room}", "60").replace("<h1>", small + "<h1>"))
        assert {fault["kind"] for fault in axe_faults(page, axe)} == {"axe target-size"}
    finally:
        context.close()
