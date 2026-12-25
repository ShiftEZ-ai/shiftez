"""The reading of every screen that scripts/screen_words.py runs: the capture of browser_route_screens.py without its
pictures and checks. Its name keeps it out of the ordinary shards."""
import os
from pathlib import Path

import pytest

from .browser_route_screens import database_template, department, listed, taken, wanted  # noqa: F401 -- a fixture
from .route_screens import VIEWPORTS, Studio, sign_in_all, whole_page, write_records
from .test_browser import browser, live_server  # noqa: F401 -- fixtures

pytestmark = pytest.mark.browser
READ = Path(__file__).with_name("screen_words.js").read_text(encoding="utf-8")


class Reader(Studio):
    def _picture(self, page, screen, state, record):
        page.mouse.move(160, 1)  # clear of anything that shows a tip
        with whole_page(page):
            record.update(page.evaluate(READ))


def test_read(h, browser, request, tmp_path):  # noqa: F811
    out, shard = os.environ["ROUTE_SCREENS_OUT"], os.environ.get("ROUTE_SCREENS_SHARD") or "1/1"
    with department(h, "populated", tmp_path) as records:
        origin = request.getfixturevalue("live_server")
        reader = Reader(browser, origin, out, sign_in_all(browser, origin))
        found = wanted(listed(reader, records), os.environ.get("ROUTE_SCREENS_ONLY", ""))
        rows = []
        for screen in taken(found, shard):
            rows += [row for viewport in VIEWPORTS for row in reader.capture(screen, viewport)]
            # After every screen: a run that is cut off keeps what it has read.
            write_records(out, f"words-{shard.replace('/', '-of-')}", {"wanted": [one.name for one in found], "captures": rows})
        reader.close()
