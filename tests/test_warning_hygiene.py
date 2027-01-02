"""Regression guards for high-volume SQLAlchemy and deprecation warning fixes."""
from datetime import date
import threading
from types import SimpleNamespace as NS
import warnings

import pytest
from _pytest.config import parse_warning_filter
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SADeprecationWarning, SAWarning
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import lambdas

from apps.api import models as m
from apps.api.services.workspace_access import _workspace_graph_criteria
from apps.worker import main as worker


@pytest.mark.integration
def test_workspace_graph_criteria_preserves_visibility_without_json_deprecation_warnings():
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            org = m.Organisation(id="org-1", name="Synthetic Org", timezone="UTC")
            dept = m.Department(id="dept-1", organisation_id=org.id, name="Synthetic Dept")
            owner = m.Identity(id="id-owner", issuer="synthetic", subject="owner", display_name="Owner")
            other = m.Identity(id="id-other", issuer="synthetic", subject="other", display_name="Other")
            shared_ws = m.Workspace(id="ws-shared", department_id=dept.id, name="Shared",
                                    starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                                    created_by=owner.id, last_edited_by=owner.id)
            private_ws = m.Workspace(id="ws-private", department_id=dept.id, name="Private",
                                     starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                                     created_by=owner.id, last_edited_by=owner.id)
            db.add_all([org, dept, owner, other, shared_ws, private_ws])
            db.flush()
            shared_access = m.WorkspaceAccessVersion(
                id="acc-shared", workspace_id=shared_ws.id, visibility="shared", purpose="integrated",
                actor_id=owner.id, reason="Shared fixture",
            )
            private_access = m.WorkspaceAccessVersion(
                id="acc-private", workspace_id=private_ws.id, visibility="private", purpose="sandbox",
                actor_id=owner.id, reason="Private fixture",
            )
            db.add_all([shared_access, private_access])
            db.flush()
            shared_ws.access_version_id = shared_access.id
            private_ws.access_version_id = private_access.id
            db.add_all([
                m.Policy(id="pol-dept", department_id=dept.id, name="Dept", kind="min_rest",
                         definition={}, starts_on=date(2026, 10, 1), status="active", active=True,
                         owner="Department", source="synthetic", created_by=owner.id),
                m.Policy(id="pol-shared", department_id=dept.id, name="Shared", kind="min_rest",
                         definition={"workspace_id": shared_ws.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=owner.id),
                m.Policy(id="pol-private", department_id=dept.id, name="Private", kind="min_rest",
                         definition={"workspace_id": private_ws.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=owner.id),
                m.DefinitionHistory(id="hist-dept", department_id=dept.id, kind="policy", object_id="pol-dept",
                                    object_revision=1, snapshot={"definition": {}}, actor_id=owner.id, reason="seed"),
                m.DefinitionHistory(id="hist-shared", department_id=dept.id, kind="policy", object_id="pol-shared",
                                    object_revision=1, snapshot={"workspace_id": shared_ws.id, "definition": {}},
                                    actor_id=owner.id, reason="seed"),
                m.DefinitionHistory(id="hist-private-top", department_id=dept.id, kind="policy",
                                    object_id="pol-private", object_revision=1,
                                    snapshot={"workspace_id": private_ws.id, "definition": {}},
                                    actor_id=owner.id, reason="seed"),
                m.DefinitionHistory(id="hist-private-nested", department_id=dept.id, kind="policy",
                                    object_id="pol-private", object_revision=2,
                                    snapshot={"definition": {"workspace_id": private_ws.id}},
                                    actor_id=owner.id, reason="seed"),
            ])
            db.commit()

        PolicyAlias = aliased(m.Policy)
        HistoryAlias = aliased(m.DefinitionHistory)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with Session(engine) as db:
                cases = [
                    ("id-owner", True, {"pol-dept", "pol-shared", "pol-private"},
                     {"hist-dept", "hist-shared", "hist-private-top", "hist-private-nested"}),
                    ("id-other", True, {"pol-dept", "pol-shared"}, {"hist-dept", "hist-shared"}),
                    ("id-owner", False, {"pol-dept", "pol-shared"}, {"hist-dept", "hist-shared"}),
                    ("id-owner", True, {"pol-dept", "pol-shared", "pol-private"},
                     {"hist-dept", "hist-shared", "hist-private-top", "hist-private-nested"}),
                ]
                for identity_id, planner, expected_policies, expected_history in cases:
                    criteria = _workspace_graph_criteria(identity_id, planner)
                    assert set(db.scalars(select(m.Policy.id).options(*criteria))) == expected_policies
                    assert set(db.scalars(select(PolicyAlias.id).options(*criteria))) == expected_policies
                    assert set(db.scalars(select(m.DefinitionHistory.id).options(*criteria))) == expected_history
                    assert set(db.scalars(select(HistoryAlias.id).options(*criteria))) == expected_history

        sa_deprecations = [w for w in caught if issubclass(w.category, SADeprecationWarning)]
        assert not sa_deprecations, [str(w.message) for w in sa_deprecations]
    finally:
        engine.dispose()


@pytest.mark.integration
def test_worker_describe_handles_missing_payload_ids_without_null_pk_warnings():
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    try:
        identity = NS(id="id-1", person_id=None)
        events = [
            NS(kind="returned", payload={}, event_key="returned:1", department_id="dept-1"),
            NS(kind="review", payload={"action": "submitted"}, event_key="review:1", department_id="dept-1"),
            NS(kind="swap", payload={}, event_key="swap:1:offered", department_id="dept-1"),
            NS(kind="self_approval", payload={"action": "workspace.approve"}, event_key="self:1", department_id="dept-1"),
        ]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with Session(engine) as db:
                for event in events:
                    title, message = worker.describe(db, event, None, identity)
                    assert isinstance(title, str) and isinstance(message, str)
        null_pk_warnings = [w for w in caught if issubclass(w.category, SAWarning)
                            and "fully NULL primary key" in str(w.message)]
        assert not null_pk_warnings, [str(w.message) for w in null_pk_warnings]
    finally:
        engine.dispose()


@pytest.mark.own_statements
@pytest.mark.integration
def test_workspace_graph_criteria_concurrent_cold_cache_never_leaks_private_drafts(tmp_path, monkeypatch):
    """Concurrent coordinators hitting cold SQLAlchemy lambda caches must never leak private-draft rows."""
    db_path = tmp_path / "concurrent-private.db"
    engine = create_engine(f"sqlite:///{db_path}")

    @event.listens_for(engine, "connect")
    def _fast_sqlite(connection, _record):
        connection.execute("PRAGMA synchronous=OFF")

    m.Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            org = m.Organisation(id="org-1", name="Synthetic Org", timezone="UTC")
            dept = m.Department(id="dept-1", organisation_id=org.id, name="Synthetic Dept")
            coord_a = m.Identity(id="coord-a", issuer="synthetic", subject="coord-a", display_name="Coord A")
            coord_b = m.Identity(id="coord-b", issuer="synthetic", subject="coord-b", display_name="Coord B")
            coord_c = m.Identity(id="coord-c", issuer="synthetic", subject="coord-c", display_name="Coord C")
            ws_shared = m.Workspace(id="ws-shared", department_id=dept.id, name="Shared",
                                    starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                                    created_by=coord_a.id, last_edited_by=coord_a.id)
            ws_a = m.Workspace(id="ws-priv-a", department_id=dept.id, name="Private A",
                               starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                               created_by=coord_a.id, last_edited_by=coord_a.id)
            ws_b = m.Workspace(id="ws-priv-b", department_id=dept.id, name="Private B",
                               starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                               created_by=coord_b.id, last_edited_by=coord_b.id)
            db.add_all([org, dept, coord_a, coord_b, coord_c, ws_shared, ws_a, ws_b])
            db.flush()
            acc_shared = m.WorkspaceAccessVersion(
                id="acc-shared", workspace_id=ws_shared.id, visibility="shared", purpose="integrated",
                actor_id=coord_a.id, reason="Shared fixture",
            )
            acc_a = m.WorkspaceAccessVersion(
                id="acc-a", workspace_id=ws_a.id, visibility="private", purpose="sandbox",
                actor_id=coord_a.id, reason="Private A fixture",
            )
            acc_b = m.WorkspaceAccessVersion(
                id="acc-b", workspace_id=ws_b.id, visibility="private", purpose="sandbox",
                actor_id=coord_b.id, reason="Private B fixture",
            )
            db.add_all([acc_shared, acc_a, acc_b])
            db.flush()
            ws_shared.access_version_id = acc_shared.id
            ws_a.access_version_id = acc_a.id
            ws_b.access_version_id = acc_b.id
            db.add_all([
                m.Policy(id="pol-shared", department_id=dept.id, name="Shared", kind="min_rest",
                         definition={"workspace_id": ws_shared.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=coord_a.id),
                m.Policy(id="pol-priv-a", department_id=dept.id, name="Private A", kind="min_rest",
                         definition={"workspace_id": ws_a.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=coord_a.id),
                m.Policy(id="pol-priv-b", department_id=dept.id, name="Private B", kind="min_rest",
                         definition={"workspace_id": ws_b.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=coord_b.id),
                m.DefinitionHistory(id="hist-shared", department_id=dept.id, kind="policy", object_id="pol-shared",
                                    object_revision=1, snapshot={"workspace_id": ws_shared.id, "definition": {}},
                                    actor_id=coord_a.id, reason="seed"),
                m.DefinitionHistory(id="hist-priv-a", department_id=dept.id, kind="policy", object_id="pol-priv-a",
                                    object_revision=1, snapshot={"workspace_id": ws_a.id, "definition": {}},
                                    actor_id=coord_a.id, reason="seed"),
                m.DefinitionHistory(id="hist-priv-b", department_id=dept.id, kind="policy", object_id="pol-priv-b",
                                    object_revision=1, snapshot={"definition": {"workspace_id": ws_b.id}},
                                    actor_id=coord_b.id, reason="seed"),
            ])
            db.commit()

        def actor_for(identity_id):
            return NS(identity_id=identity_id, permits=lambda role: role == "coordinator")

        # Deterministically force both racing threads to observe a cold lambda_cache miss
        # before either acquires AnalyzedCode._generation_mutex (reproducing sql/lambdas.py:280-281).
        gate_box = [None]

        class RacingLambdaCache(dict):
            def get(self, key, default=None):
                value = super().get(key, default)
                if value is None:
                    current = gate_box[0]
                    if current is not None:
                        try:
                            current.wait(timeout=2)
                        except threading.BrokenBarrierError:
                            pass
                return value

        monkeypatch.setattr(lambdas, "_closure_per_cache_key", RacingLambdaCache())

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for _ in range(10):
                for query_kind, model, expected in (
                    ("policy", m.Policy, {"coord-a": {"pol-shared", "pol-priv-a"},
                                          "coord-b": {"pol-shared", "pol-priv-b"},
                                          "coord-c": {"pol-shared"}}),
                    ("history", m.DefinitionHistory, {"coord-a": {"hist-shared", "hist-priv-a"},
                                                      "coord-b": {"hist-shared", "hist-priv-b"},
                                                      "coord-c": {"hist-shared"}}),
                ):
                    lambdas._closure_per_cache_key.clear()
                    lambdas.AnalyzedCode._fns.clear()
                    engine._compiled_cache.clear()
                    gate_box[0] = threading.Barrier(2)
                    results = {}
                    errors = []

                    def run_reader(identity_id):
                        try:
                            with Session(engine) as db:
                                db.info["workspace_actor"] = actor_for(identity_id)
                                results[identity_id] = set(db.scalars(select(model.id)))
                        except BaseException as exc:
                            errors.append(exc)

                    t_a = threading.Thread(target=run_reader, args=("coord-a",))
                    t_b = threading.Thread(target=run_reader, args=("coord-b",))
                    t_a.start()
                    t_b.start()
                    t_a.join()
                    t_b.join()
                    gate_box[0] = None
                    assert not errors, errors
                    assert results["coord-a"] == expected["coord-a"], (query_kind, results)
                    assert results["coord-b"] == expected["coord-b"], (query_kind, results)

                    # Third coordinator must never observe either private draft via a poisoned compiled cache.
                    with Session(engine) as db:
                        db.info["workspace_actor"] = actor_for("coord-c")
                        observed = set(db.scalars(select(model.id)))
                    assert observed == expected["coord-c"], (query_kind, observed)

                    # Also verify both execution orders after racing criteria construction directly.
                    lambdas._closure_per_cache_key.clear()
                    lambdas.AnalyzedCode._fns.clear()
                    engine._compiled_cache.clear()
                    gate_box[0] = threading.Barrier(2)
                    built = {}

                    def build_criteria(identity_id):
                        try:
                            built[identity_id] = _workspace_graph_criteria(identity_id, True)
                        except BaseException as exc:
                            errors.append(exc)

                    b_a = threading.Thread(target=build_criteria, args=("coord-a",))
                    b_b = threading.Thread(target=build_criteria, args=("coord-b",))
                    b_a.start()
                    b_b.start()
                    b_a.join()
                    b_b.join()
                    gate_box[0] = None
                    assert not errors, errors
                    for first, second in (("coord-a", "coord-b"), ("coord-b", "coord-a")):
                        engine._compiled_cache.clear()
                        with Session(engine) as db:
                            r_first = set(db.scalars(select(model.id).options(*built[first])))
                            r_second = set(db.scalars(select(model.id).options(*built[second])))
                            r_third = set(db.scalars(select(model.id).options(*_workspace_graph_criteria("coord-c", True))))
                        assert r_first == expected[first], (query_kind, first, r_first)
                        assert r_second == expected[second], (query_kind, second, r_second)
                        assert r_third == expected["coord-c"], (query_kind, "coord-c", r_third)

        sa_deprecations = [w for w in caught if issubclass(w.category, SADeprecationWarning)]
        assert not sa_deprecations, [str(w.message) for w in sa_deprecations]
    finally:
        engine.dispose()


@pytest.fixture
def configured_filters(pytestconfig):
    """Only the filters in pyproject.toml, applied as pytest applies them."""
    with warnings.catch_warnings():
        warnings.resetwarnings()
        for line in pytestconfig.getini("filterwarnings"):
            warnings.filterwarnings(*parse_warning_filter(line, escape=False))
        yield


@pytest.mark.unit
@pytest.mark.parametrize("module", ["apps.api.services.workspace_access", "apps.worker.main", "packages.domain.solver",
                                    "scripts.manage"])
@pytest.mark.parametrize("category", [DeprecationWarning, PendingDeprecationWarning, SADeprecationWarning, SAWarning])
def test_the_first_deprecation_or_sqlalchemy_warning_from_our_code_fails_its_test(configured_filters, module, category):
    # The messages the filters allow elsewhere are no excuse in our own code.
    for message in ("synthetic", "Skipped unsupported reflection of expression-based index uq_synthetic",
                    "Can't validate argument 'dialect_options'; can't locate any SQLAlchemy dialect named 'dialect'"):
        with pytest.raises(category):
            warnings.warn_explicit(message, category, "synthetic.py", 1, module=module, registry={})


@pytest.mark.unit
@pytest.mark.parametrize("module", ["sqlalchemy.engine.default", "0054_tags_py", "tests.test_tags", "multiprocessing.popen_fork"])
def test_warnings_from_other_code_are_not_errors(configured_filters, module):
    with warnings.catch_warnings(record=True) as caught:
        warnings.warn_explicit("synthetic", DeprecationWarning, "synthetic.py", 1, module=module, registry={})
    assert len(caught) == 1
