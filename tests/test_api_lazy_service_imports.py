"""Regression guard: importing apps.api.main and running create_app() must not eagerly load route-only services.

Eager service imports and startup hooks in apps/api/main.py poison test-selection history across every browser and API
test that boots create_app(). Startup validation (such as an invalid ROTA_AGENT_CLIENTS_FILE) must still fail closed.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]

DEFERRED_SERVICES = (
    "apps.api.agent_transport",
    "apps.api.commands",
    "apps.api.oidc",
    "apps.api.snapshots",
    "apps.api.services.access",
    "apps.api.services.agent_clients",
    "apps.api.services.agent_oauth",
    "apps.api.services.approved_rules",
    "apps.api.services.auth_configuration",
    "apps.api.services.availability",
    "apps.api.services.availability_patterns",
    "apps.api.services.collection_filters",
    "apps.api.services.duty_types",
    "apps.api.services.feature_flags",
    "apps.api.services.home",
    "apps.api.services.independence",
    "apps.api.services.job_slots",
    "apps.api.services.leave_disclosure",
    "apps.api.services.monitors",
    "apps.api.services.notifications",
    "apps.api.services.operations",
    "apps.api.services.planner_tools",
    "apps.api.services.planning",
    "apps.api.services.policies",
    "apps.api.services.read_projection_warming",
    "apps.api.services.reviews",
    "apps.api.services.schedule",
    "apps.api.services.swaps",
    "apps.api.services.table_views",
    "apps.api.services.workspace_access",
    "apps.api.services.workspace_detail",
)

DEFERRED_DOMAIN_MODULES = (
    "packages.domain.reports",
    "packages.domain.schedule_export",
    "packages.domain.solver_rules",
    "packages.domain.validation",
)


def _probe_import_and_create_app():
    script = """
import json, os, pathlib, sys
root = str(pathlib.Path.cwd()) + os.sep
create_app_hits = set()
def cb(code, _offset):
    if code.co_flags & 0x1:
        fn = code.co_filename
        if fn.startswith(root):
            rel = fn[len(root):].replace(os.sep, "/")
            if rel.startswith("apps/api/services/") or rel == "apps/api/agent_transport.py":
                create_app_hits.add(rel)
    return sys.monitoring.DISABLE

from apps.api.main import create_app
from apps.api.settings import Settings

tool = next(t for t in (3, 4) if sys.monitoring.get_tool(t) is None)
sys.monitoring.use_tool_id(tool, "lazy-import-guard")
sys.monitoring.register_callback(tool, sys.monitoring.events.PY_START, cb)
sys.monitoring.set_events(tool, sys.monitoring.events.PY_START)
try:
    create_app(Settings(environment="test", database_url="sqlite:///:memory:"))
finally:
    sys.monitoring.set_events(tool, 0)
    sys.monitoring.free_tool_id(tool)

print(json.dumps({
    "modules": sorted(m for m in sys.modules if m.startswith(("apps.api.", "packages.domain."))),
    "create_app_service_hits": sorted(create_app_hits),
}))
"""
    env = {**os.environ, "ROTA_ENV": "test", "ROTA_DATABASE_URL": "sqlite:///:memory:"}
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout.splitlines()[-1])


def test_create_app_defers_non_startup_service_and_domain_imports():
    result = _probe_import_and_create_app()
    loaded = set(result["modules"])
    eager_services = sorted(set(DEFERRED_SERVICES) & loaded)
    eager_domain = sorted(set(DEFERRED_DOMAIN_MODULES) & loaded)
    assert not eager_services, f"Route-only services were eagerly imported on create_app(): {eager_services}"
    assert not eager_domain, f"Heavy domain modules were eagerly imported on create_app(): {eager_domain}"
    assert result["create_app_service_hits"] == [], (
        f"create_app() executed service functions on generic startup: {result['create_app_service_hits']}"
    )


def test_create_app_still_validates_configured_agent_clients_file_at_startup(tmp_path):
    from apps.api.main import create_app
    from apps.api.settings import Settings

    invalid = tmp_path / "invalid-agent-clients.json"
    invalid.write_text("{not-json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Invalid registered agent clients configuration"):
        create_app(Settings(environment="test", database_url="sqlite:///:memory:", agent_clients_file=str(invalid)))
