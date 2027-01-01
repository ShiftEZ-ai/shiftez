#!/usr/bin/env python3
"""Capture and check every screen of the web app, and compare two commits.

  capture  every screen of this checkout into a folder (build the web client first)
  compare  two such folders into one self-contained HTML report, changed screens first
  against  capture a base commit and this checkout on this machine, then compare them

Synthetic data only. A changed picture is for a person to review and never fails a run. A screen that could not be
captured does, and so does a fault that the base does not have.
"""
import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
# The base commit is captured by this checkout's rules, so a difference is always the product's.
CAPTURE_FILES = ("tests/browser_route_screens.py", "tests/route_screens.py", "tests/route_seed.py", "tests/phone_targets.js")
SWITCHES = {"ROTA_ENV": "test", "ROTA_ALLOW_DISPOSABLE_TEST_DB": "yes", "ROTA_ALLOW_TEST_ROLES": "yes", "PYTHONHASHSEED": "0"}

SENTENCE = 8  # words; more make a sentence (DESIGN.md, Quiet screens)


def capture(root, out, only="", workers=1, web_root="apps/web/dist", url_prefix=""):
    """Run the capture in `workers` processes, each with its own app, database and browser."""
    web_root = Path(web_root)
    if not web_root.is_absolute():
        web_root = root / web_root
    if not (web_root / "index.html").is_file():
        if web_root == root / "apps/web/dist":
            raise SystemExit(f"Build the web client in {root} first: npm run build")
        build_root = web_root.parent.parent if web_root.name == "dist" else web_root
        raise SystemExit(f"Build the web client in {build_root} first")
    url_prefix = "/" + url_prefix.strip("/") if url_prefix.strip("/") else ""
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise SystemExit(f"{out} is not empty: choose a new folder")

    def run(job):
        shard, department = job
        environment = {
            **os.environ,
            **SWITCHES,
            "ROUTE_SCREENS_OUT": str(out),
            "ROUTE_SCREENS_ONLY": only,
            "ROUTE_SCREENS_SHARD": f"{shard}/{workers}",
            "ROUTE_SCREENS_WEB_ROOT": str(web_root),
            "ROUTE_SCREENS_URL_PREFIX": url_prefix,
            "ROUTE_SCREENS_AXE": str(ROOT / "node_modules/axe-core/axe.min.js"),
        }
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-k", department,
                               "tests/browser_route_screens.py"], cwd=root, env=environment).returncode

    jobs = [(shard, department) for department in ("populated", "empty") for shard in range(1, workers + 1)]
    with ThreadPoolExecutor(workers) as pool:
        failed = sum(code != 0 for code in pool.map(run, jobs))
    captures, missing = load(out)
    print(f"{out}: {sum(len(row['images']) for row in captures.values())} pictures of "
          f"{len({key[0] for key in captures})} screens, {failed} of {len(jobs)} capture processes failed")
    if missing:
        print("Neither captured nor listed with a reason: " + ", ".join(missing))
    return int(bool(failed or missing))


def load(folder):
    """The captures of a folder by (screen, viewport, state), and the wanted screens with neither a picture nor a reason."""
    captures, wanted = {}, set()
    for path in sorted(Path(folder).glob("*-of-*.json")):
        part = json.loads(path.read_text(encoding="utf-8"))
        wanted.update(part["wanted"])
        captures.update({(row["screen"], row["viewport"], row["state"]): row for row in part["captures"]})
    if not wanted:
        raise SystemExit(f"No capture records in {folder}")
    missing = [f"{name} ({viewport})" for name in sorted(wanted) for viewport in ("desktop", "phone")
               if not ((row := captures.get((name, viewport, "populated"))) and (row["images"] or row["reason"]))]
    return captures, missing


def difference(before, after):
    """(changed share of the pixels, picture of the changes, where), or (0, None, None) when both pictures are the same."""
    from PIL import Image, ImageChops
    if before.read_bytes() == after.read_bytes():
        return 0, None, None
    first, second = (Image.open(path).convert("RGB") for path in (before, after))
    size = max(first.width, second.width), max(first.height, second.height)
    pages = []
    for picture in (first, second):
        page = Image.new("RGB", size, "magenta")  # beyond the shorter page everything counts as changed
        page.paste(picture)
        pages.append(page)
    red, green, blue = ImageChops.difference(*pages).split()
    changed = ImageChops.lighter(ImageChops.lighter(red, green), blue).point(lambda value: 255 if value else 0)
    count = changed.histogram()[255]
    if not count:
        return 0, None, None
    marked = Image.blend(pages[1], Image.new("RGB", size, "white"), 0.75)
    marked.paste(Image.new("RGB", size, "#d0006f"), mask=changed)
    return count / (size[0] * size[1]), marked, "x {} to {}, y {} to {}".format(*(changed.getbbox()[i] for i in (0, 2, 1, 3)))


def compared(base, head):
    """Every pair of pictures and each side's faults: (rows with the most changed first, faults only on head)."""
    before, _ = load(base)
    after, missing = load(head)
    rows, new = [], []
    for key in sorted({*before, *after}):
        old, now = before.get(key), after.get(key)
        known = {(finding["kind"], finding.get("where", finding["detail"])) for finding in (old or {}).get("findings", ())}
        fresh = [finding for finding in (now or {}).get("findings", ())
                 if (finding["kind"], finding.get("where", finding["detail"])) not in known]
        new += [(key, finding) for finding in fresh]
        for theme in ("light", "dark"):
            files = [Path(folder) / row["images"][theme] if row and theme in row["images"] else None
                     for folder, row in ((base, old), (head, now))]
            if any(files):
                share, marked, where = difference(*files) if all(files) else (1, None, "only on one side")
                rows.append({"key": key, "theme": theme, "files": files, "share": share, "marked": marked, "where": where})
    rows.sort(key=lambda row: (-row["share"], row["key"]))
    return rows, new, after, missing


def picture(source, label):
    """An <img> that carries its own data. WebP keeps a report of several hundred pictures small enough to open."""
    from PIL import Image
    image = Image.open(source).convert("RGB") if isinstance(source, Path) else source
    data = BytesIO()
    image.save(data, "WEBP", quality=80, method=2)
    return (f'<figure><figcaption>{escape(label)}</figcaption><img loading="lazy" alt="{escape(label)}" width="{image.width}" '
            f'height="{image.height}" src="data:image/webp;base64,{base64.b64encode(data.getvalue()).decode()}"></figure>')


STYLE = """:root{color-scheme:light dark}body{font:15px/1.5 system-ui,sans-serif;margin:0 auto;max-width:1500px;padding:24px 16px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:32px 0 8px}table{border-collapse:collapse;width:100%}
th,td{border-bottom:1px solid #8886;padding:4px 8px;text-align:left;vertical-align:top;overflow-wrap:anywhere}
td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.wide{overflow-x:auto}
summary{cursor:pointer;padding:6px 0}.set{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr))}
figure{margin:0}figcaption{font-size:13px;padding:4px 0}img{border:1px solid #8886;height:auto;max-width:100%}"""


def title(key, theme=""):
    return " · ".join(filter(None, (key[0], key[1], theme, "" if key[2] == "populated" else key[2])))


def table(heads, rows):
    if not rows:
        return "<p>None.</p>"
    cells = lambda row: "".join(f'<td class="n">{value:,}</td>' if isinstance(value, int) else f"<td>{escape(str(value))}</td>"
                                for value in row)
    return ('<div class="wide"><table><thead><tr>' + "".join(f"<th>{escape(head)}</th>" for head in heads) + "</tr></thead><tbody>"
            + "".join(f"<tr>{cells(row)}</tr>" for row in rows) + "</tbody></table></div>")


def grouped(found):
    """One row per fault, however many screens share it: a fault in the frame is on all of them."""
    screens = {}
    for key, finding in found:
        screens.setdefault((finding["kind"], finding.get("where", ""), finding["detail"]), []).append(title(key))
    return [(kind, where, detail, len(names), ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else ""))
            for (kind, where, detail), names in sorted(screens.items(), key=lambda item: (-len(item[1]), item[0]))]


def faults(found):
    return table(("Fault", "Where", "Detail", "Screens", "Seen on"), grouped(found))


def wording(row):
    """(words, sentences with the longest first) that a captured screen shows at rest."""
    said = [(sum(any(map(str.isalnum, word)) for word in text.split()), text) for text in row["texts"]]
    return sum(count for count, _ in said), [text for count, text in sorted(said, key=lambda one: -one[0]) if count > SENTENCE]


def repeats(row, old):
    """The three texts a screen shows most often, if more than twice, with what changed. A bare number is not a text."""
    now, then = (Counter(text for text in side.get("texts", ()) if any(map(str.isalpha, text))) for side in (row, old))
    return " | ".join(f"{text} ×{count}" + (f" ({count - then[text]:+})" if "texts" in old and count != then[text] else "")
                      for text, count in now.most_common(3) if count > 2)


def worded(before, after):
    """One row per screen, the most sentences first, with what changed since the base. For a person to read: it fails nothing."""
    rows = []
    for key, row in after.items():
        if "texts" in row:
            (words, long), old = wording(row), before.get(key, {})
            was = [words, len(long)] if "texts" not in old else [wording(old)[0], len(wording(old)[1])]
            rows.append((title(key), *(f"{now} ({now - then:+})" if now != then else now
                                       for now, then in zip((words, len(long)), was)), long[0] if long else "", repeats(row, old), len(long), words))
    return [row[:5] for row in sorted(rows, key=lambda row: (-row[5], -row[6], row[0]))]


def report(base, head, images=True):
    rows, new, after, missing = compared(base, head)
    changed = [row for row in rows if row["share"]]
    parts = [f"<h1>{len(changed)} of {len(rows)} pictures changed</h1>",
             f"<p>{len({key[0] for key in after})} screens. {len(new)} faults that the base does not have. "
             "Pictures are for review and do not fail the run.</p>", "<h2>Changed screens</h2>"]
    if images:
        for row in changed:
            names = [picture(path, name) for path, name in zip(row["files"], ("Base", "Head")) if path]
            if row["marked"]:
                names.append(picture(row["marked"], "Changed pixels"))
            parts.append(f'<details open><summary>{escape(title(row["key"], row["theme"]))}, {row["share"]:.4%} changed, {escape(row["where"])}</summary>'
                         f'<div class="set">{"".join(names)}</div></details>')
        parts.append("" if changed else "<p>None.</p>")
    else:
        parts.append(table(("Screen", "Changed", "Where"),
                           [(title(row["key"], row["theme"]), f"{row['share']:.4%}", row["where"]) for row in changed]))
    fresh = {(key, json.dumps(finding, sort_keys=True)) for key, finding in new}
    old = [(key, finding) for key, row in sorted(after.items()) for finding in row["findings"]
           if (key, json.dumps(finding, sort_keys=True)) not in fresh]
    parts += ["<h2>New faults</h2>", faults(new), "<h2>Faults the base has too</h2>", faults(old),
              "<h2>Words at rest</h2><p>A sentence has more than 8 words. DESIGN.md, Quiet screens, is the guide; nothing fails here.</p>",
              table(("Screen", "Words", "Sentences", "Longest sentence", "Said more than twice"), worded(load(base)[0], after)),
              "<h2>Speed</h2><p>A cold open of each screen. Times depend on the machine and are only reported.</p>",
              table(("Screen", "Role", "Usable after, ms", "Requests", "Bytes"),
                    [(title(key), row["role"], row["usable_ms"], row["requests"], row["bytes"])
                     for key, row in sorted(after.items(), key=lambda item: -item[1].get("usable_ms", 0)) if "usable_ms" in row]),
              "<h2>No picture, and why</h2>",
              table(("Screen", "Reason"), [(title(key), row["reason"]) for key, row in sorted(after.items()) if row["reason"]]
                    + [(name, "MISSING") for name in missing])]
    if images:
        parts.append("<h2>Unchanged screens</h2>")
        parts += [f'<details><summary>{escape(title(row["key"], row["theme"]))}</summary>{picture(row["files"][1], "Head")}</details>'
                  for row in sorted(rows, key=lambda row: row["key"]) if not row["share"]]
    page = (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f"<title>Screen changes</title><style>{STYLE}</style><body>{''.join(parts)}</body></html>")
    opened = [row for row in after.values() if "usable_ms" in row]
    summary = {"pictures": len(rows), "changed": len(changed), "new_faults": len(new), "missing": missing,
               "usable_ms_median": median([row["usable_ms"] for row in opened] or [0]),
               "requests": sum(row["requests"] for row in opened), "bytes": sum(row["bytes"] for row in opened),
               "faults": [dict(zip(("kind", "where", "detail", "screens", "seen_on"), row)) for row in grouped(new)]}
    return page, summary


def compare(base, head, out, images=True):
    page, summary = report(base, head, images)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(page, encoding="utf-8")
    Path(out).with_name("summary.json").write_text(json.dumps(summary), encoding="utf-8")
    print(json.dumps({**summary, "report": str(Path(out).resolve())}))
    return int(bool(summary["new_faults"] or summary["missing"]))


@contextmanager
def checkout(ref):
    """A temporary build of `ref`, captured by this checkout's own capture files."""
    with TemporaryDirectory(prefix="route-screens-") as folder:
        tree = Path(folder) / "base"
        subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(tree), ref], cwd=ROOT, check=True)
        try:
            for name in CAPTURE_FILES:
                shutil.copyfile(ROOT / name, tree / name)
            if (tree / "package-lock.json").read_bytes() == (ROOT / "package-lock.json").read_bytes():
                (tree / "node_modules").symlink_to(ROOT / "node_modules", target_is_directory=True)
            else:
                subprocess.run(["npm", "ci", "--ignore-scripts"], cwd=tree, check=True)
            subprocess.run([sys.executable, "scripts/build_web.py", "--skip-contracts"], cwd=tree, check=True)
            yield tree
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(tree)], cwd=ROOT, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("capture", "against"):
        command = commands.add_parser(name)
        if name == "against":
            command.add_argument("base", help="the commit to compare this checkout with")
        command.add_argument("--out", type=Path, required=True, help="a new or empty folder")
        command.add_argument("--only", default="", help="names, or parts of names, separated by commas")
        command.add_argument("--workers", type=int, default=1, help="capture processes at once")
        command.add_argument(
            "--web-root",
            type=Path,
            default=Path("apps/web/dist"),
            help="built web distribution to verify (default: apps/web/dist)",
        )
        command.add_argument(
            "--url-prefix", default="", help="URL prefix for the shell, such as /v2"
        )
    command = commands.add_parser("compare")
    command.add_argument("base", type=Path)
    command.add_argument("head", type=Path)
    command.add_argument("--report", type=Path, required=True)
    for name in ("against", "compare"):
        commands.choices[name].add_argument("--no-images", action="store_true",
                                            help="words and numbers only, for a place where pictures must not go")
    args = parser.parse_args(argv)
    if args.command == "compare":
        return compare(args.base, args.head, args.report, not args.no_images)
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.command == "capture":
        return capture(
            ROOT, args.out, args.only, args.workers, args.web_root, args.url_prefix
        )
    with checkout(args.base) as tree:
        failed = capture(
            tree,
            args.out / "base",
            args.only,
            args.workers,
            args.web_root,
            args.url_prefix,
        )
    failed = capture(
        ROOT, args.out / "head", args.only, args.workers, args.web_root, args.url_prefix
    ) or failed
    return compare(args.out / "base", args.out / "head", args.out / "report.html", not args.no_images) or failed


if __name__ == "__main__":
    raise SystemExit(main())
