"""A plain tag or catalogue batch is written and checked once; whatever refuses it still answers as the trial does.

Every comparison runs one scenario on two databases with the same records: the first keeps the separate trial
(`_writes_first` answers no), the second writes first."""
from itertools import count
import json
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from apps.api import commands, models as m
from apps.api.db import DatabaseWriteTimeout, transaction
from apps.api.errors import Problem
from apps.api.serialization import json_value
from apps.api.services import bulk
from packages.contracts import schemas as s
from .conftest import postgres_harness, sqlite_harness


REASON = "Synthetic write-first batch"
RECORDS = (m.Organisation, m.Person, m.Tag, m.TagMember, m.Service, m.PersonContact)
LOGS = (m.DefinitionHistory, m.AuditEvent, m.CommandReceipt, m.Outbox)
# In this order: a digest also holds id-shaped parts.
DIGEST = re.compile(r"\b[0-9a-f]{64}\b")
IDENT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
INSTANT = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d[0-9:.]*(?:Z|[+-]\d\d:\d\d)?")


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)])
def twins(request, tmp_path):
    if request.param == "sqlite":
        template = request.getfixturevalue("database_template")
        folders = [tmp_path / name for name in ("trial", "first")]
        for folder in folders:
            folder.mkdir()
        sources = [sqlite_harness(folder, template) for folder in folders]
    else:
        url, template = (request.getfixturevalue(name) for name in ("postgres_worker_url", "postgres_template"))
        sources = [postgres_harness(url, template) for _ in range(2)]
    opened = []
    try:
        for source in sources:
            opened.append((source, next(source)))
        yield [h for _, h in opened]
    finally:
        for source, _ in opened:
            next(source, None)


def stored(h):
    """Every compared row by table and id."""
    with transaction(h.app.state.engine) as db:
        return {cls.__tablename__: {row["id"]: json_value(dict(row)) for row in db.execute(
            select(cls.__table__)).mappings()} for cls in (*RECORDS, *LOGS)}


def comparable(value, known):
    """Replace what two runs never share: ids made by the batch, in order of appearance, instants and digests."""
    made = {}

    def text(part):
        part = INSTANT.sub("<instant>", DIGEST.sub("<digest>", part))
        return IDENT.sub(lambda found: found[0] if found[0] in known else made.setdefault(found[0], f"<new {len(made)}>"), part)

    def walk(part, key=None):
        if isinstance(part, dict):
            if part.get("schema_version") == 1 and "correlation_id" in part:
                # Compare the envelope too, after checking the IDs each HTTP request generates independently.
                assert re.fullmatch(r"[0-9a-f]{24}", part["request_id"])
                assert re.fullmatch(r"[0-9a-f]{32}", part["trace_id"])
                part = {**part, "request_id": "<request>", "trace_id": "<trace>"}
            return {text(name): "<request>" if name == "correlation_id" else walk(part[name], name) for name in sorted(part)}
        if key == "input_changes" and isinstance(part, list):
            # A flush collects its rows from a set, so the audit lists them in no fixed order.
            return sorted((comparable(entry, known) for entry in part), key=lambda entry: json.dumps(entry, sort_keys=True))
        if isinstance(part, list):
            return [walk(entry) for entry in part]
        return text(part) if isinstance(part, str) else part
    return walk(value)


def outcome(h, before, known):
    """The final records and the history, audit, receipt and notice rows the batch added."""
    after = stored(h)
    logs = {cls.__tablename__ for cls in LOGS}
    return {table: sorted((comparable(row, known) for ident, row in rows.items()
                           if table not in logs or ident not in before[table]),
                          key=lambda row: json.dumps(row, sort_keys=True)) for table, rows in after.items()}


def prepared(twins, monkeypatch, build):
    """The same scenario on both databases, with the same ids."""
    scenes = []
    for h in twins:
        with monkeypatch.context() as patched:
            ids = count(1)
            patched.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(ids)))
            h.client("admin")  # Signing in is audited: not between the two states compared.
            scene = build(h)
        before = stored(h)
        scenes.append(SimpleNamespace(h=h, before=before, **scene))
    idents = [{ident for rows in scene.before.values() for ident in rows} | set(IDENT.findall(json.dumps(scene.h.seed, default=str)))
              for scene in scenes]
    known = idents[0] & idents[1]
    for scene in scenes:
        scene.known = known
    assert comparable(scenes[0].items, known) == comparable(scenes[1].items, known)
    return scenes


def run(scene, monkeypatch, *, first, payload=None, status=200, kind="bulk.apply"):
    """One command: its comparable reply, with how many rows ran and how many flushes wrote them."""
    rows, flushes, original = [], [], bulk._dispatch_item

    def dispatched(db, actor, item, *args):
        rows.append(item.get("target_id"))
        return original(db, actor, item, *args)

    def flushed(session, _context):
        if session.info.get("bulk"):
            flushes.append(1)

    event.listen(Session, "after_flush", flushed)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(bulk, "_dispatch_item", dispatched)
            if not first:
                patched.setattr(bulk, "_writes_first", lambda value, items: False)
            reply = scene.h.command("admin", kind, payload or {"items": scene.items, "reason": REASON}, status=status)
    finally:
        event.remove(Session, "after_flush", flushed)
    return SimpleNamespace(raw=reply, reply=comparable(reply, scene.known), rows=rows, flushes=len(flushes))


def both(scenes, monkeypatch, **options):
    trial, first = (run(scene, monkeypatch, first=index == 1, **options) for index, scene in enumerate(scenes))
    assert first.reply == trial.reply
    return trial, first


def person(h, index):
    ident = h.seed["people"][index]
    return next(row for row in h.get("coordinator", "/api/catalogues")["people"] if row["id"] == ident)


def edited(row, *changes, catalogue="people"):
    return {"item_kind": "catalogue.update", "target_id": row["id"], "expected_revision": row["revision"],
            "payload": {"catalogue": catalogue}, "changes": list(changes)}


def tagged(row, tag):
    return edited(row, {"action": "tag", "how": "add", "value": [tag["id"]]})


def new_tag(h, name="Synthetic batch team"):
    return h.configure("tags", {"name": name, "labels": ["people"]})["record"]


def titled(row, title="Synthetic title"):
    return edited(row, {"field": "title", "value": title})


def tag_actions(h):
    tag = new_tag(h)
    return [tagged(person(h, 0), tag), tagged(person(h, 1), tag)]


def tag_members(h):
    tag = new_tag(h)
    return [{"item_kind": "tag.members", "target_id": tag["id"], "expected_revision": tag["revision"],
             "payload": {"add": [{"kind": "people", "id": ident} for ident in h.seed["people"][:2]]}}]


def catalogue_updates(h):
    return [titled(person(h, 0)), titled(person(h, 1), "Another synthetic title")]


def mixed(h):
    # One person twice: the second row follows the revision the first one made.
    row = person(h, 1)
    return [*tag_actions(h), titled(row), {"item_kind": "catalogue.create", "payload": {
        "catalogue": "services", "value": {"name": "Synthetic write-first clinic", "starts_on": "2026-01-01"}}}]


def rota(h, items):
    """A rota in planning, so the batch has impacts to compare."""
    h.shift(h.workspace())
    return {"items": items(h)}


@pytest.mark.parametrize("items, flushes", [
    (tag_actions, 1), (tag_members, 1), (catalogue_updates, 1), (mixed, None)],
    ids=["tag actions", "tag members", "catalogue updates", "mixed"])
def test_a_plain_batch_runs_once_and_keeps_its_reply_records_and_evidence(twins, monkeypatch, items, flushes):
    scenes = prepared(twins, monkeypatch, lambda h: rota(h, items))
    trial, first = both(scenes, monkeypatch)
    targets = [item.get("target_id") for item in scenes[1].items]
    assert first.rows == targets and trial.rows == targets * 2
    assert trial.flushes == 2 * first.flushes
    if flushes:
        assert first.flushes == flushes
    assert first.raw["counts"]["changed"] == len(targets)
    assert first.raw["warnings"] == first.raw["impacts"] == []
    trial_state, first_state = (outcome(scene.h, scene.before, scene.known) for scene in scenes)
    assert first_state == trial_state
    assert first_state["definition_history"] and first_state["audit_events"]
    receipt, = first_state["command_receipts"]
    assert receipt["result"]["impacts"] == receipt["result"]["warnings"] == [] and receipt["result"]["undo"]
    organisation = scenes[1].h.seed["organisation_id"]
    assert stored(scenes[1].h)["organisations"][organisation]["input_revision"] == (
        scenes[1].before["organisations"][organisation]["input_revision"] + 1)


@pytest.mark.parametrize("items", [tag_actions, mixed], ids=["tag actions", "mixed"])
def test_apply_undo_and_redo_are_the_same_after_either_route(twins, monkeypatch, items):
    scenes = prepared(twins, monkeypatch, lambda h: rota(h, items))
    replies = [run(scene, monkeypatch, first=index == 1) for index, scene in enumerate(scenes)]
    assert replies[0].reply == replies[1].reply
    applied = [stored(scene.h) for scene in scenes]
    for _ in ("undo", "redo"):
        replies = [run(scene, monkeypatch, first=index == 1, **{key: reply.raw["undo"][key] for key in ("kind", "payload")})
                   for index, (scene, reply) in enumerate(zip(scenes, replies))]
        assert replies[0].reply == replies[1].reply
        # Undo and Redo keep the route they had: one write, checked after it.
        rows = [comparable(reply.rows, scene.known) for scene, reply in zip(scenes, replies)]
        assert rows[0] == rows[1] and replies[0].flushes == replies[1].flushes
    states = [outcome(scene.h, scene.before, scene.known) for scene in scenes]
    assert states[0] == states[1]
    for scene, before in zip(scenes, applied):
        # Redo gives back what the batch wrote.
        people = stored(scene.h)["people"]
        for ident in scene.h.seed["people"][:2]:
            assert (people[ident]["tags"], people[ident]["title"]) == (
                before["people"][ident]["tags"], before["people"][ident]["title"])


def capped(h, severity):
    """A rota whose person passes a cap as soon as the tag reaches them."""
    tag = new_tag(h)
    h.policy({"kind": "max_duties", "maximum": 0, "window": "week"}, {"tags": [tag["name"]]}, severity=severity)
    h.shift(h.workspace(), people=[h.seed["people"][0]])
    return tag


def refusal(scenes, monkeypatch, *, code, index, status=409):
    """Both routes refuse alike and leave every compared row as it was."""
    trial, first = both(scenes, monkeypatch, status=status)
    error = first.raw["error"]
    assert (error["code"], error["details"]["failed_index"]) == (code, index)
    for scene in scenes:
        assert stored(scene.h) == scene.before
    return trial, first


@pytest.mark.parametrize("severity", ["mandatory", "advisory"])
def test_an_impact_refusal_answers_as_the_trial_does_and_writes_nothing(twins, monkeypatch, severity):
    def build(h):
        tag = capped(h, severity)
        return {"items": [tagged(person(h, 1), tag), tagged(person(h, 0), tag)]}

    scenes = prepared(twins, monkeypatch, build)
    trial, first = refusal(scenes, monkeypatch, code="MAX_DUTIES", index=1)
    # The single pass ran, was undone, and the ordinary route answered.
    assert first.rows == [item["target_id"] for item in scenes[1].items] + trial.rows


def test_a_stale_row_answers_as_the_trial_does_and_writes_nothing(twins, monkeypatch):
    def build(h):
        items = tag_actions(h)
        h.command("coordinator", "bulk.apply", {"items": [titled(person(h, 1), "Changed meanwhile")], "reason": REASON})
        return {"items": items}

    refusal(prepared(twins, monkeypatch, build), monkeypatch, code="STALE_REVISION", index=1)


def test_an_earlier_rows_impact_is_reported_before_a_later_rows_own_error(twins, monkeypatch):
    """Written first, the batch meets the second row's error before any rota is checked."""
    def build(h):
        tag, other = capped(h, "mandatory"), new_tag(h, "Synthetic people team")
        return {"items": [tagged(person(h, 0), tag), {
            "item_kind": "tag.members", "target_id": other["id"], "expected_revision": other["revision"],
            "payload": {"add": [{"kind": "services", "id": h.seed["services"][0]}]}}]}

    scenes = prepared(twins, monkeypatch, build)
    refusal(scenes, monkeypatch, code="MAX_DUTIES", index=0)
    for scene in scenes:
        scene.items = scene.items[1:]
    refusal(scenes, monkeypatch, code="TAG_KIND", index=0)


@pytest.mark.parametrize("foreign", ["person", "tag"])
def test_another_organisations_record_is_refused_and_untouched(twins, monkeypatch, foreign):
    def build(h):
        with transaction(h.app.state.engine, write=True) as db:
            organisation = m.Organisation(name="Synthetic other organisation", timezone="UTC")
            db.add(organisation)
            db.flush()
            department = m.Department(organisation_id=organisation.id, name="Synthetic other department")
            outsider = m.Person(organisation_id=organisation.id, display_name="Fictional outside person")
            db.add_all([department, outsider])
            db.flush()
            tag = m.Tag(department_id=department.id, name="Synthetic outside team", labels=["people"])
            db.add(tag)
            db.flush()
            target = {"id": outsider.id, "revision": outsider.revision} if foreign == "person" else {
                "id": tag.id, "revision": tag.revision}
        second = titled(target) if foreign == "person" else {
            "item_kind": "tag.members", "target_id": target["id"], "expected_revision": target["revision"],
            "payload": {"add": [{"kind": "people", "id": h.seed["people"][1]}]}}
        return {"items": [titled(person(h, 0)), second]}

    scenes = prepared(twins, monkeypatch, build)
    _, first = refusal(scenes, monkeypatch, code="NOT_FOUND", index=1)
    assert "outside" not in json.dumps(first.raw)


def test_a_single_pass_undone_at_its_end_leaves_nothing_in_the_ordinary_result(twins, monkeypatch):
    """The refused pass had flushed every row, history, audit event and the organisation's counters."""
    scenes = prepared(twins, monkeypatch, lambda h: rota(h, mixed))
    trial = run(scenes[0], monkeypatch, first=False)
    original, refused = bulk._attribute_impacts, []

    def once(*args, **kwargs):
        result = original(*args, **kwargs)
        if not refused:
            refused.append(1)
            raise Problem(409, "SYNTHETIC_REFUSAL", "Synthetic refusal after every write")
        return result

    monkeypatch.setattr(bulk, "_attribute_impacts", once)
    first = run(scenes[1], monkeypatch, first=True)
    assert refused and first.reply == trial.reply
    assert first.rows == [item.get("target_id") for item in scenes[1].items] * 3
    trial_state, first_state = (outcome(scene.h, scene.before, scene.known) for scene in scenes)
    assert first_state == trial_state


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_a_database_timeout_ends_the_command_without_a_second_pass(request, monkeypatch, database):
    h = request.getfixturevalue(database)
    items = tag_actions(h)
    before, original, seen = stored(h), commands.dispatch, []

    def slow(db, actor, command, *args, **kwargs):
        if command.kind == "tag.members":
            seen.append(command.payload["add"][0]["id"])
            if len(seen) == 2:
                raise DatabaseWriteTimeout()
        return original(db, actor, command, *args, **kwargs)

    monkeypatch.setattr(commands, "dispatch", slow)
    reply = h.command("admin", "bulk.apply", {"items": items, "reason": REASON}, status=503)
    assert reply["error"]["code"] == s.COMMAND_WRITE_TIMEOUT
    assert seen == [item["target_id"] for item in items]
    assert stored(h) == before


ROW = {"target_id": "synthetic-person", "expected_revision": 1}
UPDATE = {**ROW, "item_kind": "catalogue.update", "payload": {"catalogue": "people"},
          "changes": [{"field": "title", "value": "Synthetic title"}]}
MEMBERS = {**ROW, "item_kind": "tag.members", "payload": {"add": [], "remove": []}}


def test_plain_tag_and_catalogue_batches_are_written_first():
    assert bulk._writes_first({"reason": REASON}, [UPDATE, MEMBERS])
    assert bulk._writes_first({"reason": REASON, "item_kind": "catalogue.update", "common": {"catalogue": "people"},
                               "changes": [{"action": "tag", "how": "add", "value": ["synthetic-tag"]}]}, [ROW])


@pytest.mark.parametrize("value", [
    {"resolutions": {"0": "skip"}}, {"apply_ready_only": True}, {"only": [0]}, {"only": []},
    {"staged_id": "synthetic-stage"}, {"undo_of": "synthetic-receipt"}], ids=lambda value: next(iter(value)))
def test_choices_partial_staged_and_undo_batches_keep_their_route(value):
    assert not bulk._writes_first({"reason": REASON, **value}, [UPDATE])


@pytest.mark.parametrize("item", [
    {**UPDATE, "payload": {"catalogue": "recurring_series"}},
    {"item_kind": "catalogue.create", "payload": {"catalogue": "department_content"}},
    {**ROW, "item_kind": "membership.withdraw", "payload": {}},
    {"item_kind": "shift.create", "payload": {}},
    {**ROW, "payload": {"catalogue": "people"}, "changes": [{"action": "synthetic-unknown"}]},
    {**UPDATE, "changes": [{"item_kind": "grant.create", "payload": {}}]}],
    ids=["recurring sessions", "department content", "relationship", "session", "unknown action", "nested relationship"])
def test_one_other_operation_keeps_the_whole_batch_on_its_route(item):
    assert not bulk._writes_first({"reason": REASON}, [UPDATE, item])


def test_impact_snapshots_leave_out_a_manifest_the_check_never_reads(h, monkeypatch):
    from apps.api import snapshots
    from packages.domain.validation import evaluate

    tag = capped(h, "mandatory")
    items = [tagged(person(h, 0), tag)]
    original, asked = snapshots.domain_snapshot, []

    def snapshot(db, workspace, *args, **kwargs):
        if kwargs.get("operational"):
            asked.append(kwargs.get("include_manifest", True))
        return original(db, workspace, *args, **kwargs)

    monkeypatch.setattr(snapshots, "domain_snapshot", snapshot)
    h.command("admin", "bulk.apply", {"items": items, "reason": REASON}, status=409)
    assert asked and not any(asked)
    # The single command saves what the batch refused, so the two checks have a finding to agree on.
    h.command("admin", "tag.members", {"add": [{"kind": "people", "id": h.seed["people"][0]}], "reason": REASON},
              tag["id"], tag["revision"])

    def findings(include_manifest):
        with transaction(h.app.state.engine) as db:
            organisation = db.get(m.Organisation, h.seed["organisation_id"])
            workspace = db.get(m.Workspace, db.scalar(select(m.Shift.workspace_id).join(
                m.Assignment, m.Assignment.shift_id == m.Shift.id).where(m.Assignment.person_id == h.seed["people"][0])))
            data = original(db, workspace, operational=True, current_openings=True, include_manifest=include_manifest,
                            shared_inputs=snapshots.snapshot_inputs(db, organisation))
        assert ("input_manifest" in data) == include_manifest
        checked = evaluate(data, _skip_rounds=True)
        return {key: checked[key] for key in ("findings", "error_count", "warning_count")}

    without, with_manifest = findings(False), findings(True)
    assert without == with_manifest
    assert "MAX_DUTIES" in {finding["code"] for finding in without["findings"]}
