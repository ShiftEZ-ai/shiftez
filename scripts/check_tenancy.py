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

PLATFORM_PERSON_LINK = ("identities", "person_id")
TENANT_KEYS = {"workspace_id"}
# Mutable containers: an empty builtin, or any of these library types, kept beyond one call is a store.
COLLECTIONS = {f"collections.{n}" for n in ("OrderedDict", "defaultdict", "Counter", "deque", "ChainMap")} | {
    f"weakref.{n}" for n in ("WeakKeyDictionary", "WeakValueDictionary", "WeakSet")}
CACHE_WRAPPERS = {"functools.cache", "functools.lru_cache"}
FILE_COPIES = {f"shutil.{n}" for n in ("copy", "copy2", "copyfile", "copytree", "move")}
LOG_FILES = {"logging.FileHandler", "logging.basicConfig"} | {
    f"logging.handlers.{n}" for n in ("RotatingFileHandler", "TimedRotatingFileHandler", "WatchedFileHandler")}
APPS = {"fastapi.FastAPI", "starlette.applications.Starlette"}
EMBEDDED_DATABASES = {"sqlite3.connect", "shelve.open"}
# Openers whose mode argument (second, default read) decides whether they write.
MODE_OPENERS = {"open", "fdopen", "zipfile.ZipFile", "tarfile.open", "tarfile.TarFile", "gzip.open", "bz2.open",
                "lzma.open", "dbm.open"}
WRITE_MODE = re.compile(r"[rtb]*[waxcn+][rwaxtbcn+]*(?:[:|]\w*)?")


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

    def platform_links(name, table):
        """Platform rows never point into a tenant; a sign-in identity may name its person, and nothing else."""
        for column in table.c:
            targets = {fk.target_fullname for fk in column.foreign_keys
                       if declarations[fk.target_fullname.split(".")[0]].owner.kind != "platform"}
            if (name, column.name, targets) == (*PLATFORM_PERSON_LINK, {"people.id"}) and column.nullable:
                continue
            if targets or column.name in TENANT_KEYS:
                raise ValueError(f"{name}.{column.name}: platform table links to tenant data {sorted(targets)}")

    for name, table in tables.items():
        follow(name, ())
        if declarations[name].owner.kind == "platform":
            platform_links(name, table)
        exact(f"{name} stored formats", (c.name for c in table.c if isinstance(c.type, (JSON, LargeBinary))),
              declarations[name].stored.split())
        secret_columns = declarations[name].secret_columns
        if len(set(secret_columns)) != len(secret_columns) or not set(secret_columns) <= {c.name for c in table.c}:
            raise ValueError(f"{name} secret columns: unknown or duplicate {secret_columns}")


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


def imports(nodes):
    """Local name -> imported dotted name, so renamed helpers and modules resolve."""
    names = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.partition(".")[0]
                names[alias.asname or root] = alias.name if alias.asname else root
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def resolves(node, names, wanted, bare=False):
    """The callee is one of `wanted` through imports, or, with `bare`, by its own name when that is not imported."""
    if bare and isinstance(node, ast.Name) and node.id not in names:
        return any(w.rpartition(".")[2] == node.id for w in wanted)
    if isinstance(node, ast.Name):
        return names.get(node.id, node.id) in wanted
    if not isinstance(node, ast.Attribute) or not any(w.endswith("." + node.attr) for w in wanted):
        return False
    dotted = ast.unparse(node).split(".")
    return bool(dotted) and ".".join([names.get(dotted[0], dotted[0]), *dotted[1:]]) in wanted


def memo(node, names):
    """A functools cache, called directly, as a decorator or as a decorator factory."""
    return (symbol(node) in {"cache", "lru_cache"} or resolves(node, names, CACHE_WRAPPERS, bare=True)
            or isinstance(node, ast.Call) and memo(node.func, names))


def store(value, names):
    """A value that keeps entries: an empty builtin container, a collections or weakref container, or a memo."""
    if isinstance(value, ast.Dict):
        return not value.keys
    if isinstance(value, ast.List):
        return not value.elts
    if not isinstance(value, ast.Call):
        return False
    if isinstance(value.func, ast.Name) and value.func.id in {"dict", "list", "set"} and value.func.id not in names:
        return not (value.args or value.keywords)
    return mapping(value) or resolves(value.func, names, COLLECTIONS, bare=True) or memo(value, names)


def pairs(target, value):
    """(target, value) for each assigned target; None when an unpacked value is unknown. Split text is text."""
    if isinstance(target, ast.Starred):
        target = target.value
    if not isinstance(target, (ast.Tuple, ast.List)):
        yield target, value
    elif (isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts)
          and not any(isinstance(e, ast.Starred) for e in [*target.elts, *value.elts])):
        for item, part in zip(target.elts, value.elts, strict=True):
            yield from pairs(item, part)
    elif not (isinstance(value, ast.Call) and symbol(value) in {
            "partition", "rpartition", "split", "rsplit", "range"}):
        for item in target.elts:
            yield from pairs(item, None)


def assignments(node):
    if isinstance(node, ast.Assign):
        for target in node.targets:
            yield from pairs(target, node.value)
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        yield from pairs(node.target, node.value)


def statements(body):
    """One scope's statements, including those in conditional, loop, try, with and match blocks."""
    for node in body:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from statements(getattr(node, field, ()))
        for clause in [*getattr(node, "handlers", ()), *getattr(node, "cases", ())]:
            yield from statements(clause.body)


def own(function):
    """Nodes of one function, without the functions and classes nested in it."""
    pending = list(ast.iter_child_nodes(function))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            pending.extend(ast.iter_child_nodes(node))


def functions_in(node):
    return [f for f in ast.walk(node) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            and f is not node]


def factory(function, names):
    return function.name == "create_app" or any(
        isinstance(c, ast.Call) and resolves(c.func, names, APPS) for c in ast.walk(function))


def factory_storage(function, names):
    """Values an app factory makes once and its nested functions close over, so they live as long as the app.
    A nested function's own locals are made afresh by each call."""
    kept = {n.id for inner in functions_in(function) for n in ast.walk(inner)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    for node in own(function):
        for target, value in assignments(node):
            if isinstance(target, ast.Name) and target.id in kept and store(value, names):
                yield t.CACHES, target.id


def scope_storage(body, names, prefix=""):
    """Module and class attributes: mappings, collections, memoized functions and named format contracts."""
    module = not prefix
    for node in statements(body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(memo(d, names) for d in node.decorator_list):
                yield t.CACHES, prefix + node.name
            if factory(node, names):
                yield from factory_storage(node, names)
        elif isinstance(node, ast.ClassDef):
            yield from scope_storage(node.body, names, f"{prefix}{node.name}.")
        elif (not module and isinstance(node, ast.AnnAssign)
              and "ClassVar" not in ast.unparse(node.annotation)):
            continue  # a field default, copied into each instance
        for item, value in assignments(node):
            if not isinstance(item, ast.Name):
                continue
            name = item.id
            if value is None:
                raise ValueError(f"dynamic registration: unpacked {ast.unparse(node.value)}")
            if module and (name == "JOB_KIND" or name.endswith("_JOB_KIND")):
                yield t.JOB_PAYLOADS, literal(value)
            elif module and re.search(r"(?:^|_)(?:FORMATS?|SCHEMA_VERSION|MANIFEST_VERSION|EVIDENCE_VERSION)$", name):
                yield t.FORMATS_BY_WRITER, name
            elif store(value, names) or module and name.upper().endswith(
                    ("_CACHE", "CACHE_NAMESPACE", "CACHE_NAMESPACES")):
                yield t.CACHES, prefix + name


def module_storage(tree, names, nodes):
    """Process-wide storage: module and class attributes, globals set in functions and app state."""
    yield from scope_storage(tree.body, names)
    for function in (node for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))):
        shared = {n for g in ast.walk(function) if isinstance(g, ast.Global) for n in g.names}
        for node in own(function) if shared else ():
            for item, value in assignments(node):
                if isinstance(item, ast.Name) and item.id in shared and value is not None and store(value, names):
                    yield t.CACHES, item.id
    for node in nodes:
        for item, value in assignments(node) if isinstance(node, (ast.Assign, ast.AnnAssign)) else ():
            holder = getattr(item, "value", None)
            if (isinstance(item, ast.Attribute) and isinstance(holder, ast.Attribute) and holder.attr == "state"
                    and symbol(holder.value) == "app" and value is not None and store(value, names)):
                yield t.CACHES, f"app.state.{item.attr}"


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


def modes(node, bindings):
    """The text modes a mode argument can take, or None when it is computed from something unknown."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        body, orelse = modes(node.body, bindings), modes(node.orelse, bindings)
        return None if body is None or orelse is None else body | orelse
    if isinstance(node, ast.Name) and bindings.get(node.id) is not None:
        return modes(bindings[node.id], {})
    return None


def file_writer(call, names, bindings):
    """Calls that create or change a file: writes, archives, copies, embedded databases and log files."""
    if symbol(call) in {"write_text", "write_bytes"} or resolves(call.func, names, FILE_COPIES):
        return True
    if symbol(call) == "dump":
        return ast.unparse(call.func) == "json.dump" or resolves(call.func, names, {"json.dump"})
    if resolves(call.func, names, LOG_FILES):
        return symbol(call) != "basicConfig" or argument(call, "filename") is not None
    if resolves(call.func, names, EMBEDDED_DATABASES):
        target = argument(call, "database", 0) or argument(call, "filename")
        return not (isinstance(target, ast.Constant) and target.value == ":memory:")
    if resolves(call.func, names, {"os.open"}):
        flags = argument(call, "flags", 1) or ast.Constant(0)
        flags = {n.attr for n in ast.walk(flags) if isinstance(n, ast.Attribute)}
        return not flags or bool(flags & {"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"})
    if not (symbol(call) in {"open", "fdopen"} or resolves(call.func, names, MODE_OPENERS, bare=True)):
        return False
    mode = argument(call, "mode", 1) or argument(call, "flag")
    if isinstance(call.func, ast.Attribute) and len(call.args) == 1 and mode is None:
        mode = call.args[0] if modes(call.args[0], bindings) else None  # path.open("w")
    if mode is None:
        return False
    found = modes(mode, bindings)
    return found is None or any(WRITE_MODE.fullmatch(m) for m in found)


def check_python(path, source):
    tree = ast.parse(source, filename=str(path))
    module = module_name(path)
    nodes = list(ast.walk(tree))
    found, names = set(), imports(nodes)
    for inventory, name in module_storage(tree, names, nodes):
        key = name if inventory is t.JOB_PAYLOADS else f"{module}:{name}"
        registered(inventory, key, found)

    jobs, projections = {"Job"}, {"cached", "cached_department"}
    functions, bindings, calls = [], {}, []
    for node in nodes:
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
        if file_writer(call, names, bindings):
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


def check_repository():
    check_tables(Base.metadata.tables, t.TABLES)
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
