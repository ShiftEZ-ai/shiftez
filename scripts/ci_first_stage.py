"""Plan the first stage of a full pull request run: a few shards with the tests most likely to fail for its change.

The stage only adds work in front of the full suite, which is planned without it and runs every test. So a poor choice here
costs time and never coverage. Two fixed rules share the budget: tests that failed earlier in this pull request, then tests
that share the most with its changed lines. Standard library only, as in ci_select_tests.py."""
import ast
from collections import Counter, defaultdict
import math
from pathlib import Path
import re

from scripts.ci_shard_tests import (
    _is_fixture_fn, allocate, durations, estimate_unrecorded, is_browser, item_names, pack, shard_bucket, source_needs_postgres, worker_count,
)

SHARD_SECONDS = 120  # Of tests for each core of a shard: about 3 minutes with its start-up.
FILE_SECONDS = 3  # What opening a test file costs a shard: 0.75s on each of four cores. The stage opens hundreds.
# What a shard costs besides its tests, and the time of a planned second of tests (1,600 shards, December 2026).
START_SECONDS, SECONDS_PER_PLANNED = 70, 0.9
FAILED_SHARE = 0.3  # Of the budget. What one rule does not use goes to the next.
BROAD_FAILURE = 150  # A run that failed more tests than this was broken as a whole, and says nothing about one test.
NODE = re.compile(r"(tests/[\w/]+\.py)::(\w+)")


def read_failed(directory):
    """The (file, test) pairs in the lists of failed tests below this directory, which has a folder for each run. The
    lists come from pull requests, so anything that does not look like a test is ignored."""
    found = defaultdict(set)
    for path in sorted(Path(directory).rglob("failed-nodeids-*.txt")) if directory else ():
        try:
            with path.open(encoding="utf-8", errors="replace") as file:
                found[path.relative_to(directory).parts[0]].update(NODE.findall(file.read(1_000_000)))
        except OSError as error:
            print(f"::warning::Ignored a list of failed tests: {type(error).__name__}")
    return {test for tests in found.values() if len(tests) <= BROAD_FAILURE for test in tests}


def parsed(source):
    """The syntax tree, or None for a file that only pytest can judge."""
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


def counted(tree):
    """The module-level functions and classes whose number of cases can be read from the source."""
    constants = {node.targets[0].id: node.value for node in tree.body
                 if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}

    def listed(call):
        values = call.args[1] if len(call.args) > 1 else None
        values = constants.get(values.id) if isinstance(values, ast.Name) else values
        return isinstance(values, (ast.List, ast.Tuple, ast.Set)) and not any(isinstance(item, ast.Starred) for item in values.elts)

    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and all(listed(call) for call in ast.walk(node) if isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute) and call.func.attr == "parametrize")}


def test_seconds(path, source, tree, names, history, expected):
    """The expected seconds of each named test, or of the whole file under None. A test without a record gets the
    planner's estimate, or no limit when its number of cases is unknown: it may be thousands."""
    record = history["files"].get(path)
    items = record.get("items", {}) if record else {}
    if record and not names:
        return {None: record["seconds"]}
    if record and not items:
        return dict.fromkeys(names, record["seconds"] / len(names))
    missing = [name for name in names or () if name not in items]
    if names and not missing:
        return items
    guess = (estimate_unrecorded(source, expected(path), expected.case_seconds(path)) or {}).get("items", {})
    known = counted(tree) if missing else ()
    return {**items, **{name: guess.get(name, math.inf) if name in known else math.inf for name in missing}, None: math.inf}


def choose(selection, changed, edited, failed, repository, history, words, seconds):
    """Map files to the seconds of each of their chosen tests, or of the whole file under None, within these seconds.

    edited holds the words of the changed lines outside the tests. Only pytest can list the tests of some files: these are
    chosen whole."""
    expected = durations(history)
    sources = [path for path in changed if path not in repository.tests]
    named = {f"test_{Path(source).stem}" for source in sources}
    distances = repository.distances([path for path in sources if path.endswith(".py")])
    shared = Counter(word for path in selection for word in repository.words(path) & edited)
    weight = {word: math.log(len(selection) / count) ** 2 for word, count in shared.items() if count <= len(selection) / 10}
    tests = []
    for path in selection:
        source, distance = repository.text[path], distances.get(path, 99)
        base = 1e6 * (path in changed) + 40 * (Path(path).stem in named) + 20 * (distance == 1) + 1 / (1 + distance)
        tree = parsed(source)
        names = item_names(tree) if tree else None
        nodes = {node.name: node for node in tree.body if hasattr(node, "name")} if names else {}
        if names is not None:  # Pytest cannot run a fixture by its name. A file without other tests has nothing to offer.
            names = [name for name in names if not _is_fixture_fn(nodes[name])]
            if not names:
                continue
        lengths = test_seconds(path, source, tree, names, history, expected)
        near, lines = repository.words(path) & weight.keys(), source.splitlines()
        for name in names or [None]:
            node = nodes[name] if name and near else None
            found = words("\n".join(lines[node.lineno - 1:node.end_lineno])) & near if node else ()
            tests.append((base + 8 * sum(weight[word] for word in found), lengths[name], path, name))
    # A longer test would set the length of the whole stage. It runs in the full suite.
    tests = [test for test in tests if test[1] <= SHARD_SECONDS]
    failed_files = {path for path, _ in failed}
    before = [test for test in tests if (test[2], test[3]) in failed or (test[3] is None and test[2] in failed_files)]
    chosen, room = defaultdict(dict), 0
    for candidates, share, score in ((before, FAILED_SHARE, lambda test: 1), (tests, 1 - FAILED_SHARE, lambda test: test[0])):
        room += share * seconds
        for test in sorted(candidates, key=lambda test: (-score(test) / math.sqrt(test[1] + 1), test[2], test[3] or "")):
            _, length, path, name = test
            need = length + (0 if path in chosen else FILE_SECONDS)
            if need <= room and name not in chosen.get(path, ()):
                chosen[path][name] = length
                room -= need
    return dict(chosen)


def plan(minutes, selection, changed, edited, failed_before, repository, history, words, cores):
    """The shards of the first stage, each with the bucket that says how to run it. There are none when the minutes buy none."""
    shards = minutes * 60 / (START_SECONDS + SECONDS_PER_PLANNED * SHARD_SECONDS)
    if not round(shards):
        return []
    chosen = choose(selection, changed, edited, read_failed(failed_before), repository, history, words,
                    shards * SHARD_SECONDS * cores)
    needs, units = repository.needs(history), {"tests": [], "browser": []}
    for path, tests in sorted(chosen.items()):
        browser = is_browser(path)
        postgres, web = needs(path)
        postgres = postgres or source_needs_postgres(repository.text[path], path=path, read=needs._pg_read,
                                                     _cache=needs._pg_cache, _fast=not browser)
        pieces = [{"args": [path if name is None else f"{path}::{name}"], "seconds": length} for name, length in tests.items()]
        # A file's tests stay together, because each shard that opens the file pays for it. Only a long file is divided.
        for part in pack(pieces, min(len(pieces), math.ceil(sum(tests.values()) / (SHARD_SECONDS * cores / 2)) or 1)):
            units["browser" if browser else "tests"].append({
                "args": [argument for piece in part for argument in piece["args"]], "depth": "full", "postgres": postgres,
                "web": web or browser, "seconds": sum(piece["seconds"] for piece in part) + FILE_SECONDS,
                "longest": max(piece["seconds"] for piece in part)})
    totals = [sum(unit["seconds"] for unit in units[bucket]) for bucket in units]
    counts = allocate(totals, worker_count(sum(totals), round(shards), SHARD_SECONDS, cores))
    return [{**shard, "bucket": bucket} for bucket, count in zip(units, counts, strict=True)
            for shard in shard_bucket(units[bucket], count)]
