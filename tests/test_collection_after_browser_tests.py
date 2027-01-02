"""The one garbage collection after each browser test (conftest.pytest_runtest_protocol), in a real pytest run."""
import os
import re
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPORTS = '''
import pytest


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    """As pytest-timeout: the time limit of a test ends here. This plugin loads later, so it would be the outer one."""
    result = yield
    print("\\nLIMIT OVER", item.name, flush=True)
    return result


def pytest_runtest_logreport(report):
    print("\\nREPORT", report.nodeid.split("::")[1], report.when, flush=True)
'''
RUN = '''
import gc
import weakref
import pytest
from tests.conftest import hold_collections

kept, left_open, seconds = [], [], {}


class Snapshot(dict):
    pass


def cyclic():
    snapshot = Snapshot()
    snapshot["self"] = snapshot
    return snapshot


@pytest.fixture
def app():
    """As the browser fixture: collection is held, and pytest itself holds what the fixture returns."""
    hold_collections()
    app = cyclic()
    kept.append(weakref.ref(app))
    return app


def test_it_is_alive_during_its_test(app):
    gc.collect()
    assert kept[0]() is app


def test_it_fails_with_its_own_error(app):
    left_open.append(cyclic())  # as a page that somebody still holds
    assert False, "the error of the test itself"


def test_the_next_one_after_a_failure(app):
    assert kept[0]() is None and gc.isenabled() is False


def test_all_are_gone_and_what_is_held_is_not():
    assert [ref() for ref in kept] == [None, None, None] and gc.isenabled()
    assert left_open[0]["self"] is left_open[0]


def test_a_leak_after_earlier_collections_is_still_found():
    before = {id(o) for o in gc.get_objects() if type(o) is Snapshot}
    cyclic()
    assert len([o for o in gc.get_objects() if type(o) is Snapshot and id(o) not in before]) == 1
    gc.collect()
    assert not [o for o in gc.get_objects() if type(o) is Snapshot and id(o) not in before]


def test_the_collection_comes_last(app):
    real = gc.collect

    def noted():
        gc.collect = real
        print("COLLECTED", flush=True)
        return real()
    gc.collect = noted
'''


def test_a_real_run_frees_each_test_and_keeps_its_result_and_its_time(tmp_path):
    (tmp_path / 'pyproject.toml').write_text('[tool.pytest.ini_options]\nmarkers = ["unit: ", "integration: "]\n', encoding='utf-8')
    (tmp_path / 'conftest.py').write_text(REPORTS, encoding='utf-8')
    (tmp_path / 'test_run.py').write_text(RUN, encoding='utf-8')
    done = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'tests.conftest', '-p', 'no:cacheprovider', '-s',
                           '--rootdir', str(tmp_path), str(tmp_path / 'test_run.py')], cwd=ROOT, capture_output=True, text=True, timeout=120,
                          env={**os.environ, 'PYTHONPATH': str(ROOT)})
    out = done.stdout + done.stderr
    assert '1 failed, 5 passed' in out, out[-3000:]
    assert 'AssertionError: the error of the test itself' in out and 'INTERNALERROR' not in out
    # A phase is reported once its time has been taken: no phase of a test, nor its time limit, holds the collection.
    assert re.findall(r'^(?:REPORT test_the_collection_comes_last .*|LIMIT OVER test_the_collection_comes_last|COLLECTED)$', out, re.M) == [
        *(f'REPORT test_the_collection_comes_last {phase}' for phase in ('setup', 'call', 'teardown')),
        'LIMIT OVER test_the_collection_comes_last', 'COLLECTED'], out[-3000:]
