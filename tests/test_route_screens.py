"""What the screen comparison reports, and the check that no kind of page goes uncaptured. No browser."""
from inspect import signature
import json
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image
from playwright.sync_api import Browser

from packages.contracts.schemas import APP_ROUTE_PARTS
from scripts import route_screens as tool
from .browser_route_screens import schedule_look, taken, wanted
from .route_screens import GUEST, NOT_SCREENS, VIEWPORTS, Studio, app_pages, uncovered
from .route_seed import NOW, Stopped, repeatable
from .test_browser import Clocked
from .test_route_names import SRC, _table

# Cheap, and every pull request runs it: a page nobody captures is noticed in the change that adds it.
pytestmark = pytest.mark.invariant


def folder(path, colours, findings=(), names=("home",)):
    path.mkdir()
    rows = []
    for name, colour in colours.items():
        images = {theme: f"{name}-{theme}.png" for theme in ("light", "dark")}
        for image in images.values():
            Image.new("RGB", (20, 10), colour).save(path / image)
        rows += [{"screen": name, "viewport": "desktop", "state": "populated", "role": "staff", "images": images,
                  "findings": list(findings), "reason": None, "usable_ms": 5, "requests": 3, "bytes": 2000},
                 {"screen": name, "viewport": "phone", "state": "populated", "role": "staff", "images": {}, "findings": [],
                  "reason": "desktop only"}]
    (path / "populated-1-of-1.json").write_text(json.dumps({"wanted": list(names), "captures": rows}))
    return path


def test_a_new_kind_of_page_with_no_capture_is_named():
    known = [part for part in APP_ROUTE_PARTS if part not in ("inbox", *NOT_SCREENS)]
    assert uncovered(known, ["inbox"]) == []
    assert uncovered(known, []) == ["inbox"]


def test_every_page_of_the_app_has_a_capture():
    """The whole route vocabulary (tests/test_route_names.py keeps it in step with the router) is captured."""
    routes = (SRC / "routes.ts").read_text(encoding="utf-8")
    tabs = re.findall(r"\bkey:\s*'([^']+)'", _table(routes, "PAGE_TABS"))
    aliases = re.findall(r"(?:^|,)\s*(\w+):(?=['(])", _table(routes, "ROUTE_ALIASES"), re.M)
    pages, programmes, subpages = app_pages()
    assert tabs and aliases
    assert uncovered([*pages, *tabs, *programmes, *subpages], aliases) == []


def test_the_page_registries_are_read_from_the_app():
    pages, programmes, subpages = app_pages()
    assert {"home", "schedule", "configuration", "system"} <= set(pages)
    assert "board" in programmes and "issues" in subpages


def test_equal_pictures_are_unchanged_and_the_most_changed_screen_comes_first(tmp_path, capsys):
    base = folder(tmp_path / "base", {"home": "white", "people": "white", "rules": "white"})
    head = folder(tmp_path / "head", {"home": "white", "people": "black", "rules": "white"})
    with Image.open(head / "rules-dark.png") as image:
        image.putpixel((3, 3), (0, 0, 0))
        image.save(head / "rules-dark.png")
    rows, new, _, missing = tool.compared(base, head)
    assert [(row["key"][0], row["theme"], row["share"]) for row in rows if row["share"]] == [
        ("people", "light", 1), ("people", "dark", 1), ("rules", "dark", 1 / 200)]
    assert not new and not missing
    # Changed pictures alone do not fail a run.
    assert tool.main(["compare", str(base), str(head), "--report", str(tmp_path / "report.html")]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] == 3
    page = (tmp_path / "report.html").read_text()
    assert page.index("people · desktop · dark") < page.index("rules · desktop · dark")
    assert "x 3 to 4, y 3 to 4" in page
    assert "http" not in page  # self-contained


def test_words_only_report_holds_no_picture(tmp_path):
    base, head = folder(tmp_path / "base", {"home": "white"}), folder(tmp_path / "head", {"home": "black"})
    tool.compare(base, head, tmp_path / "report.html", images=False)
    page = (tmp_path / "report.html").read_text()
    assert "home · desktop · light" in page and "<img" not in page and "base64" not in page


def test_words_and_sentences_are_counted_against_the_base_and_fail_nothing(tmp_path):
    sentence = "Nothing changes until you propose it and someone approves."
    texts = {"base": {"home": ["Home"], "people": [sentence]}, "head": {"home": ["Home", "≥ 11 h · 2–3", *["Role gap"] * 3, *["7"] * 5], "people": [sentence, sentence]}}
    for side, screens in texts.items():
        record = folder(tmp_path / side, dict.fromkeys(screens, "white")) / "populated-1-of-1.json"
        part = json.loads(record.read_text())
        for row in part["captures"]:
            if row["images"]:
                row["texts"] = screens[row["screen"]]
        record.write_text(json.dumps(part))
    before, after = (tool.load(tmp_path / side)[0] for side in texts)
    assert tool.worded(before, after) == [("people · desktop", "18 (+9)", "2 (+1)", sentence, ""),
                                           ("home · desktop", "15 (+14)", 0, "", "Role gap ×3 (+3)")]
    assert tool.worded({}, before)[0] == ("people · desktop", 9, 1, sentence, "")  # a base without the count
    assert tool.compare(tmp_path / "base", tmp_path / "head", tmp_path / "report.html", images=False) == 0
    assert tool.repeats({"texts": ["a"] * 3 + ["b"] * 4 + ["c"] * 2}, {}) == "b ×4 | a ×3"
    assert "2 (+1)" in (tmp_path / "report.html").read_text()


def test_only_a_fault_the_base_lacks_fails_the_comparison(tmp_path):
    old = {"kind": "overflow", "where": "main > div", "detail": "20 > 10"}
    fresh = {"kind": "contrast", "where": "main > p", "detail": "<b>2:1</b>"}
    base = folder(tmp_path / "base", {"home": "white"}, [old])
    same = folder(tmp_path / "same", {"home": "white"}, [{**old, "detail": "21 > 10"}])
    head = folder(tmp_path / "head", {"home": "white"}, [old, fresh])
    assert tool.compare(base, same, tmp_path / "same.html") == 0
    assert tool.compare(base, head, tmp_path / "head.html") == 1
    assert "&lt;b&gt;2:1&lt;/b&gt;" in (tmp_path / "head.html").read_text()


def test_a_wanted_screen_without_a_picture_or_a_reason_is_missing(tmp_path):
    head = folder(tmp_path / "head", {"home": "white"}, names=("home", "new-page"))
    assert tool.load(head)[1] == ["new-page (desktop)", "new-page (phone)"]
    assert tool.compare(head, head, tmp_path / "report.html") == 1


@pytest.mark.parametrize("count", [1, 3])
def test_shards_take_every_screen_once(count):
    found = list(range(7))
    assert sorted(item for index in range(1, count + 1) for item in taken(found, f"{index}/{count}")) == found


def test_a_few_screens_can_be_named_by_part():
    found = [SimpleNamespace(name=name) for name in ("home", "people", "people-person", "rules")]
    assert [screen.name for screen in wanted(found, "people,home")] == ["home", "people", "people-person"]
    assert wanted(found, "") == found


def test_a_capture_opens_the_default_look_and_an_earlier_commits_browser_takes_every_word_of_it():
    """Only a nightly job captures an earlier commit, by this checkout's capture files and that commit's browser wrapper.
    `earlier` stands for that wrapper: it knows two words of its own and hands the rest to Playwright."""
    def earlier(phone_notice=False, coverage_inventory=False, **options):
        signature(Browser.new_context).bind(None, **options)
        return MagicMock()

    contexts = []
    today = Clocked(SimpleNamespace(new_context=lambda **options: contexts.append(earlier(**options)) or contexts[-1]),
                    schedule_look=schedule_look.__wrapped__())
    for browser in (SimpleNamespace(new_context=earlier), today):
        studio = Studio.__new__(Studio)
        studio.browser, studio.sessions = browser, {GUEST: None}
        for viewport in VIEWPORTS:
            studio.context(GUEST, viewport)
    scripts = [str(call.args) for context in contexts for call in context.add_init_script.call_args_list]
    assert len(contexts) == len(VIEWPORTS) and scripts and not any("page:wb-look-" in script for script in scripts)


@pytest.mark.parametrize("pictures", [0, 1, 2])
def test_a_visit_that_fails_part_way_is_never_silent(monkeypatch, pictures):
    from . import route_screens
    monkeypatch.setattr(route_screens, "Traffic", lambda *_, **__: SimpleNamespace(disturbed=False))
    studio = route_screens.Studio.__new__(route_screens.Studio)
    studio.context = lambda *_: SimpleNamespace(new_page=lambda: None, close=lambda: None)

    def visit(_page, _traffic, _screen, records):
        records["populated"]["images"].update(dict(list({"light": "a.png", "dark": "b.png"}.items())[:pictures]))
        raise AssertionError("stopped at /invite/secret-token")

    row, = studio._undisturbed(visit, route_screens.Screen("home", "/#home"), "desktop", "staff", ("populated",))
    assert row["findings"] == [{"kind": "not-captured", "detail": "stopped at /invite/…"}]


def test_seeded_ids_and_instants_repeat():
    from uuid import uuid4
    from packages.domain.time import now

    def sample():
        with repeatable("x"):
            return uuid4(), now(), uuid4(), now()

    first = sample()
    assert first == sample() and first[0] != first[2] and first[1] < first[3]
    assert now() != first[1] and uuid4() != first[0]  # restored


def test_a_stopped_clock_does_not_move(monkeypatch):
    from packages.domain import time
    monkeypatch.setattr(time, "_offset", Stopped(NOW))
    assert time.now() == time.now() == NOW
