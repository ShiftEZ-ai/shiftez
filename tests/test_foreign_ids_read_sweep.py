"""An id of another department answers a read exactly like an id that does not exist.

Every GET route and query parameter of the running app is covered: a parameter that carries an id is probed with a real
record of another organisation, of a sibling department and with an unknown id, and the answers must agree in status, error
code and body. A new parameter that is neither probed nor listed as carrying no id fails the first test below.
What each role may read in its own department is test_api_get_role_privacy_sweep.py; writes have the command sweeps."""
import base64
from datetime import date
import json
import re
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.workspace_baselines import latest
from packages.contracts import schemas as s
from .api_command_cases import catalogue_rule
from .api_security_support import END, PERIOD, START, enumerate_routes, seed_security_world, shared_test_client, text_body
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS, quote_ids
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

WINDOW = {"starts_on": START, "ends_on": END}
# Query parameters that name no stored record, whatever the route.
NO_ID = set("""action active_only archived archived_only as_of at background boot bucket context context_before
    copy_starts_on counts_only current_only day days decided details diagnostic_index duty_day effective end ends_on entry_name events
    field fingerprint fold for_me format from full group group_by grouping hide hide_leave_types include include_archived
    include_colleagues include_evidence include_hidden include_history include_inactive include_trace include_unresolved
    include_warnings kind known layers layout
    level limit limits lines local metric mine mode month offset on once open_limit open_offset outcome page page_size pairing part partial
    people people_scope phase proof q remediation_type revision search search_options section self_approved sort sort_by
    sort_direction source source_family start starts_on state status table table_key time to tool trainees_only type undo_revision unread
    upcoming version view whole_day wire within before_at choice collection history code error evidence_hash cause_id identity
    organisation_limit organisation_search plan_revision subscription_revision""".split())


def tree(field):
    return lambda ident: json.dumps({"match": "all", "conditions": [{"field": field, "op": "any", "values": [ident]}]})


def filtered(field):
    return lambda ident: json.dumps({"conditions": json.loads(tree(field)(ident))})


def run(ident, places=2):
    """A place in folded audit history: a time and the event there, once for a page and twice for a run's two ends."""
    return base64.urlsafe_b64encode(json.dumps(["2026-10-05T00:00:00+00:00", ident] * (places // 2)).encode()).decode()


# (path, parameter) -> the kind of record it names, with how the id is written where that is not the plain id.
QUERY = {
    (s.BILLING_PLAN_QUOTE, "subscription_id"): "subscription_id",
    ("/api/accounting-calendars/effective", "slug"): "accounting_calendar_slug",
    ("/api/agent-calls", "grant_id"): "grant",
    ("/api/calendar", "workspace_id"): "workspace_id",
    ("/api/calendar", "programme_id"): "programme_id",
    ("/api/calendar", "category_id"): "category_id",
    ("/api/calendar", "person_id"): "person_id",
    ("/api/calendar", "service_id"): "service_id",
    ("/api/calendar", "location_id"): "location_id",
    ("/api/benchmark", "workspace"): "imported_workspace_id",
    ("/api/bulk/rows", "query"): ("person_id", lambda ident: json.dumps(
        {"selection": {"collection": "people", "include_ids": [ident]}, "limit": 1})),
    ("/api/conditions/catalogue", "workspace_id"): "workspace_id",
    ("/api/conditions/catalogue", "target_id"): "person_id",
    ("/api/date-sets/resolved", "set_id"): "date_set",
    ("/api/events", "workspace_id"): "workspace_id",
    ("/api/events", "job_id"): "job_id",
    ("/api/pulse", "workspace_id"): "workspace_id",
    ("/api/feedback", "duplicate_of"): "report_id",
    ("/api/jobs", "workspace_id"): "workspace_id",
    ("/api/jobs/{job_id}/evidence", "shift_id"): "shift_id",
    ("/api/people-picker", "workspace_id"): "other_workspace_id",
    ("/api/people-picker", "shift_id"): "draft_shift",
    ("/api/people/{person_id}/fairness", "workspace_id"): "workspace_id",
    ("/api/people/{person_id}/score", "workspace_id"): "other_workspace_id",
    ("/api/people/{person_id}/workload", "workspace_id"): "clear_workspace",
    ("/api/people/{person_id}/timeline", "workspace_id"): "other_workspace_id",
    ("/api/people/{person_id}/timeline", "filter"): ("category_id", filtered("category_ids")),
    ("/api/planning-groups", "group_id"): "group",
    ("/api/policies", "policy_id"): "policy_id",
    ("/api/policies/applies", "person_id"): "person_id",
    ("/api/policies/applies", "workspace_id"): "workspace_id",
    ("/api/policies/applies", "service_id"): "service_id",
    ("/api/policies/applies", "location_id"): "location_id",
    ("/api/policies/applies", "assignment_type_id"): "assignment_type_id",
    ("/api/policies/reach", "workspace_id"): "workspace_id",
    ("/api/policies/reach", "policy_id"): "policy_id",
    ("/api/policies/reach", "line_id"): "rule_line",
    ("/api/reports/{publication_id}", "person_id"): "person_id",
    ("/api/reports/{publication_id}", "service_id"): "service_id",
    ("/api/reports/{publication_id}", "service_ids"): "service_id",
    ("/api/requests/all", "id"): "local_leave_id",
    ("/api/requests/all", "person_id"): "person_id",
    ("/api/requests/all", "person_ids"): "person_id",
    ("/api/requests/all", "filter"): ("person_id", filtered("person_id")),
    ("/api/requests/overtime-eligibility", "person_id"): "person_id",
    ("/api/rotation-board", "programme_id"): "programme_id",
    ("/api/rules-explained", "workspace_id"): "other_workspace_id",
    ("/api/rules-explained", "baseline_id"): "baseline",
    ("/api/rules-explained", "rule_ids"): "policy_id",
    ("/api/rules/catalogue", "workspace_id"): "other_workspace_id",
    ("/api/rules/catalogue/{catalogue_id}/detail", "policy_id"): "catalogue_rule",
    ("/api/rules/catalogue/{catalogue_id}/detail", "line_id"): "rule_line",
    ("/api/rules/catalogue/{catalogue_id}/detail", "workspace_id"): "other_workspace_id",
    ("/api/rules/duty-staffing-proposals", "duty_type_id"): "assignment_type_id",
    ("/api/schedule/overlaps", "workspace_id"): "workspace_id",
    ("/api/schedule/overlaps", "base_publication_id"): "publication_id",
    ("/api/schedule/overlaps", "replaces_publication_id"): "publication_id",
    ("/api/schedule/sessions", "exclude"): "publication_id",
    ("/api/score-imports/template.xlsx", "workspace_id"): "workspace_id",
    ("/api/score-imports/template.xlsx", "publication_id"): "publication_id",
    ("/api/schedule/sessions", "session_id"): "shift_id",
    ("/api/schedule/sessions", "filter"): ("location_id", filtered("location_ids")),
    ("/api/schedule/days", "filter"): ("service_id", filtered("service_ids")),
    ("/api/search/references", "q"): "person_id",
    ("/api/settings/history", "cursor"): ("history", lambda ident: ident + "." * 7),
    ("/api/swaps", "person_id"): "person_id",
    ("/api/swaps/options", "assignment_id"): "assignment",
    ("/api/swaps/options", "swap_id"): "swap_id",
    ("/api/swaps/options", "recipient_id"): "peer_id",
    ("/api/time/resolve", "series_id"): "series_id",
    ("/api/timeline", "person_ids"): "person_id",
    ("/api/timeline", "workspace_id"): "other_workspace_id",
    ("/api/timeline", "eligible_workspace_id"): "workspace_id",
    ("/api/timeline", "filter"): ("programme_id", filtered("programme_ids")),
    ("/api/wishes", "person_id"): "person_id",
    ("/api/wishes", "workspace_id"): "workspace_id",
    ("/api/workspaces/{workspace_id}/compare", "other_id"): "other_workspace_id",
    ("/api/workspaces/{workspace_id}/fix-list", "group_version_id"): "group_version",
    ("/api/workspaces/{workspace_id}/fix-list/export", "group_version_id"): "group_version",
    ("/api/workspaces/{workspace_id}/summary", "group_version_id"): "group_version",
    ("/api/workspaces/{workspace_id}/parts", "shift_id"): "shift_id",
    ("/api/workspaces/{workspace_id}/quotas", "person_id"): "person_id",
    ("/api/workspaces/{workspace_id}/rules-explained", "who"): ("person_id", "person:{}".format),
    ("/api/workspaces/{workspace_id}/rules-explained", "where"): ("location_id", "location:{}".format),
    **{(f"/api/audit{end}", name): key for end in ("", ".csv", ".jsonl") for name, key in (
        ("actor_id", "actor"), ("person_id", "person_id"), ("target_id", "workspace_id"),
        ("filter", ("workspace_id", filtered("target_id"))))},
    ("/api/audit", "before_id"): "audit_event",
    ("/api/audit", "cursor"): ("audit_event", run),
    ("/api/audit", "run_id"): ("audit_event", lambda ident: run(ident, 4)),
    ("/api/operations", "filter"): ("job_id", filtered("id")),
    **{(f"/api/fairness/{name}", param): key for name, params in {
        "distribution": {"who": ("person_id", tree("person_ids")), "workspace_id": "workspace_id"},
        "goals": {"who": ("person_id", tree("person_ids")), "workspace_id": "workspace_id"},
        "exposure": {"rows": ("person_id", tree("person_ids")), "cols": ("person_id", tree("person_ids"))},
        "sessions": {"person_id": "person_id", "other_person_id": "peer_id", "workspace_id": "workspace_id"}}.items() for param, key in params.items()},
    **{(f"/api/fairness/{name}", param): key for name in ("distribution", "exposure", "sessions") for param, key in (
        ("assignment_type_ids", "assignment_type_id"), ("service_ids", "service_id"), ("location_ids", "location_id"))},
}
UNPROBED = {
    ("/api/console/overview", "after_id"): "Exclusive lower bound on the operator's organisation page; test_operator_console.py",
    ("/api/admin/branding/history", "before"): "A version of the installation's own branding, which no organisation owns",
    ("/api/agent-calls", "cursor"): "Signed position, not a record lookup. Cross-scope replay tested in "
                                     "test_audit_siem_dev_portal.py::test_agent_calls_scoping_filtering_pagination_and_rbac",
    ("/api/audit.jsonl", "cursor"): "Signed for its organisation and department; test_audit_siem_dev_portal.py",
    ("/api/department/display/versions", "cursor"): "A revision number of the reader's own department",
    ("/api/feature-rollouts", "cursor"): "Signed platform organisation-selector cursor; test_releases.py",
    ("/api/feature-rollouts", "organisation_cursor"): "Signed platform organisation-selector cursor; test_releases.py",
    ("/api/events", "since"): "A place in the live messages, sealed for its person, department and roles. Any other, a future, broken "
                              "or too old one reads like none: test_event_stream_continues.py::test_without_proof_a_new_stream_names_nothing",
    ("/api/fairness/distribution", "goal_id"): "Derived from a rule's content and only looked up in the rota named beside it",
    ("/api/fairness/sessions", "goal_id"): "As above",
    ("/api/platform/organisations", "cursor"): "Signed platform organisation-selector cursor; test_platform_organisations.py",
    ("/api/platform/organisations/{organisation_id}/support", "cursor"): "Signed platform support cursor; test_support_access.py",
    ("/api/platform/organisations/{organisation_id}/support", "department_cursor"): "Signed support department cursor; test_support_access.py",
    ("/api/workspaces/{workspace_id}/baseline/dependencies", "page_token"):
        "HMAC sealed for this baseline's own manifest and department; any other or unknown token triggers full manifest verification: "
        "test_baseline_manifest_jobs.py::test_a_list_of_rows_is_checked_when_it_is_opened_not_on_every_page",
}
# What a probed parameter needs beside it before its id is looked at.
BESIDE = {
    ("/api/people-picker", "workspace_id"): {"day": START},
    ("/api/people-picker", "shift_id"): {"day": "{draft_day}", "workspace_id": "{draft_with_shift}"},
    ("/api/reports/{publication_id}", "service_id"): {"format": "print"},
    ("/api/reports/{publication_id}", "service_ids"): {"format": "print"},
    ("/api/rules-explained", "baseline_id"): {"workspace_id": "{clear_workspace}"},
    ("/api/rules/catalogue/{catalogue_id}/detail", "line_id"): {"policy_id": "{catalogue_rule}"},
    ("/api/policies/reach", "line_id"): {"policy_id": "{catalogue_rule}"},
    ("/api/timeline", "workspace_id"): {"bucket": "week"},
    ("/api/people/{person_id}/timeline", "workspace_id"): {"bucket": "week"},
    ("/api/swaps/options", "recipient_id"): {"assignment_id": "{assignment}"},
    ("/api/conditions/catalogue", "target_id"): {"collection": "people"},
    ("/api/search/references", "q"): {"collection": "people", "kind": "people"},
    **{("/api/policies/applies", name): {"day": START, "person_id": "{person_id}"} for name in
       ("workspace_id", "service_id", "location_id", "assignment_type_id")},
    ("/api/workspaces/{workspace_id}/parts", "shift_id"): {"part": "edit"},
    ("/api/audit", "before_id"): {"before_at": "2026-10-05T00:00:00Z"},
    ("/api/audit", "cursor"): {"fold": "true"},
    ("/api/fairness/sessions", "workspace_id"): {"person_id": "{person_id}", "metric": "workload", "goal_id": "synthetic"},
    **{("/api/fairness/sessions", name): {"person_id": "{person_id}"} for name in
       ("other_person_id", "assignment_type_ids", "service_ids", "location_ids")},
}
REQUIRED = {**dict.fromkeys(("/api/calendar", "/api/timeline", "/api/people/{person_id}/timeline", "/api/people/{person_id}/availability",
                             "/api/people/{person_id}/rotations", "/api/rotation-board", "/api/schedule/days", "/api/schedule/sessions",
                             "/api/date-sets/resolved"), PERIOD),
            s.BILLING_PLAN_QUOTE: {"plan_revision": "1", "subscription_revision": "1", "subscription_id": "{subscription_id}"},
            "/api/workspaces/{workspace_id}/parts": {**PERIOD, "part": "shifts"},
            "/api/accounting-calendars/effective": {"day": START},
            "/api/requests/overtime-eligibility": WINDOW, "/api/events": {"once": "true"},
            "/api/schedule/overlaps": WINDOW, "/api/score-imports/template.xlsx": WINDOW, "/api/time/resolve": {"local": START + "T12:00"},
            "/api/workspaces/{workspace_id}/compare": {"other_id": "{other_workspace_id}"}}
# Kinds that seed_security_world() gives no id for, read from the department's own rows.
ROWS = {"workspace_id": m.Workspace, "job_id": m.Job, "bulk_job_id": m.BulkJob, "service_id": m.Service, "location_id": m.Location,
        "assignment_type_id": m.AssignmentType, "category_id": m.Category, "programme_id": m.Programme, "policy_id": m.Policy,
        "publication_id": m.Publication, "grant": m.AgentGrant, "date_set": m.DateSet, "group_version": m.PlanningGroupVersion,
        "history": m.DefinitionHistory, "audit_event": m.AuditEvent, "actor": m.RoleBinding, "content_id": m.DepartmentContent}
SIBLING = "sec_sweep_sibling_"
GROUPS = 4
WORDS = {"catalogue_id", "kind", "day", "decision"}  # path parameters that name a word of the product or a date, not a record
# Nobody in this world can read these even with their own record; the same lookup is open in the route named.
CLOSED = {("/api/fairness/distribution", "workspace_id"): "Read only for a goal's id: /api/fairness/goals",
          ("/api/fairness/sessions", "workspace_id"): "Read only for a workload goal's id: /api/fairness/distribution's workspace lookup",
          ("/api/swaps/options", "swap_id"): "Read only by the recipient: /api/swaps/{swap_id}",
          ("/api/swaps/options", "recipient_id"): "Chosen from the linked staff of the reader's department"}
# What changes between two equal reads: times, and digests over the request itself.
VOLATILE = re.compile(r'"(?:as_of|observed_at|elapsed_ms|correlation_id|last_seen_at|checked_at|outbox_due_count|token|identity|[a-z_]*age_seconds)":(?:"[^"]*"|[0-9.]+|null)')


def registered(app):
    """Every signed-in GET route with the names of its query parameters."""
    def names(dependant):
        return {param.alias for param in dependant.query_params} | {
            name for child in dependant.dependencies for name in names(child)}
    return {path: names(route.dependant) for method, path, route in enumerate_routes(app)
            if method == "GET" and ("GET", path) not in PUBLIC_ROUTES}


def test_every_query_parameter_is_probed_or_names_no_record(h):
    routes = registered(h.app)
    known = {*QUERY, *UNPROBED}
    assert not sorted((path, name) for path, params in routes.items() for name in params - NO_ID if (path, name) not in known)
    assert not sorted(known - {(path, name) for path, params in routes.items() for name in params})


def records(db, department_id):
    """One id of each kind the department has."""
    def first(column, *where):
        return db.scalar(select(column).where(*where).order_by(column).limit(1))

    found = {key: first(model.identity_id if model is m.RoleBinding else model.id, model.department_id == department_id)
             for key, model in ROWS.items()}
    # Somebody who never acted elsewhere: the operator, who set up the sibling department, is rightly in its own history.
    found["actor"] = first(m.RoleBinding.identity_id, m.RoleBinding.department_id == department_id, m.RoleBinding.identity_id.not_in(
        select(m.AuditEvent.actor_id).where(m.AuditEvent.department_id != department_id)))
    own = select(m.Workspace.id).where(m.Workspace.department_id == department_id)
    found["shift_id"] = first(m.Shift.id, m.Shift.workspace_id.in_(own))
    found["group"] = first(m.PlanningGroupVersion.group_id, m.PlanningGroupVersion.department_id == department_id)
    found["accounting_calendar_slug"] = first(
        m.AccountingCalendar.slug, m.AccountingCalendar.department_id == department_id,
        m.AccountingCalendar.slug.like("cal-%"))
    published = select(m.Publication.workspace_id).where(m.Publication.department_id == department_id)
    drafts = own.where(m.Workspace.status == "draft", m.Workspace.id.not_in(published))
    if shift := db.scalar(select(m.Shift).where(m.Shift.workspace_id.in_(drafts)).order_by(m.Shift.id).limit(1)):
        found |= {"draft_shift": shift.id, "draft_with_shift": shift.workspace_id, "draft_day": shift.start.date().isoformat()}
    found["other_workspace_id"] = first(m.Workspace.id, m.Workspace.id.in_(drafts))
    return {key: value for key, value in found.items() if value}


@pytest.fixture
def scopes(tenants):  # noqa: F811
    """The ids of this department, the other organisation and the sibling department, by the prefix of their sign-ins."""
    h, owner, other, sibling = tenants
    for name in vars(h.settings):
        if name.startswith("rate_"):
            object.__setattr__(h.settings, name, 10_000)
    world = seed_security_world(h, owner, other, sibling)
    rules = {prefix: h.command(prefix + "coordinator", "rule.propose", catalogue_rule(h))["record"] for prefix in ("", OTHER)}
    clear = {prefix: h.command(prefix + "coordinator", "workspace.create", {"name": "Beside no published rota",
             "starts_on": "2027-02-07", "ends_on": "2027-02-14"})["workspace"]["id"] for prefix in ("", OTHER)}
    room = {"start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00"}
    draft = h.get(world.org2_coordinator, f"/api/workspaces/{world.org2_ids['workspace_id']}")["workspace"]
    h.command(world.org2_coordinator, "shift.create", {"workspace_id": draft["id"], "assignment_type_id": other["type"],
        "location_id": other["location"], "service_ids": [other["service"]], **room, "override_reason": "Synthetic assignment",
        "participants": [{"person_id": other["people"][0], **room}]}, revision=draft["revision"])
    with transaction(owner, write=True) as db:
        db.add(m.DateSet(department_id=h.seed["department_id"], name="Synthetic date set", entries=[]))
        for org_id, dept_id, actor_id in (
            (h.seed["organisation_id"], h.seed["department_id"], h.seed["identities"]["admin"]),
            (other["organisation_id"], other["department_id"], h.seed["identities"][OTHER + "admin"]),
        ):
            db.add(m.AccountingCalendar(
                organisation_id=org_id, department_id=dept_id, slug=f"cal-{m.uid()[:12]}",
                label="Synthetic period", kind="calendar_month", timezone="UTC", week_start=0,
                planning_cadence="calendar_month", effective_from=date(2026, 1, 1),
                created_by=actor_id, updated_by=actor_id,
            ))
        db.add(m.PlanningGroupVersion(department_id=h.seed["department_id"], group_id=m.uid(), reason="Synthetic group",
            actor_id=h.seed["identities"]["admin"], definition={"name": "Synthetic group", "starts_on": "2020-01-01",
                "owner_identity_ids": [h.seed["identities"]["coordinator"]], "co_editor_identity_ids": [], "primary_priority": 1, "active": False,
                "membership": json.loads(tree("person_ids")(h.seed["people"][0]))}))
        db.flush()

        def assignment(*where):
            return db.scalar(select(m.Assignment.id).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(*where).limit(1))
        shared = {"catalogue_id": "duties_per_period", "kind": "services", "day": START}
        made = {prefix: {"catalogue_rule": rule["id"], "rule_line": rule["definition"]["rule"]["lines"][0]["id"],
                         "clear_workspace": clear[prefix], "baseline": latest(db, clear[prefix]).id}
                    for prefix, rule in rules.items()}
        ids = {"": {**records(db, h.seed["department_id"]), **world.ids, **shared, **made[""],
                    "assignment": assignment(m.Shift.id == world.ids["shift_id"])},
               OTHER: {**records(db, other["department_id"]), **shared, **made[OTHER], "person_id": other["people"][0], "peer_id": other["people"][1],
                       "assignment": assignment(m.Shift.workspace_id == draft["id"])},
               SIBLING: {**records(db, sibling["id"]), **shared, "person_id": world.sibling_ids["person_id"]}}
    for prefix in ("", OTHER):
        ids[prefix].update(quote_ids(h, prefix + "billing"))
    return h, ids


# Who asks -> whose records it names. The neighbours ask for this department's many kinds of record; its own people ask for
# the other organisation's, which reaches the routes where only this department has the record to look inside.
ASKED = ((OTHER, ""), (SIBLING, ""), ("", OTHER))


def probes(app):
    """(path, parameter, the kinds of record in the path, the kind that is foreign, how the parameter writes its id)."""
    for template in sorted(registered(app)):
        kinds = {name: GET_EXPECTATIONS[template].path_id_map.get(name, name) for name in re.findall(r"{(\w+)}", template)}
        for name in kinds.keys() - WORDS:
            yield template, name, kinds, kinds[name], None
        for (path, name), kind in QUERY.items():
            if path == template:
                yield (template, name, kinds, *(kind if isinstance(kind, tuple) else (kind, str)))


@pytest.mark.parametrize("group", range(GROUPS))
@pytest.mark.timeout(180)
def test_a_foreign_id_reads_like_an_unknown_one(scopes, group):
    h, ids = scopes
    problems = []

    with shared_test_client(h) as (_, wrap):
        clients = {(prefix, role): wrap(h.client(prefix + role)) for prefix in ids for role in s.ROLE_NAMES}

        def ask(prefix, role, template, name, path, ident, write):
            beside = {**REQUIRED.get(template, {}), **BESIDE.get((template, name), {})}
            params = {key: value.format_map(ids[prefix]) for key, value in beside.items()}
            response = clients[prefix, role].get(template.format_map({**path, **({} if write else {name: ident})}),
                                                 params={**params, **({name: write(ident)} if write else {})})
            code = response.json()["error"]["code"] if response.status_code >= 400 else None
            text = VOLATILE.sub("", text_body(response))
            for written in filter(None, (write and json.dumps(write(ident))[1:-1], ident)):
                text = text.replace(written, "<id>")
            return response.status_code, code, text

        for template, name, kinds, kind, write in list(probes(h.app))[group::GROUPS]:
            where = f"GET {template} {name}"
            needed = {*kinds.values(), kind, *re.findall(r"{(\w+)}", str({**REQUIRED.get(template, {}), **BESIDE.get((template, name), {})}))}
            # With its own record here, the route answers somebody: a refusal below comes from the record's owner.
            own = {role: ask("", role, template, name, {key: ids[""][value] for key, value in kinds.items()}, ids[""][kind], write)[:2]
                   for role in s.ROLE_NAMES}
            opened = [role for role, got in own.items() if got[0] == 200]
            if not opened and (template, name) not in CLOSED:
                problems.append(f"{where}: nobody can read their own record: {own}")
            # One role for each way the route answers, and staff.
            roles = {"staff", *{got: role for role, got in own.items()}.values(), *opened[:1]}
            asked = 0
            for prefix, theirs in ASKED:
                if kind not in ids[theirs] or needed - {kind} - ids[prefix].keys():
                    continue
                asked += 1
                path = {key: ids[prefix][value] for key, value in kinds.items() if key != name}
                for role in sorted(roles):
                    foreign, unknown = (ask(prefix, role, template, name, path, ident, write) for ident in (ids[theirs][kind], str(uuid4())))
                    if role == "billing" and template == s.BILLING_PLAN_QUOTE and name == "plan_id":
                        # The plan catalogue is global. The subscription id is tested separately across organisations.
                        if (foreign[:2], unknown[:2]) != ((200, None), (409, "PLAN_UNAVAILABLE")):
                            problems.append(f"{where}: {foreign[:2]} for a shared plan, {unknown[:2]} for an unknown one")
                        continue
                    if role == "operator" and GET_EXPECTATIONS[template].cross_organisation_ids:
                        # The platform pages show the operator every organisation. Any other role gets no exception.
                        if (foreign[0], unknown[0]) != (200, 404):
                            problems.append(f"{prefix}{role} {where}: {foreign[:2]} on the platform page, {unknown[:2]} for an unknown id")
                        continue
                    if foreign != unknown:
                        problems.append(f"{prefix}{role} {where}: {foreign[:2]} for a foreign id, {unknown[:2]} for an unknown one"
                                        + (", with another body" if foreign[:2] == unknown[:2] else ""))
                    if told := sorted(key for key, value in ids[theirs].items() if key not in WORDS | {"draft_day"} and value in foreign[2]):
                        problems.append(f"{prefix}{role} {where}: the answer names their {told}")
                    if foreign[0] >= 500:
                        problems.append(f"{prefix}{role} {where}: {foreign[:2]}")
            if not asked:
                problems.append(f"{where}: no department could ask for a foreign {kind}")
    assert not problems, "\n".join(problems)
