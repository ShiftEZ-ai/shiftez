"""TEMPORARY, removed before review: open one page many times and print what differs."""
import difflib, warnings
import pytest
from .browser_route_screens import department, listed
from .route_screens import Studio, Traffic, settled, shown_view, still
from .test_browser import browser, live_server  # noqa: F401
pytestmark = pytest.mark.browser


@pytest.mark.parametrize("part", range(4))
def test_repeat(part, h, browser, request, tmp_path):  # noqa: F811
    with department(h, "populated", tmp_path) as records:
        studio = Studio(browser, request.getfixturevalue("live_server"), tmp_path / "o")
        seen, lines = {}, []
        for turn in range(22):
            context = studio.context("coordinator", "desktop")
            page = context.new_page(); traffic = Traffic(page); urls = []
            page.on("request", lambda r: urls.append(r.method + " " + r.url.split("/", 3)[3]) if "/api/" in r.url else None)
            page.goto(studio.origin + "/#configuration/auto_schedule", wait_until="domcontentloaded")
            shown_view(page); settled(page)
            image, _ = still(page)
            text = page.evaluate("() => document.body.innerText") + "\n" + "\n".join(page.evaluate("() => [...document.querySelectorAll('#main *, footer *')].map(n => n.tagName + '.' + n.className + ' ' + JSON.stringify(n.getBoundingClientRect().toJSON()))"))
            key = hash(image)
            if key not in seen:
                seen[key] = (text, sorted(urls))
                if len(seen) > 1:
                    first = next(iter(seen.values()))
                    lines.append(f"turn {turn} differs: " + " // ".join([*difflib.unified_diff(first[0].splitlines(), text.splitlines(), lineterm="", n=0)][:60]))
                    lines.append("urls " + " // ".join(difflib.unified_diff(first[1], sorted(urls), lineterm="", n=0)))
            context.close()
        warnings.warn("\n" + "\n".join(f"EVIDENCE {part} {line[:3500]}" for line in [f"distinct {len(seen)}", *lines]))
