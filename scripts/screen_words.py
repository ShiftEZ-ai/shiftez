#!/usr/bin/env python3
"""Count the words every screen shows before anybody touches it (DESIGN.md, Quiet screens). It reports and fails nothing.

  read     every screen of this checkout into a folder (build the web client first), then the table
  against  the same for a base commit and this checkout, then what changed
  table    one folder, or several read in parts with --only, again; two with --base

Screens, roles and records are those of scripts/route_screens.py. No pictures and no checks, so it is much faster.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import route_screens as tool

FILES = ("tests/browser_screen_words.py", "tests/screen_words.js")
SENTENCE, PARAGRAPH, OFTEN = 8, 25, 2  # more than
HEADS = ("Screen", "Width", "Kind", "Words", "In rows", "Sentences", "Repeated", "Paragraphs")


def count(text):
    """Words, not marks: "≥ 11 h" is two and "·" is none."""
    return sum(bool(re.search(r"\w", part)) for part in text.split())


def measure(texts):
    """(words outside rows of data, words in them, sentences, texts of two words or more seen too often, paragraphs)."""
    own = [text["words"] for text in texts if not text["data"]]
    often = [text for text, times in Counter(text["words"] for text in texts).items() if times > OFTEN and count(text) > 1]
    long = sorted({text["words"] for text in texts if count(text["words"]) > SENTENCE}, key=lambda text: (-count(text), text))
    return {"numbers": (sum(map(count, own)), sum(count(text["words"]) for text in texts if text["data"]),
                        sum(count(text["words"]) > SENTENCE for text in texts), len(often),
                        sum(count(text["words"]) > PARAGRAPH for text in texts)), "long": long}


def load(folders):
    found = {}
    for folder in folders:
        for (screen, width, _), row in tool.load(folder)[0].items():
            if "texts" in row:
                found[screen, width] = {"kind": row["kind"], **measure(row["texts"])}
            elif not row["reason"]:
                print(f"Not read: {screen} ({width}): {row['findings'][0]['detail'][:200]}", file=sys.stderr)
    return found


def weight(row):
    """What to take first: the words that stand in sentences, then all words outside rows of data."""
    return sum(map(count, row["long"])), row["numbers"][0]


def table(found, base=None):
    lines = ["| " + " | ".join(HEADS) + " |", "|---|---|---|" + "---:|" * 5]
    for key, row in sorted(found.items(), key=lambda item: (*(-part for part in weight(item[1])), item[0])):
        old = (base or {}).get(key)
        if base is not None and old and old["numbers"] == row["numbers"] and old["long"] == row["long"]:
            continue
        cells = [f"{now} ({now - was:+})" if old and now != was else str(now)
                 for now, was in zip(row["numbers"], old["numbers"] if old else row["numbers"])]
        lines.append("| " + " | ".join((*key, row["kind"], *cells)) + " |")
    return "\n".join(lines)


def worst(found, most=15):
    """The screens to take next, each once (its wordier width), with their longest sentences."""
    first = {}
    for (screen, width), row in sorted(found.items(), key=lambda item: weight(item[1]), reverse=True):
        first.setdefault(screen, (width, row))
    return "\n".join(f"{place}. {screen} ({width}, {row['numbers'][0]} words, {row['numbers'][2]} sentences)\n"
                     + "\n".join(f"   - {count(text)}: {text}" for text in row["long"][:3])
                     for place, (screen, (width, row)) in enumerate([*first.items()][:most], 1))


def read(root, out, only="", workers=1):
    out = Path(out).resolve()
    if not (root / "apps/web/dist/index.html").is_file():
        raise SystemExit(f"Build the web client in {root} first: npm run build")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise SystemExit(f"{out} is not empty: choose a new folder")

    def run(shard):
        environment = {**os.environ, **tool.SWITCHES, "ROUTE_SCREENS_OUT": str(out), "ROUTE_SCREENS_ONLY": only,
                       "ROUTE_SCREENS_SHARD": f"{shard}/{workers}"}
        subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", FILES[0]], cwd=root, env=environment, check=True)

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(run, range(1, workers + 1)))
    return load([out])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("read", "against"):
        command = commands.add_parser(name)
        if name == "against":
            command.add_argument("base", help="the commit to compare this checkout with")
        command.add_argument("--out", type=Path, required=True, help="a new or empty folder")
        command.add_argument("--only", default="", help="names, or parts of names, separated by commas")
        command.add_argument("--workers", type=int, default=1, help="reading processes at once")
    command = commands.add_parser("table")
    command.add_argument("folders", type=Path, nargs="+")
    command.add_argument("--base", type=Path, nargs="+")
    args = parser.parse_args(argv)
    base = None
    if args.command == "table":
        found, base = load(args.folders), load(args.base) if args.base else None
    elif args.command == "read":
        found = read(tool.ROOT, args.out, args.only, args.workers)
    else:
        tool.CAPTURE_FILES += FILES
        with tool.checkout(args.base) as tree:
            base = read(tree, args.out / "base", args.only, args.workers)
        found = read(tool.ROOT, args.out / "head", args.only, args.workers)
    print(table(found, base))
    if base is None:
        print("\n" + worst(found))


if __name__ == "__main__":
    main()
