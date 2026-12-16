"""Tool schemas and validated argument bindings from the browser's registered read routes."""
from dataclasses import dataclass
from datetime import date, timedelta
from typing import get_args, get_origin

from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, TypeAdapter, create_model

from packages.contracts import schemas as s
from packages.contracts.agent_tools import AgentTool, TOOLS


@dataclass(frozen=True)
class ToolRoute:
    spec: AgentTool
    route: APIRoute
    input: type[BaseModel]
    input_schema: dict
    output_schema: dict
    wraps_list: bool

    def declaration(self):
        return {
            "name": self.spec.name,
            "title": self.spec.title,
            "description": self.spec.description,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        }

    def location(self, parsed, person_id):
        query = parsed.model_dump(mode="json", exclude_unset=True, exclude_none=True)
        for alias, name in self.spec.aliases:
            query[name] = query.pop(alias)
        for key, binding in self.spec.bound:
            query[key] = person_id if binding == "person" else (
                date.fromisoformat(query["start"]) + timedelta(days=1)).isoformat()
        path_values = {key: query.pop(key) for key in self.route.param_convertors}
        return str(self.route.url_path_for(self.route.name, **path_values)), query


def compile_tool(spec, route):
    if route.response_model is None:
        raise ValueError(f"Agent tool {spec.name} requires a route response model")
    path_params = {param.name: param for param in route.dependant.path_params}
    query_params = {param.name: param for param in route.dependant.query_params}
    inputs = {}
    aliases = dict(spec.aliases)
    for name in spec.arguments:
        route_name = aliases.get(name, name)
        if route_name in path_params:
            inputs[name] = (s.ID, ...)
            continue
        param = query_params[route_name]
        annotation = param.field_info.rebuild_annotation()
        default = ... if param.field_info.is_required() or name in spec.required else param.field_info.default
        if name in spec.required:
            annotation, = (item for item in get_args(annotation) if item is not type(None))
        inputs[name] = (annotation, default)
    args = create_model(spec.name + "_arguments", __config__=ConfigDict(extra="forbid"), **inputs)
    wraps_list = get_origin(route.response_model) is list
    output = create_model(spec.name + "_result", items=(route.response_model, ...)) if wraps_list else route.response_model
    schema = {"type": "object", **TypeAdapter(output).json_schema(mode="serialization")}
    return ToolRoute(spec, route, args, args.model_json_schema(), schema, wraps_list)


def tool_routes(routes):
    reads = {route.path: route for route in routes if isinstance(route, APIRoute) and route.methods == {"GET"}}
    return {spec.name: compile_tool(spec, reads[spec.path]) for spec in TOOLS}
