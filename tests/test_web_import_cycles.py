"""The compiled client gains no static import cycle (scripts/check_web_import_cycles.py, issue 2033)."""
import os

from scripts import check_web_import_cycles
from scripts.check_web_import_cycles import COMPILED, KNOWN, built_assets, cycles, findings, graph


def modules(folder, sources):
    for name, text in sources.items():
        (folder / f"{name}.js").write_text(text, encoding="utf-8")
    return folder


def test_the_current_client_has_only_the_pinned_cycles(client_modules):
    assert findings(client_modules) == []
    # Load-time constants in the print presets are safe only while the presets stay outside every cycle.
    assert all("print_presets" not in cycle for cycle in KNOWN)


def test_the_check_catches_a_new_cycle_and_ignores_type_and_dynamic_imports(tmp_path):
    folder = modules(tmp_path, {
        "a": "import { b } from './b.js';\nexport const a = 1;\n",
        "b": "import {\n    c,\n} from './c.js';\nexport { b } from './d.js';\n",
        "c": "export * from './a.js';\nconst later = () => import('./e.js');\n",
        "d": "export const b = 2;\n",
        "e": "import './e.js';\n",
        "f": "const text = \"import { a } from './a.js'\";\n",
    })
    assert graph(folder) == {"a": {"b"}, "b": {"c", "d"}, "c": {"a"}, "d": set(), "e": {"e"}, "f": set()}
    assert cycles(graph(folder)) == [frozenset("abc"), frozenset("e")]
    found = findings(folder, known=(frozenset("e"),))
    assert len(found) == 1 and found[0].startswith("new import cycle: a, b, c")


def test_double_quoted_imports_and_re_exports_count_as_edges(tmp_path):
    folder = modules(tmp_path, {
        "a": 'import { b } from "./b.js";\r\nexport const a = 1;\r\n',
        "b": 'export * from "./c.js";\n',
        "c": 'export {\n    a,\n} from "./a.js";\nimport "./d.js";\n',
        "d": 'export const d = "./a.js";\nexport function f(from) {\n    return from;\n}\n"./a.js";\n',
        "e": "import { a } from \"./a.js';\n",
    })
    assert graph(folder) == {"a": {"b"}, "b": {"c"}, "c": {"a", "d"}, "d": set(), "e": set()}
    assert cycles(graph(folder)) == [frozenset("abc")]


def test_a_pinned_cycle_that_changes_must_be_repinned(tmp_path):
    folder = modules(tmp_path, {"a": "import './b.js';\n", "b": "import './a.js';\n", "c": "export const c = 3;\n"})
    assert findings(folder, known=(frozenset("ab"),)) == []
    (folder / "c.js").write_text("import './a.js';\n", encoding="utf-8")
    (folder / "b.js").write_text("import './a.js';\nimport './c.js';\n", encoding="utf-8")
    found = findings(folder, known=(frozenset("ab"),))
    assert [line.split(":")[0] for line in found] == ["new import cycle", "pinned import cycle changed or gone"]


def test_an_empty_folder_is_a_finding_not_a_pass(tmp_path):
    assert findings(tmp_path) == [f"{tmp_path}: no compiled modules; run the web build first"]


def test_clean_checkout_fails_closed_before_bundle_directory_reads_missing_index(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_web_import_cycles, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["check"])

    assert built_assets(tmp_path / "apps/web/dist") is None
    assert check_web_import_cycles.main() == 1

    error = capsys.readouterr().err
    assert "Traceback" not in error
    assert "run the web build first" in error
    assert str(tmp_path / "apps/web/dist") in error


def test_modules_older_than_a_source_are_no_pass(tmp_path, monkeypatch, capsys):
    folder, sources = tmp_path / COMPILED, tmp_path / "apps/web/src"
    folder.mkdir(parents=True)
    sources.mkdir(parents=True)
    modules(folder, {"a": "export const a = 1;\n"})
    # tsc leaves an unchanged module as it was, so the end of the build counts; CI writes generated.ts again after it.
    for path, time in ((folder / "a.js", 100), (sources / "a.ts", 200), (folder.parent / "complete.sha256", 300), (sources / "generated.ts", 400)):
        path.touch()
        os.utime(path, (time, time))
    monkeypatch.setattr(check_web_import_cycles, "ROOT", tmp_path)
    monkeypatch.setattr(check_web_import_cycles.findings, "__defaults__", ((),))
    monkeypatch.setattr("sys.argv", ["check"])
    assert check_web_import_cycles.main() == 0
    os.utime(sources / "a.ts", (500, 500))
    assert check_web_import_cycles.main() == 1
    assert "compiled modules older than the sources: build first" in capsys.readouterr().err
