"""Saved collection views, shared presets and personal/department default choices."""
from copy import deepcopy
from sqlalchemy import select, func
from sqlalchemy.orm import load_only
from packages.contracts import schemas as s
from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.auth import person_access, require_role
from .common import scoped, expected

LIMIT = 20
DEPARTMENT_LIMIT = 50

_VIEW_KEY_LIST_FIELDS = {"hidden", "open", "properties", "wrap", "order"}
_VIEW_KEY_MAP_FIELDS = {"filters", "widths"}
_VIEW_KEY_SCALAR_FIELDS = {"group", "then"}
_VIEW_KEY_PAIR_FIELDS = {"sort"}
_VIEW_KEY_PAIR_LIST_FIELDS = {"group_sort", "then_sort"}


def drop_removed_person_view_keys(definition):
    """Drop person keys removed from the registry without rewriting the stored view."""
    if not isinstance(definition, dict):
        return definition
    value = deepcopy(definition)

    def current(key):
        return not (isinstance(key, str) and s.person_view_key_field(key) is not None
                    and not s.is_current_person_view_key(key))

    for field in _VIEW_KEY_LIST_FIELDS:
        items = value.get(field)
        if not isinstance(items, list):
            continue
        value[field] = [item for item in items if current(item if isinstance(item, str) else item.get("key")
                                                         if isinstance(item, dict) else None)]
    for field in _VIEW_KEY_MAP_FIELDS:
        mapping = value.get(field)
        if isinstance(mapping, dict):
            value[field] = {key: item for key, item in mapping.items() if current(key)}
    for field in _VIEW_KEY_SCALAR_FIELDS:
        if field in value and not current(value[field]):
            value.pop(field)
    for field in _VIEW_KEY_PAIR_FIELDS:
        pair = value.get(field)
        if isinstance(pair, list) and pair and not current(pair[0]):
            value.pop(field)
    for field in _VIEW_KEY_PAIR_LIST_FIELDS:
        pairs = value.get(field)
        if isinstance(pairs, list):
            value[field] = [pair for pair in pairs if not isinstance(pair, list) or not pair or current(pair[0])]
    for section in ("planner", "fairness", "rules", "timeline"):
        if isinstance(value.get(section), dict):
            value[section] = drop_removed_person_view_keys(value[section])
    return value


def can_edit(row, actor):
    return actor.permits("admin", "coordinator") if row.scope == "department" else row.owner_id == actor.identity_id


def require_edit(row, actor):
    require(can_edit(row, actor), "FORBIDDEN" if row.scope == "department" else "NOT_FOUND",
            "Saved view is read-only" if row.scope == "department" else "Saved view not found",
            403 if row.scope == "department" else 404)


def require_paste_reader(table_key, actor):
    from .bulk_selection import collection_readers
    collection = table_key.split("-", 2)[-1]
    require(collection in s.BULK_COLLECTIONS, "NOT_FOUND", "Saved view not found", 404)
    require_role(actor, *collection_readers(collection))


def current_paste(table_key, scope, name, paste, actor):
    """Check the same effective access on list, write and command recovery, even in a stale tab."""
    if paste is None:
        return not table_key.startswith("paste-")
    roles = sorted(actor.roles)
    if scope == "personal":
        return paste.get("roles") == roles and "layout" not in paste
    # A department layout binds the field schema and headings to this audience without
    # attaching the author's role list or identity to the suggestion.
    from apps.api.snapshots import snapshot_hash
    return (scope == "department" and "roles" not in paste and bool(paste.get("layout"))
            and name == snapshot_hash([actor.organisation_id, actor.department_id, table_key, paste["layout"], roles]))


def require_current_paste(view, actor):
    key = view.get("table_key", "")
    paste = (view.get("definition") or {}).get("paste")
    if paste is not None:
        require_paste_reader(key, actor)
    require(current_paste(key, view.get("scope"), view.get("name"), paste, actor),
            "NOT_FOUND", "Saved view not found", 404)


def view_record(row, actor, defaults=None):
    value = {**record(row), "can_edit": can_edit(row, actor)}
    value["definition"] = drop_removed_person_view_keys(value.get("definition"))
    if row.scope == "department" and "paste" in value["definition"]:
        value.pop("owner_id", None)
    if isinstance(row, m.TableView):
        value.update(is_department_default=row.id == (defaults or {}).get("department_view_id"),
                     is_personal_default=row.id == (defaults or {}).get("personal_view_id"))
    return value


def lock_department_views(db, actor):
    db.execute(select(m.Department.id).where(m.Department.id == actor.department_id).with_for_update(key_share=True)).scalar_one()


def make_paste_room(db, actor, value, confirmation):
    """Prefer the writer’s oldest layout. Only an administrator can reclaim a slot from another writer."""
    from apps.api.snapshots import snapshot_hash
    lock_department_views(db, actor)
    view = m.TableView
    shared = value.scope == "department"
    maximum = DEPARTMENT_LIMIT if shared else LIMIT
    query = select(view).where(view.department_id == actor.department_id, view.scope == value.scope,
                               view.table_key == value.table_key)
    if not shared:
        query = query.where(view.owner_id == actor.identity_id)
    layouts = list(db.scalars(query.options(load_only(view.id, view.name, view.revision, view.owner_id))
                              .order_by(view.created_at, view.id).limit(maximum + 1).with_for_update()))
    require(all(row.name != value.name for row in layouts),
            "STALE_REVISION", "Columns already saved. Reopen Paste from Excel.", 409)
    if len(layouts) < maximum:
        require(confirmation is None, "STALE_PREVIEW", "Space is now available. Save the columns again.", 409)
        return
    require(len(layouts) == maximum, "SAVED_VIEW_LIMIT", "Too many saved layouts for this list", 409)
    require(not value.undo_of, "SAVED_VIEW_LIMIT", "Free space before restoring the removed layout.", 409)
    oldest = next((row for row in layouts if row.owner_id == actor.identity_id), None)
    recover = oldest is None
    if recover:
        require(shared and actor.permits("admin"), "SAVED_VIEW_LIMIT",
                "Department layouts full. Remove one or ask a department admin to free space.", 409)
        oldest = layouts[0]
    token = snapshot_hash({"replace": oldest.id, "revision": oldest.revision, "layout": value.name,
                           "actor": actor.identity_id, "recover": recover, "mapping": value.definition.paste.model_dump()})
    require(confirmation == token, "PASTE_DEPARTMENT_LIMIT" if recover else "PASTE_MAPPING_LIMIT",
            "Confirm replacing the oldest department layout" if recover else "Confirm replacing your oldest saved layout",
            409, {"expected_fingerprint": token})
    db.delete(oldest)
    return oldest.id


def check_limit(db, actor, model, scope, table_key=None):
    query = select(func.count()).select_from(model).where(model.department_id == actor.department_id, model.scope == scope)
    if table_key is not None:
        query = query.where(model.table_key == table_key)
    if scope == "personal":
        query = query.where(model.owner_id == actor.identity_id)
    maximum = DEPARTMENT_LIMIT if scope == "department" else LIMIT
    require(db.scalar(query) < maximum, "SAVED_VIEW_LIMIT",
            "Each list keeps up to fifty department views" if scope == "department" else "Each list keeps up to twenty saved views", 409)


def visible(row, actor, table_key):
    return (row is not None and row.department_id == actor.department_id and row.table_key == table_key
            and (row.scope == "department" or row.scope == "personal" and row.owner_id == actor.identity_id))


def referenced_view(db, actor, view_id, table_key):
    row = scoped(db, m.TableView, view_id, actor)
    require(row.scope == "department" or row.owner_id == actor.identity_id,
            "NOT_FOUND", "Saved view not found", 404)
    require(row.table_key == table_key, "VIEW_TABLE_MISMATCH", "Choose a saved view from this list", 409)
    return row


def default_is_set(row, built_in, view, actor):
    return bool(row and (built_in or visible(view, actor, row.table_key)
                        and (row.owner_id is not None or view.scope == "department")))


def phone_choice(row):
    """A personal row's phone choice: its own once split, else the row's one choice (set before the split)."""
    return (row.phone_view_id, row.phone_built_in) if row.phone_split else (row.view_id, row.built_in)


def list_defaults(db, actor, table_key):
    result = s.TableViewDefaults().model_dump()
    rows = list(db.scalars(select(m.TableViewDefault).where(
        m.TableViewDefault.department_id == actor.department_id, m.TableViewDefault.table_key == table_key,
        (m.TableViewDefault.owner_id.is_(None)) | (m.TableViewDefault.owner_id == actor.identity_id))))
    choices = [("department" if row.owner_id is None else "personal", row, row.view_id, row.built_in) for row in rows]
    choices += [("phone", row, *phone_choice(row)) for row in rows if row.owner_id is not None]
    ids = {view_id for *_, view_id, _ in choices if view_id}
    views = {view.id: view for view in db.scalars(select(m.TableView).where(m.TableView.id.in_(ids)))} if ids else {}
    for name, row, view_id, built_in in choices:
        result[name + "_set"] = default_is_set(row, built_in, views.get(view_id), actor)
        result[name + "_view_id"] = view_id if result[name + "_set"] else None
    for row in rows:
        if row.owner_id is not None and row.tabs:
            result["tabs"] = row.tabs
    return result


def validate_planner_references(db, actor, planner):
    """Both saved-view paths refer only to records in the viewer's authorized scope."""
    for cls, ref in ((m.Location, planner.location_id), (m.AssignmentType, planner.assignment_type_id)):
        if ref:
            scoped(db, cls, ref, actor)
    if planner.person_id:
        person_access(db, actor, planner.person_id)
    if planner.colour_tags:
        tags = set(db.scalars(select(m.Tag.id).where(
            m.Tag.department_id == actor.department_id, m.Tag.id.in_(planner.colour_tags))))
        require(tags == set(planner.colour_tags), "NOT_FOUND", "Tag not found", 404)


def set_default(db, actor, command):
    value = s.TableViewDefaultInput.model_validate(command.payload)
    require(not value.table_key.startswith("paste-"), "INVALID_TABLE", "Column suggestions cannot be defaults")
    if value.scope == "department":
        require_role(actor, "admin", "coordinator")
    lock_department_views(db, actor)
    owner_id = actor.identity_id if value.scope == "personal" else None
    row = db.scalar(select(m.TableViewDefault).where(m.TableViewDefault.department_id == actor.department_id,
        m.TableViewDefault.owner_id == owner_id, m.TableViewDefault.table_key == value.table_key))
    require(command.target_id is None or row is not None and command.target_id == row.id,
            "NOT_FOUND", "Default choice not found", 404)
    if command.expected_revision is not None:
        require(row is not None, "STALE_REVISION", "The default choice changed; reload and reconcile", 409)
        expected(row, command.expected_revision)
    defaults = list_defaults(db, actor, value.table_key)
    choice = "phone" if value.screen == "phone" else value.scope
    previous = {"table_key": value.table_key, "scope": value.scope, "screen": value.screen,
                "view_id": defaults[choice + "_view_id"], "clear": not defaults[choice + "_set"]}
    tabs = (row.tabs if row is not None and owner_id is not None else None) or {}
    first = "phone_first" if value.screen == "phone" else "first"
    if tabs.get(first):
        previous["built_in_view"] = tabs[first]
    if value.view_id is not None:
        view = referenced_view(db, actor, value.view_id, value.table_key)
        require(value.scope != "department" or view.scope == "department", "VIEW_SCOPE_MISMATCH",
                "The department default must be a department view", 409)
    if row is None:
        row = m.TableViewDefault(department_id=actor.department_id, owner_id=owner_id, table_key=value.table_key)
        db.add(row)
    else:
        row.revision += 1
    if owner_id is not None and not row.phone_split:
        # The first choice for one size keeps the other size's: the phone holds what the one choice gave it.
        row.phone_view_id, row.phone_built_in, row.phone_split = row.view_id, bool(row.built_in), True
        if tabs.get("first"):
            tabs = {**tabs, "phone_first": tabs["first"]}
    built_in = not value.clear and value.view_id is None
    if value.screen == "phone":
        row.phone_view_id, row.phone_built_in = value.view_id, built_in
    else:
        row.view_id, row.built_in = value.view_id, built_in
    if owner_id is not None and (value.built_in_view or tabs.get(first)):
        row.tabs = {**s.ViewTabs().model_dump(mode="json"), **tabs, first: value.built_in_view}
    row.updated_at = m.now()
    db.flush()
    return {"default": {**record(row), "scope": value.scope, "screen": value.screen, "set": not value.clear},
            "previous_default": previous, "defaults": list_defaults(db, actor, value.table_key)}


def set_tabs(db, actor, command):
    """This person's own arrangement of one list's view tabs. Which view opens first stays as chosen."""
    value = s.ViewTabsInput.model_validate(command.payload)
    require(not value.table_key.startswith("paste-"), "INVALID_TABLE", "Column suggestions cannot be tabs")
    lock_department_views(db, actor)
    row = db.scalar(select(m.TableViewDefault).where(m.TableViewDefault.department_id == actor.department_id,
        m.TableViewDefault.owner_id == actor.identity_id, m.TableViewDefault.table_key == value.table_key))
    if row is None:
        row = m.TableViewDefault(department_id=actor.department_id, owner_id=actor.identity_id, table_key=value.table_key)
        db.add(row)
    # The revision guards the choice of default alone: arranging tabs never makes that choice's Undo stale.
    sent = value.tabs.model_dump(mode="json", include=value.tabs.model_fields_set - {"first", "phone_first"})
    row.tabs, row.updated_at = {**s.ViewTabs().model_dump(mode="json"), **(row.tabs or {}), **sent}, m.now()
    db.flush()
    return {"default": {"id": row.id, "scope": "personal"}, "defaults": list_defaults(db, actor, value.table_key)}


def removed_layout_owner(db, actor, value):
    """Undo can only recreate the exact shared mapping removed by this actor, once, under the layout lock."""
    receipt = m.CommandReceipt
    own = select(receipt).where(receipt.department_id == actor.department_id, receipt.actor_id == actor.identity_id)
    deleted = db.scalar(own.where(receipt.id == value.undo_of, receipt.command_kind == "table_view.delete"))
    require(deleted and deleted.result.get("_paste_owner"), "NOT_FOUND", "Removed layout not found", 404)
    require(deleted.result["previous_view"] == {**value.model_dump(mode="json"), "undo_of": value.undo_of},
            "STALE_REVISION", "Undo must restore the removed columns.", 409)
    restored = db.scalar(own.where(receipt.command_kind == "table_view.create",
                                   receipt.result["undo_of"].as_string() == value.undo_of).limit(1))
    require(not restored, "STALE_REVISION", "This removal has already been undone.", 409)
    return deleted.result["_paste_owner"]


def view_command(db, actor, command):
    row = None
    previous = None
    if command.kind != "table_view.create":
        row = scoped(db, m.TableView, command.target_id, actor)
        require_edit(row, actor)
        if "paste" in row.definition:
            # Re-read after waiting for a competing correction, deletion or quota replacement.
            lock_department_views(db, actor)
            row = db.get(m.TableView, row.id, populate_existing=True)
            require(row is not None, "NOT_FOUND", "Saved view not found", 404)
        previous = {key: getattr(row, key) for key in ('table_key', 'name', 'definition', 'scope')}
        require_current_paste(previous, actor)
        expected(row, command.expected_revision)
        previous['definition'] = drop_removed_person_view_keys(previous['definition'])
    if command.kind == "table_view.delete":
        if row.scope == "department" and "paste" not in row.definition:
            lock_department_views(db, actor)
        if row.scope == "department" and "paste" in row.definition:
            previous["undo_of"] = db.info["receipt_id"]
            db.info["_paste_owner"] = row.owner_id
        db.delete(row)
        return {"deleted_view_id": row.id, "previous_view": previous}
    payload = {"scope": row.scope, **command.payload} if row is not None else command.payload
    value = s.TableViewInput.model_validate(payload)
    scope = value.scope
    paste = value.definition.paste
    require(value.undo_of is None or row is None and scope == "department" and paste and command.expected_fingerprint is None,
            "INVALID_UNDO", "Only a removed department layout can be restored.")
    require(command.expected_fingerprint is None or paste and row is None,
            "UNSUPPORTED_PRECONDITION", "Only new paste layouts support replacement")
    if scope == "department":
        require_role(actor, "admin", "coordinator")
    if paste:
        require_paste_reader(value.table_key, actor)
        require(current_paste(value.table_key, scope, value.name, paste.model_dump(), actor), "STALE_ROLES",
                "Your access changed. Reopen the Bulk editor.", 409)
        if row is not None:
            require(row.name == value.name and row.scope == scope, "VIEW_LAYOUT_MISMATCH",
                    "Choose the same column layout and scope", 409)
    if value.definition.label is not None:
        s.PersonLabel.model_validate(value.definition.label.model_dump(), context={'label_write': True})
    for conditions in value.condition_trees():
        from .condition_context import validate_tree
        validate_tree(db, actor, conditions, as_of=value.definition.as_of,
                      workspace_id=value.workspace_id, table_key=value.table_key,
                      collection=value.table_key if value.table_key in s.BULK_COLLECTIONS else None)
    planner = value.definition.planner
    if planner:  # A saved planner view may only point at records this person can see.
        validate_planner_references(db, actor, planner)
    printed = value.definition.print
    # The view printed and each group view: Schedule views this person can see; on a shared preset, department views
    # with department-safe filters (another reader cannot open its author's personal view).
    refs = [printed.view_id, *(printed.groups.view_ids if printed.groups else [])] if printed else []
    for ref in filter(None, refs):
        view = referenced_view(db, actor, ref, "planner")
        if scope == "department":
            require(view.scope == "department", "VIEW_SCOPE_MISMATCH",
                    f"Share the view {view.name} first: a department preset can only use department views", 409)
            definition = s.TableViewDefinition.model_validate(drop_removed_person_view_keys(view.definition))
            s.department_view_filters(definition.planner, definition.filters, definition.conditions)
    if row is not None:
        require(row.table_key == value.table_key, "VIEW_TABLE_MISMATCH", "A saved view belongs to one list", 409)
    if not paste and (scope == "department" or row is not None and row.scope == "department"):
        lock_department_views(db, actor)
    replaced_id = None
    if row is None or scope != row.scope:
        if paste:
            replaced_id = make_paste_room(db, actor, value, command.expected_fingerprint)
        else:
            check_limit(db, actor, m.TableView, scope, value.table_key)
    if row is None:
        owner = removed_layout_owner(db, actor, value) if value.undo_of else actor.identity_id
        row = m.TableView(department_id=actor.department_id, owner_id=owner, **value.model_dump(mode="json"))
        db.add(row)
    else:
        row.name, row.definition = value.name, value.definition.model_dump(mode="json")
        if row.scope == "department" and scope == "personal":
            row.owner_id = actor.identity_id
        row.scope = scope
        row.revision += 1
    db.flush()
    if replaced_id:
        from .audit_log import note_changes
        note_changes(db, {"paste_layout_id": (replaced_id, row.id)})
    return {"view": view_record(row, actor, list_defaults(db, actor, row.table_key)), "previous_view": previous,
            **({"undo_of": value.undo_of} if value.undo_of else {})}


def list_views(db, actor, table_key):
    if table_key.startswith("paste-"):
        require_paste_reader(table_key, actor)
    visible = ((m.TableView.scope == "personal") & (m.TableView.owner_id == actor.identity_id)) | (m.TableView.scope == "department")
    maximum = LIMIT + DEPARTMENT_LIMIT
    rows = list(db.scalars(select(m.TableView).where(visible, m.TableView.department_id == actor.department_id,
        m.TableView.table_key == table_key).order_by(m.TableView.name, m.TableView.id).limit(maximum + 1)))
    defaults = list_defaults(db, actor, table_key)
    return {"views": [view_record(r, actor, defaults) for r in rows[:maximum]
                      if current_paste(table_key, r.scope, r.name, r.definition.get("paste"), actor)],
            "partial": len(rows) > maximum, "defaults": defaults}
