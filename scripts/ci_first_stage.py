"""Choose the tests that run first in a full pull request run: the ones most likely to fail for this change.

The choice only orders work. ci_shard_tests.plan_shards() moves these tests out of the other shards and every test still
runs once, so a poor choice costs time and never coverage. Two fixed rules share the budget: tests that failed earlier in
this pull request, then tests that share the most with its changed lines. Standard library only, as in ci_select_tests.py."""
import ast
from collections import Counter, defaultdict
from functools import cache
import math
from pathlib import Path
import re

from scripts.ci_shard_tests import FIRST_FILE_SECONDS, FIRST_SHARD_SECONDS, durations, item_names

# What a shard costs besides its tests, and the time of a planned second of tests (1,600 shards, December 2026).
SHARD_START_SECONDS, SECONDS_PER_PLANNED = 70, 0.9
FAILED_SHARE = 0.3  # Of the budget. What one rule does not use goes to the next.
BROAD_FAILURE = 150  # A run that failed more tests than this was broken as a whole, and says nothing about one test.
NODE = re.compile(r"(tests/[\w/]+\.py)::(\w+)")


def budget(minutes):
    """The shards and the test seconds, over all cores, that these runner minutes pay for."""
    shards = minutes * 60 / (SHARD_START_SECONDS + SECONDS_PER_PLANNED * FIRST_SHARD_SECONDS)
    return round(shards), shards * FIRST_SHARD_SECONDS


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


@cache
def test_words(source, words):
    """The words of each module-level test function or class."""
    lines = source.splitlines()
    return {node.name: words("\n".join(lines[node.lineno - 1:node.end_lineno])) for node in ast.parse(source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


def choose(selection, changed, edited, failed, repository, history, words, seconds):
    """Map files to the names of their first tests, or to None for a whole file, within these test seconds.

    edited holds the words of the changed lines outside the tests. A file whose tests only pytest can list moves whole."""
    cost, records = durations(history), history["files"]
    sources = [path for path in changed if path not in repository.tests]
    named = {f"test_{Path(source).stem}" for source in sources}
    distances = repository.distances([path for path in sources if path.endswith(".py")])
    shared = Counter(word for path in selection for word in repository.words(path) & edited)
    weight = {word: math.log(len(selection) / count) ** 2 for word, count in shared.items() if count <= len(selection) / 10}
    tests = []
    for path in selection:
        distance = distances.get(path, 99)
        base = 1e6 * (path in changed) + 40 * (Path(path).stem in named) + 20 * (distance == 1) + 1 / (1 + distance)
        names = item_names(repository.text[path])
        if not names:
            tests.append((base, cost(path), path, None))
            continue
        items = records.get(path, {}).get("items", {})
        typical = sorted(items.values())[len(items) // 2] if items else cost(path) / len(names)
        found = test_words(repository.text[path], words) if repository.words(path) & weight.keys() else {}
        tests += [(base + 8 * sum(weight[word] for word in found.get(name, frozenset()) & weight.keys()),
                   items.get(name, typical), path, name) for name in names]
    # A test longer than a shard's share would set the length of the whole stage.
    tests = [test for test in tests if test[1] <= FIRST_SHARD_SECONDS]
    failed_files = {path for path, _ in failed}
    before = [test for test in tests if (test[2], test[3]) in failed or (test[3] is None and test[2] in failed_files)]
    chosen, room = defaultdict(set), 0
    for candidates, share, score in ((before, FAILED_SHARE, lambda test: 1), (tests, 1 - FAILED_SHARE, lambda test: test[0])):
        room += share * seconds
        for test in sorted(candidates, key=lambda test: (-score(test) / math.sqrt(test[1] + 1), test[2], test[3] or "")):
            _, length, path, name = test
            need = length + (0 if path in chosen else FIRST_FILE_SECONDS)
            if need <= room and name not in chosen.get(path, ()):
                chosen[path].add(name)
                room -= need
    return {path: None if names == {None} else names for path, names in chosen.items()}
