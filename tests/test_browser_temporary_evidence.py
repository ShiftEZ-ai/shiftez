"""TEMPORARY, removed before review: the screens that ever differed, many times, and which pixels differ."""
import warnings
import pytest
from PIL import Image, ImageChops
from scripts import route_screens as tool
from .browser_route_screens import department, listed
from .route_screens import Studio
from .test_browser import browser, live_server  # noqa: F401
pytestmark = pytest.mark.browser
NAMES = ("configuration-auto-schedule", "configuration-assignment-types", "configuration-location-types", "schedule-timeline", "rules", "system-imports")


@pytest.mark.parametrize("part", range(4))
def test_repeat(part, h, browser, request, tmp_path):  # noqa: F811
    lines = []
    with department(h, "populated", tmp_path) as records:
        origin = request.getfixturevalue("live_server")
        first = Studio(browser, origin, tmp_path / "first")
        found = {screen.name: screen for screen in listed(first, records)}
        firsts = {name: first.capture(found[name], "desktop")[0] for name in NAMES}
        for turn in range(7):
            studio = Studio(browser, origin, tmp_path / f"turn{turn}")
            for name in NAMES:
                row, = studio.capture(found[name], "desktop")
                for theme in ("light", "dark"):
                    one, two = first.out / firsts[name]["images"][theme], studio.out / row["images"][theme]
                    share, _, where = tool.difference(one, two)
                    if share:
                        a, b = Image.open(one).convert("RGB"), Image.open(two).convert("RGB")
                        box = ImageChops.difference(a, b).getbbox()
                        lines.append(f"{name} {theme} turn {turn} share {share} {where} {a.getpixel(box[:2])} {b.getpixel(box[:2])}")
                    elif one.read_bytes() != two.read_bytes():
                        lines.append(f"{name} {theme} turn {turn} same pixels, other bytes")
    warnings.warn("\n" + "\n".join(f"EVIDENCE {part} {line}" for line in [f"pictures {2 * 7 * len(NAMES)} differences {len(lines)}", *lines]))
