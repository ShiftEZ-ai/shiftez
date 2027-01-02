#!/usr/bin/env python3
"""Generate the Python-owned TypeScript contract surface for the v2 web client."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): plain(v)
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (tuple, set, frozenset)):
        return [plain(v) for v in sorted(value, key=repr)]
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def dumped(value: Any) -> str:
    return json.dumps(
        plain(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def dumped_registry(
    entries: dict[str, Any], *, expand: tuple[str, ...] = (), indent: str = ""
) -> str:
    """Keep independent entries on separate lines and their payloads compact."""
    rows = []
    for key, value in sorted(entries.items()):
        payload = (
            dumped_registry(value, indent=indent + "  ")
            if key in expand
            else dumped(value)
        )
        rows.append(f"{indent}  {dumped(key)}: {payload}")
    return "{\n" + ",\n".join(rows) + "\n" + indent + "}"


TS_RESERVED_WORDS = {
    "any",
    "boolean",
    "bigint",
    "enum",
    "false",
    "implements",
    "infer",
    "interface",
    "keyof",
    "never",
    "null",
    "number",
    "object",
    "package",
    "private",
    "protected",
    "public",
    "readonly",
    "static",
    "string",
    "symbol",
    "true",
    "type",
    "undefined",
    "unknown",
    "void",
}


def typescript_name(name: str) -> str:
    """Return a stable identifier for a component schema name."""
    identifier = re.sub(r"[^A-Za-z0-9_$]", "_", name)
    if not identifier or not re.match(r"[A-Za-z_$]", identifier[0]):
        identifier = "_" + identifier
    if identifier in TS_RESERVED_WORDS:
        identifier += "_"
    return identifier


def component_name_map(
    schemas: dict[str, Any], reserved: set[str] | None = None
) -> dict[str, str]:
    """Map every OpenAPI component name to a valid, collision-free TypeScript name."""
    names: dict[str, str] = {}
    used = set(reserved or ())
    for name in sorted(schemas):
        base = typescript_name(name)
        identifier = base
        suffix = 2
        while identifier in used:
            identifier = f"{base}_{suffix}"
            suffix += 1
        names[name] = identifier
        used.add(identifier)
    return names


def _union(values: list[str]) -> str:
    unique = list(dict.fromkeys(value for value in values if value))
    return " | ".join(unique) or "unknown"


def ts_type(
    schema: dict[str, Any],
    definitions: dict[str, Any] | None = None,
    component_names: dict[str, str] | None = None,
) -> str:
    if not isinstance(schema, dict):
        return "unknown"
    if "$ref" in schema:
        reference = schema["$ref"].rsplit("/", 1)[-1]
        rendered = (
            (component_names or {}).get(reference, "unknown")
            if component_names is not None
            else reference
        )
    elif "const" in schema:
        rendered = json.dumps(schema["const"], ensure_ascii=False)
    elif "enum" in schema:
        rendered = _union(
            [json.dumps(value, ensure_ascii=False) for value in schema["enum"]]
        )
    elif any(key in schema for key in ("anyOf", "oneOf", "allOf")):
        key = next(key for key in ("anyOf", "oneOf", "allOf") if key in schema)
        values = [ts_type(item, definitions, component_names) for item in schema[key]]
        if key == "allOf":
            rendered = " & ".join(values) or "unknown"
        else:
            rendered = _union(values)
    else:
        kind = schema.get("type")
        if isinstance(kind, list):
            rendered = _union(
                [
                    ts_type({**schema, "type": item}, definitions, component_names)
                    for item in kind
                ]
            )
        elif kind in {"integer", "number"}:
            rendered = "number"
        elif kind == "boolean":
            rendered = "boolean"
        elif kind == "string":
            rendered = "File" if schema.get("format") == "binary" else "string"
        elif kind == "null":
            rendered = "null"
        elif kind == "array":
            item_type = ts_type(schema.get("items", {}), definitions, component_names)
            rendered = f"Array<{item_type}>"
        elif (
            kind == "object"
            or "properties" in schema
            or "additionalProperties" in schema
        ):
            properties = schema.get("properties") or {}
            required = set(schema.get("required", ()))
            members = [
                f"{json.dumps(name, ensure_ascii=False)}"
                f"{'?' if name not in required else ''}: "
                f"{ts_type(value, definitions, component_names)};"
                for name, value in sorted(properties.items())
            ]
            additional = schema.get("additionalProperties")
            if additional is True or isinstance(additional, dict):
                additional_type = (
                    "unknown"
                    if additional is True
                    else ts_type(additional, definitions, component_names)
                )
                members.append(f"[key: string]: {additional_type};")
            elif not properties and additional is not False:
                members.append("[key: string]: unknown;")
            rendered = "{ " + " ".join(members) + " }"
        else:
            rendered = "unknown"
    if (
        schema.get("nullable")
        and rendered != "null"
        and "null" not in rendered.split(" | ")
    ):
        rendered = f"{rendered} | null"
    return rendered


def model_schemas() -> dict[str, dict[str, Any]]:
    from pydantic import BaseModel
    from packages.contracts import schemas as contract

    found: dict[str, dict[str, Any]] = {}
    for name, value in vars(contract).items():
        if (
            isinstance(value, type)
            and issubclass(value, BaseModel)
            and value.__module__ == contract.__name__
        ):
            try:
                schema = value.model_json_schema()
            except (TypeError, ValueError):
                continue
            defs = schema.pop("$defs", {})
            found.update(defs)
            found[name] = schema
    return found


def build_app():
    os.environ.setdefault("ROTA_ENV", "test")
    os.environ.setdefault("ROTA_ALLOW_DISPOSABLE_TEST_DB", "yes")
    from apps.api.main import create_app
    from apps.api.settings import Settings

    return create_app(Settings(environment="test", database_url="sqlite:///:memory:"))


def type_file() -> str:
    from packages.contracts import schemas as s
    from apps.api.commands import COMMAND_PERMISSIONS, command_roles

    # /api/me exposes action permissions. Keep the account invite gate tied to
    # the command's actual admin-only guard, independently of role selection.
    if set(command_roles(s.Command(kind="account.invite"))) != set(s.PERMISSIONS["role.grant"]):
        raise ValueError("Recheck account.invite authority in People & roles")
    definitions = model_schemas()
    invite_fields = {
        key: field for key, field in definitions["AccountInvite"]["properties"].items()
        if field.get("type") == "string"
    }
    limits = {
        name: value
        for name, value in vars(s).items()
        if name.endswith("_LIMITS") and isinstance(value, (dict, list, tuple))
    }
    lines = [
        "// GENERATED by scripts/generate_web_v2_contracts.py. Do not edit by hand.",
        "",
        "export type JsonValue = string | number | boolean | null | JsonValue[] | "
        "{ [key: string]: JsonValue };",
        "",
    ]
    for name in sorted(definitions):
        lines.append(f"export type {name} = {ts_type(definitions[name], definitions)};")
    lines += [
        "",
        f"export const CAPABILITY = {dumped(s.CAPABILITIES)} as const;",
        "export type Capability = keyof typeof CAPABILITY;",
        f"export const ROLE_NAMES = {dumped(list(s.ROLE_NAMES))} as const;",
        f"export const EXPLICIT_ROLES = {dumped(sorted(s.EXPLICIT_ROLES))} as const;",
        f"export const ROLE_LABELS = {dumped(s.ROLE_LABELS)} as const;",
        f"export const ROLE_GRANT_PERMISSIONS = {dumped(s.ROLE_GRANT_PERMISSIONS)} as const;",
        f"export const INVITE_FIELDS = {dumped(invite_fields)} as const;",
        "export const ALWAYS_MANDATORY_KINDS = "
        f"{dumped(sorted(s.ALWAYS_MANDATORY_KINDS))} as const;",
        f"export const LIMITS = {dumped_registry(limits)} as const;",
        f"export const COMMAND_NAMES = {dumped(sorted(COMMAND_PERMISSIONS))} as const;",
        "export type CommandName = typeof COMMAND_NAMES[number];",
        "",
    ]
    return "\n".join(lines)


def descriptor_file() -> str:
    from apps.api.commands import command_roles
    from apps.api.services.bulk_selection import collection_readers
    from packages.contracts import schemas as s
    from packages.contracts import tenancy

    collections = s.bulk_collection_registry(command_roles, collection_readers)
    for _name, descriptor in collections.items():
        schema_name = descriptor.get("schema")
        model = getattr(s, schema_name, None) if schema_name else None
        descriptor["json_schema"] = (
            model.model_json_schema() if model is not None else {}
        )
        for _field_name, field in descriptor.get("fields", {}).items():
            kind = field.get("kind")
            field["widget"] = (
                "date"
                if kind == "date"
                else "multiselect"
                if field.get("ref") and kind == "multi"
                else "select"
                if field.get("ref")
                else "text"
            )
    settings_models = (
        s.DepartmentSettingsInput,
        s.OrganisationSettingsInput,
        s.PlanningSettingsInput,
        s.BulkSettings,
        s.SessionSettingsInput,
    )
    settings = {}
    for model in settings_models:
        settings[model.__name__] = {
            "schema": model.model_json_schema(),
            "fields": sorted(model.model_fields),
            "widget_hints": {
                name: {"title": field.title, "description": field.description}
                for name, field in model.model_fields.items()
                if field.title or field.description
            },
        }
    body = {
        "collections": collections,
        "settings": settings,
        "tenancy": {name: table.owner.kind for name, table in tenancy.TABLES.items()},
        "search": {"query": "q", "pagination": ["limit", "offset", "before"]},
        "detail_sections": ["overview", "fields", "history", "children"],
    }
    descriptors = dumped_registry(body, expand=("collections", "settings", "tenancy"))
    return (
        "// GENERATED by scripts/generate_web_v2_contracts.py. Do not edit by hand.\n\n"
        "export interface CollectionDescriptor { readonly [key: string]: unknown; }\n"
        "export interface SettingsDescriptor { readonly [key: string]: unknown; }\n"
        "export const DESCRIPTORS = "
        f"{descriptors} as const satisfies {{"
        "collections: Record<string, CollectionDescriptor>; "
        "settings: Record<string, SettingsDescriptor>; "
        "readonly [key: string]: unknown;};\n"
        "export const COLLECTION_DESCRIPTORS = DESCRIPTORS.collections;\n"
        "export const SETTINGS_DESCRIPTORS = DESCRIPTORS.settings;\n"
    )


def openapi_file() -> str:
    app = build_app()
    spec = app.openapi()
    schemas = spec.get("components", {}).get("schemas", {}) or {}
    component_names = component_name_map(
        schemas, {"ApiOperation", "ApiPaths", "ApiPath"}
    )
    paths: dict[str, Any] = {}
    for path, operations in sorted(spec.get("paths", {}).items()):
        if path == "/assets-v2" or path.startswith("/assets-v2/"):
            continue
        methods = {}
        for method, operation in sorted(operations.items()):
            if method not in {
                "get",
                "post",
                "put",
                "patch",
                "delete",
                "head",
                "options",
            }:
                continue
            params = [
                {
                    "name": item.get("name"),
                    "in": item.get("in"),
                    "required": item.get("required", False),
                    "schema": item.get("schema", {}),
                }
                for item in operation.get("parameters", [])
            ]
            responses = {
                code: value.get("content", {})
                .get("application/json", {})
                .get("schema", {})
                for code, value in sorted(operation.get("responses", {}).items())
            }
            methods[method.upper()] = {
                "parameters": params,
                "request": operation.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema"),
                "responses": responses,
            }
        if methods:
            paths[path] = methods
    lines = [
        "// GENERATED by scripts/generate_web_v2_contracts.py. Do not edit by hand.",
        "",
        "export const API_OPENAPI_VERSION = "
        f"{json.dumps(spec.get('openapi', '3.1.0'))} as const;",
        "",
        "// OpenAPI component schemas. References use the deterministic names above.",
    ]
    lines.extend(
        f"export type {component_names[name]} = "
        f"{ts_type(schema, schemas, component_names)};"
        for name, schema in sorted(schemas.items())
    )
    lines += [
        "",
        "export interface ApiOperation { readonly parameters: readonly unknown[]; "
        "readonly request?: unknown; readonly responses: "
        "Readonly<Record<string, unknown>>; }",
        "export interface ApiPaths {",
    ]
    for path, methods in paths.items():
        lines.append(f"  {json.dumps(path)}: {{")
        for method, operation in methods.items():
            request = (
                ts_type(operation["request"], schemas, component_names)
                if operation["request"]
                else "undefined"
            )
            responses = (
                " | ".join(
                    ts_type(schema, schemas, component_names)
                    for schema in operation["responses"].values()
                    if schema
                )
                or "undefined"
            )
            parameter_type = ts_type(
                {"type": "array", "items": {"type": "object", "properties": {}}},
                schemas,
                component_names,
            )
            lines.append(
                f"    {method}: {{ parameters: {parameter_type}; "
                f"request: {request}; response: {responses}; }};"
            )
        lines.append("  };")
    lines += ["}", "export type ApiPath = keyof ApiPaths;", ""]
    return "\n".join(lines)


def generate(out: Path) -> dict[str, str]:
    return {
        "types.ts": type_file(),
        "descriptors.ts": descriptor_file(),
        "openapi.ts": openapi_file(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / "apps/web-v2/src/contracts")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    files = generate(args.out)
    if args.check:
        drift = [
            str(args.out / name)
            for name, content in files.items()
            if not (args.out / name).is_file()
            or (args.out / name).read_text(encoding="utf-8") != content
        ]
        if drift:
            print("Generated contract drift: " + ", ".join(drift), file=sys.stderr)
            return 1
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (args.out / name).write_text(content, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
