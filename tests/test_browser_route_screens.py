"""The screen capture itself (tests/route_screens.py), on a few screens. scripts/route_screens.py captures them all."""
from dataclasses import replace

import pytest

from .browser_route_screens import department, listed, schedule_look  # noqa: F401 -- a fixture
from .route_screens import THEMES, Studio, sign_in_all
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
                assert (first.out / image).read_bytes() == (second.out / image).read_bytes(), f"{image} differs"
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
