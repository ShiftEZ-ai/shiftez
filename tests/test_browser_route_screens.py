"""The screen capture itself (tests/route_screens.py), on a few screens. scripts/route_screens.py captures them all."""
import pytest

from .browser_route_screens import department, listed
from .route_screens import THEMES, Studio
from .test_browser import browser, live_server  # noqa: F401 -- fixtures

pytestmark = pytest.mark.browser
# One screen of each kind: a page, a phone page, a page of tabs, one outside the app's shell.
SAMPLE = (("inbox", "phone"), ("system-operations", "desktop"), ("sign-in", "phone"))

# Faults the product has today on these screens: (kind, what its markup holds). Delete a line once it is fixed.
KNOWN = (
    ("axe label-content-name-mismatch", 'class="account-button'),  # shows initials that its name does not hold
    ("axe label-content-name-mismatch", 'class="dt-tool dt-saved'),  # shows "Default view", named "Saved views"
)


def unknown(row):
    return [fault for fault in row["findings"] if not any(fault["kind"] == kind and part in fault["detail"] for kind, part in KNOWN)]


def test_every_page_has_a_capture_and_two_captures_are_the_same(h, browser, request, tmp_path):  # noqa: F811
    with department(h, "populated", tmp_path) as records:
        origin = request.getfixturevalue("live_server")
        first, second = (Studio(browser, origin, tmp_path / name) for name in ("first", "second"))
        found = {screen.name: screen for screen in listed(first, records)}  # fails on a page it cannot capture
        for name, viewport in SAMPLE:
            (row,), _ = (studio.capture(found[name], viewport) for studio in (first, second))
            assert set(row["images"]) == set(THEMES) and not unknown(row), row
            for image in row["images"].values():
                assert (first.out / image).read_bytes() == (second.out / image).read_bytes(), f"{image} differs"
            assert row["usable_ms"] and row["requests"] and row["bytes"], row
        for row in first.capture(found["people"], "desktop", ("loading", "error")):
            assert set(row["images"]) == set(THEMES) and not unknown(row), row
        # A phone offers no system administration: the app says so, and the record repeats it.
        row, = first.capture(found["system-operations"], "phone")
        assert row["reason"].startswith("desktop only") and not row["images"], row
