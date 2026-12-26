"""Check the tenancy contract against application storage writers and migration DDL."""
import ast
from pathlib import Path
import re
import sys
from typing import get_args

from sqlalchemy import JSON, LargeBinary

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.api.models import Base
from packages.contracts import tenancy as t
from packages.contracts.schemas import JobInput


def exact(label, found, declared):
    found, declared = set(found), set(declared)
    missing, stale = found - declared, declared - found
    if missing or stale:
        raise ValueError(f"{label}: undeclared {sorted(missing)}, stale {sorted(stale)} in tenancy.py")


def check_owner(name, owner):
    if isinstance(owner, t.Owner):
        if (owner.kind == "platform" and isinstance(owner.reason, str) and owner.reason.strip()
                and not (owner.scope or owner.parents)):
            return
        if (owner.kind == "organisation" and not owner.reason and bool(owner.scope) != bool(owner.parents)
                and len(set(owner.parents)) == len(owner.parents)):
            return
    raise ValueError(f"{name}: invalid owner {owner!r}")


def check_tables(tables, declarations):
    exact("tables", tables, declarations)

    def follow(name, chain):
        if name in chain:
            raise ValueError(f"{name}: circular ownership through {chain}")
        table, owner = tables[name], declarations[name].owner
        check_owner(name, owner)
        if owner.kind == "platform":
            if chain:
                raise ValueError(f"{chain}: platform parent {name}")
            return
        if owner.scope:
            key = "id" if name == "organisations" else "organisation_id"
            if owner.scope != key or key not in table.c or table.c[key].nullable:
                raise ValueError(f"{name}: missing required direct scope {key}")
            return
        for key, parent in owner.parents:
            if parent not in tables or key not in table.c:
                raise ValueError(f"{name}: unknown link {key} to {parent}")
            column = table.c[key]
            if declarations[name].logical_key:
                if not column.primary_key or column.foreign_keys or key != parent.removesuffix("s") + "_id":
                    raise ValueError(f"{name}.{key}: invalid logical key to {parent}")
            elif not any(fk.target_fullname == f"{parent}.id" for fk in column.foreign_keys):
                raise ValueError(f"{name}.{key}: no foreign key to {parent}")
            if column.nullable and len(owner.parents) == 1:
                raise ValueError(f"{name}.{key}: nullable ownership path")
            follow(parent, (*chain, name))

    for name, table in tables.items():
        follow(name, ())
        exact(f"{name} stored formats", (c.name for c in table.c if isinstance(c.type, (JSON, LargeBinary))),
              declarations[name].stored.split())


def symbol(node):
    if isinstance(node, ast.Call):
        return symbol(node.func)
    return getattr(node, "id", getattr(node, "attr", None))


def argument(call, key, position=None):
    if position is not None and len(call.args) > position:
        return call.args[position]
    return next((kw.value for kw in call.keywords if kw.arg == key), None)


def literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    raise ValueError(f"dynamic registration: {ast.unparse(node) if node else 'missing name'}")


def check_migration(source):
    created = set()
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or symbol(call) not in {"create_table", "add_column"}:
            continue
        table = argument(call, "table_name", 0)
        if symbol(call) == "create_table":
            table_name = literal(table)
            if table_name not in t.TABLES:
                raise ValueError(f"undeclared migration table {table_name}")
            created.add(table_name)
        for col in [*call.args, *(kw.value for kw in call.keywords)]:
            if not isinstance(col, ast.Call) or symbol(col) != "Column":
                continue
            if symbol(argument(col, "type_", 1)) in {"JSON", "JSONB", "LargeBinary"}:
                name = literal(argument(col, "name", 0))
                table_name = literal(table)
                if table_name not in t.TABLES or name not in t.TABLES[table_name].stored.split():
                    raise ValueError(f"undeclared stored format {table_name}.{name}")
    return created


def registered(inventory, key, found):
    if key not in inventory:
        raise ValueError(f"undeclared {key} in tenancy.py")
    owner = inventory[key]
    check_owner(key, owner)
    if inventory is t.JOB_PAYLOADS and owner != t.scoped("jobs"):
        raise ValueError(f"{key}: payload must follow jobs")
    if owner.kind == "organisation" and (
        owner.scope not in t.TABLES or t.TABLES[owner.scope].owner.kind != "organisation"
    ):
        raise ValueError(f"{key}: invalid organisation scope {owner.scope!r}")
    found.add(key)


def mapping(value):
    return (isinstance(value, ast.Dict) and not value.keys or
            isinstance(value, ast.Call) and (
                symbol(value) in {"OrderedDict", "WeakKeyDictionary", "defaultdict"} or
                symbol(value) == "dict" and not (value.args or value.keywords)))


def module_storage(tree):
    """Process-wide mappings, memoized functions and named format contracts."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(symbol(d) in {"cache", "lru_cache"} for d in node.decorator_list):
                yield t.CACHES, node.name
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            pairs = [(target, node.value)]
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                pairs = zip(target.elts, node.value.elts, strict=True)
            for item, value in pairs:
                if not isinstance(item, ast.Name):
                    continue
                name = item.id
                if name == "JOB_KIND" or name.endswith("_JOB_KIND"):
                    yield t.JOB_PAYLOADS, literal(value)
                elif re.search(r"(?:^|_)(?:FORMATS?|SCHEMA_VERSION|MANIFEST_VERSION|EVIDENCE_VERSION)$", name):
                    yield t.FORMATS_BY_WRITER, name
                elif (mapping(value) or symbol(value) in {"cache", "lru_cache"}
                      or name.upper().endswith(("_CACHE", "CACHE_NAMESPACE", "CACHE_NAMESPACES"))):
                    yield t.CACHES, name


def module_name(path):
    return path.with_suffix("").relative_to(path.parts[0]).as_posix()


def choices(node, bindings):
    if isinstance(node, ast.IfExp):
        return choices(node.body, bindings) | choices(node.orelse, bindings)
    if isinstance(node, (ast.Name, ast.Attribute)) and symbol(node) in bindings:
        return choices(bindings[symbol(node)], {})
    return {literal(node)}


def job_kinds(call, module, bindings):
    kind = argument(call, "kind")
    if kind is None:
        unpacked = argument(call, None)
        values = bindings.get(symbol(unpacked))
        if isinstance(values, ast.Call) and symbol(values) == "dict":
            kind = argument(values, "kind")
    if module == "api/services/jobs" and isinstance(kind, ast.Attribute):
        if ast.unparse(kind) == "value.kind":
            kinds = get_args(JobInput.model_fields["kind"].annotation)
            if not kinds:
                raise ValueError("dynamic JobInput.kind")
            return kinds
        if ast.unparse(kind) == "staffing.FILL_OPTIONS_JOB_KIND":
            from apps.api.services.staffing import FILL_OPTIONS_JOB_KIND
            return {FILL_OPTIONS_JOB_KIND}
    return choices(kind, bindings)


def file_writer(call):
    if symbol(call) in {"write_text", "write_bytes"}:
        return True
    if symbol(call) == "dump":
        return ast.unparse(call.func) == "json.dump"
    if symbol(call) not in {"open", "fdopen"}:
        return False
    mode = argument(call, "mode", 1)
    if isinstance(call.func, ast.Attribute) and len(call.args) == 1 and mode is None:
        mode = call.args[0]
    return isinstance(mode, ast.Constant) and re.fullmatch(r"[rwaxtb+]*[wax+][rwaxtb+]*", str(mode.value))


def check_python(path, source):
    tree = ast.parse(source, filename=str(path))
    module = module_name(path)
    found = set()
    for inventory, name in module_storage(tree):
        key = name if inventory is t.JOB_PAYLOADS else f"{module}:{name}"
        registered(inventory, key, found)

    jobs, projections = {"Job"}, {"cached", "cached_department"}
    functions, bindings, calls = [], {}, []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            calls.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if ((node.module or "").endswith("read_projections")
                        and alias.name in {"cached", "cached_department", "_store"}):
                    projections.add(alias.asname or alias.name)
                if alias.name == "Job":
                    jobs.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = node.value if target.id not in bindings else None
                    if symbol(node.value) == "OrderedDict":
                        registered(t.CACHES, f"{module}:{target.id}", found)
                if isinstance(target, ast.Subscript) and symbol(target.value) == "info" and mapping(node.value):
                    registered(t.CACHES, "session:" + literal(target.slice), found)

    for call in calls:
        name = symbol(call)
        if name in jobs:
            for kind in job_kinds(call, module, bindings):
                registered(t.JOB_PAYLOADS, kind, found)
        row = (name == "dict" and {"workspace_id", "audience", "kind", "stamp", "value"}
               <= {k.arg for k in call.keywords})
        if (name in projections and (call.args or call.keywords)) or name == "WorkspaceReadProjection" or row:
            kind = argument(call, "kind", 2)
            if module == "api/services/read_projections" and symbol(kind) == "kind":
                continue  # forwarding the caller's namespace
            if isinstance(kind, ast.Name):
                from apps.api.snapshots import REVIEW_CURRENCY_PROJECTION
                bindings["REVIEW_CURRENCY_PROJECTION"] = ast.Constant(REVIEW_CURRENCY_PROJECTION)
                if kind.id in bindings:
                    kind = bindings[kind.id]
            for key in choices(kind, bindings):
                registered(t.CACHES, f"projection:{key}", found)
        if (name == "setdefault" and isinstance(call.func, ast.Attribute) and symbol(call.func.value) == "info"
                and len(call.args) > 1 and (isinstance(call.args[1], ast.Dict) or mapping(call.args[1]))):
            registered(t.CACHES, "session:" + literal(call.args[0]), found)
        if file_writer(call):
            _, writer = max(((f.lineno, f.name) for f in functions if f.lineno <= call.lineno <= f.end_lineno),
                            default=(0, "module"))
            registered(t.FORMATS_BY_WRITER, f"{module}:{writer}:{name}", found)
    return found


def check_web(path, source):
    found = set()
    for name in re.findall(r"^(?:export )?(?:const|let|var)\s+(\w*cache)\b", source, re.M | re.I):
        registered(t.CACHES, f"{module_name(path)}:{name}", found)
    # Match the key or key factory, including the push preference wrapper.
    writer = r"(?:localStorage|sessionStorage)\s*\??\.\s*setItem|caches\s*\.\s*open"
    if path.stem == "pwa":
        writer += r"|\bstore"
    for match in re.finditer(rf"({writer})\s*\(\s*([^\s,(+)]+)", source):
        call, name = match.groups()
        if path.stem == "pwa" and name == "key" and call != "store":
            continue
        inventory = t.CACHES if call.startswith("caches") else t.FORMATS_BY_WRITER
        registered(inventory, module_name(path) + ":" + name.strip("'\""), found)
    # The shared writer that keeps a value under each storage name in use (storage_names.ts): its caller owns the key.
    for name in re.findall(r"\bstore\s*\(\s*(?:localStorage|sessionStorage)\s*,\s*([^\s,(+)]+)", source):
        registered(t.FORMATS_BY_WRITER, module_name(path) + ":" + name.strip("'\""), found)
    return found


def check_row_security(migrations):
    """Compare the row security lists with the migration sources; the PostgreSQL test compares them with a database."""
    exact("row security migrations", (name for name, source in migrations.items()
          if re.search(r"ROW\s+LEVEL\s+SECURITY|(CREATE|ALTER|DROP)\s+POLICY", source, re.I)), t.ROW_SECURITY_MIGRATIONS)
    listed = (*t.ROW_SECURITY_ENFORCED, *t.ROW_SECURITY_DORMANT)
    if len(set(listed)) != len(listed):
        raise ValueError("row security: a table is listed twice in tenancy.py")
    for name in listed:
        if name not in t.TABLES or t.TABLES[name].owner.kind != "organisation":
            raise ValueError(f"row security: {name} is not an organisation-owned table in tenancy.py")


def check_repository():
    check_tables(Base.metadata.tables, t.TABLES)
    check_row_security({path.stem: path.read_text(encoding="utf-8")
                        for path in Path("migrations/versions").glob("*.py")})
    created, found = set(), set()
    for path in Path("migrations/versions").rglob("*.py"):
        created.update(check_migration(path.read_text(encoding="utf-8")))
    exact("migrated tables", created, t.TABLES)
    for root in ("apps", "packages"):
        for path in Path(root).rglob("*.py"):
            found.update(check_python(path, path.read_text(encoding="utf-8")))
    for root in ("apps/web/src", "apps/web/public"):
        for path in Path(root).rglob("*"):
            if path.suffix in {".ts", ".js", ".tsx", ".jsx"}:
                found.update(check_web(path, path.read_text(encoding="utf-8")))
    exact("registered storage", found, t.JOB_PAYLOADS | t.CACHES | t.FORMATS_BY_WRITER)


if __name__ == "__main__":
    check_repository()
