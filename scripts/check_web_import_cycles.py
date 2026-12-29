#!/usr/bin/env python3
"""Fail the web build when the compiled client gains a static import cycle (issue 2033).

Within a cycle, a module can run before the modules it imports have set their exports, so a load-time constant read
from one of them can be undefined. The check reads the compiled modules, where TypeScript has already dropped imports
used only for types, and follows only static `import`/`export … from` edges (a dynamic `import()` loads later).
Each cycle already on main is pinned in KNOWN by its exact members: a module joining or leaving one, or a new cycle,
fails until the change removes the cycle or a reviewed change updates the pin. The print presets stay outside KNOWN.
"""
from __future__ import annotations

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.web_assets import COMPILED, WEB, bundle_directory  # noqa: E402

# A top-level static import or re-export of a sibling module, possibly over several lines.
# Either quote, as tsc keeps the source's; the clause before `from` stops at `=`, `(`, `)` or a backtick, so a later
# line in a declaration or call never reads as one.
STATIC_IMPORT = re.compile(
    r"^[ \t]*(?:import|export)\b(?:[^'\"`;=()]*?\bfrom)?[ \t\r\n]*(?P<q>['\"])\./(?P<target>[\w-]+)\.js(?P=q)", re.M)

# ponytail: the cycles already on main when this check landed; shrink them as modules leave, never grow them.
KNOWN: tuple[frozenset[str], ...] = (
    frozenset("""
        api config_kinds date_picker dom double_booking findings picker stale_bundle table_menu terms
    """.split()),
    frozenset("""
        bulk_children form_facts record_text rule_words table_view tags
    """.split()),
    frozenset("""
        fix_list groups_view
    """.split()),
    frozenset("""
        planner_week schedule
    """.split()),
    frozenset("""
        rule_catalogue rules_pack rules_tree
    """.split()),
    frozenset("""
        person_facts person_profile
    """.split()),
)


def graph(assets: Path) -> dict[str, set[str]]:
    modules = {path.stem: path for path in assets.glob("*.js")}
    return {name: {match["target"] for match in STATIC_IMPORT.finditer(path.read_text(encoding="utf-8"))
                   if match["target"] in modules}
            for name, path in modules.items()}


def cycles(edges: dict[str, set[str]]) -> list[frozenset[str]]:
    """Strongly connected components with more than one module or a self-import (iterative Tarjan)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[frozenset[str]] = []
    for root in sorted(edges):
        if root in index:
            continue
        work = [(root, iter(sorted(edges[root])))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, targets = work[-1]
            for target in targets:
                if target not in index:
                    index[target] = low[target] = len(index)
                    stack.append(target)
                    on_stack.add(target)
                    work.append((target, iter(sorted(edges[target]))))
                    break
                if target in on_stack:
                    low[node] = min(low[node], index[target])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    members = set()
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        members.add(member)
                        if member == node:
                            break
                    if len(members) > 1 or node in edges[node]:
                        found.append(frozenset(members))
    return sorted(found, key=sorted)


def built_assets(dist: Path | None = None) -> Path | None:
    """Return the built bundle when the compiled-module cache is unavailable.

    ``bundle_directory`` reads ``dist/index.html`` to discover the bundle hash. A clean checkout has no index yet,
    so check that prerequisite first and let the caller report an actionable build error instead of exposing a
    ``FileNotFoundError`` traceback.
    """
    dist = WEB if dist is None else dist
    assets = dist / "assets"
    if (assets / "app.js").is_file():
        return assets
    if not (dist / "index.html").is_file():
        return None
    try:
        return bundle_directory(dist)
    except (FileNotFoundError, ValueError):
        return None


def findings(assets: Path, known: tuple[frozenset[str], ...] = KNOWN) -> list[str]:
    if not any(assets.glob("*.js")):
        return [f"{assets}: no compiled modules; run the web build first"]
    current = cycles(graph(assets))
    out = [f"new import cycle: {', '.join(sorted(cycle))}; break it, or a reviewed change pins it in KNOWN"
           for cycle in current if cycle not in known]
    out += [f"pinned import cycle changed or gone: {', '.join(sorted(cycle))}; update KNOWN to the cycle printed above"
            for cycle in known if cycle not in current]
    return out


def outdated(modules: Path, sources: Path) -> bool:
    """A source changed after the last build, which stamps complete.sha256 at its end. CI writes generated.ts again after
    the build; the contracts check guards that file."""
    built = modules.parent / "complete.sha256"
    return built.is_file() and any(path.stat().st_mtime > built.stat().st_mtime for path in sources.rglob("*.ts")
                                   if path.name != "generated.ts")


def main() -> int:
    explicit = len(sys.argv) > 1
    modules = Path(sys.argv[1]) if explicit else ROOT / COMPILED
    if explicit or modules.exists():
        stale = not explicit and outdated(modules, ROOT / "apps/web/src")
        errors = ["compiled modules older than the sources: build first"] if stale else findings(modules)
    else:
        assets = built_assets(ROOT / "apps/web/dist")
        errors = findings(assets) if assets is not None else [
            f"{ROOT / 'apps/web/dist'}: web build output is missing; run the web build first"
        ]
    if errors:
        print("Web import-cycle check failed:", file=sys.stderr)
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Web import-cycle check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
