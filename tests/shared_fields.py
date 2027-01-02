"""Request and response field validators built once per test worker, as a server builds them once per process.

Every test app declares the same routes, and FastAPI builds a pydantic validator for each of their fields: half the cost of
an app. A validator never changes once it is built, and depends on the field's annotation, constraints and attributes and on
nothing else of the app. Fields share one exactly when all of that can be written down in values that nobody can change and
that stay as long as the worker, and is the same. A field with a configuration, with a class or function that a test made, or
with anything this file does not know gets its own."""
from functools import wraps
import sys
from types import BuiltinFunctionType, FunctionType, UnionType
from typing import Annotated, Literal, Union, get_args, get_origin

from annotated_types import BaseMetadata
from fastapi._compat import v2
from pydantic import AfterValidator, BeforeValidator, StringConstraints
from pydantic._internal._fields import PydanticMetadata

LIMIT = 2000
_built = {}


class _Own(Exception):
    """This field gets a validator of its own."""


def _written_down(value):
    kind = type(value)
    if value is None or value is type(None) or kind in (bool, int, float, str, bytes):
        return kind, value
    if kind in (list, tuple):
        return kind, tuple(map(_written_down, value))
    if kind is dict:
        return kind, tuple((_written_down(key), _written_down(item)) for key, item in value.items())
    if (origin := get_origin(value)) in (Annotated, Literal, Union, UnionType, list, dict, tuple, set, frozenset):
        return 'annotation', _written_down(origin) if isinstance(origin, type) else origin, tuple(
            map(_written_down, (value.__origin__, *value.__metadata__) if origin is Annotated else get_args(value)))
    if isinstance(value, (type, FunctionType, BuiltinFunctionType)):
        # Only what its module holds as long as the worker lives: a class or function made by a test goes with the test.
        if getattr(sys.modules.get(value.__module__), value.__qualname__, None) is value:
            return 'name', value
    elif kind.__module__.split('.')[0] in ('annotated_types', 'pydantic') and isinstance(
            value, (BaseMetadata, PydanticMetadata, StringConstraints, AfterValidator, BeforeValidator)):
        return kind.__module__, kind.__qualname__, tuple((name, _written_down(part)) for name, part in _parts(value))
    raise _Own


def _parts(constraint):
    names = getattr(constraint, '__dataclass_fields__', None) or vars(constraint)
    return [(name, getattr(constraint, name)) for name in names]


def use():
    build = v2.ModelField.__post_init__
    if hasattr(build, '__wrapped__'):
        return

    @wraps(build)
    def shared(field):
        try:
            if field.config is not None:
                raise _Own
            key = _written_down(v2.asdict(field.field_info))
        except _Own:
            return build(field)
        if (adapter := _built.get(key)) is None:
            build(field)
            if len(_built) < LIMIT:
                _built[key] = field._type_adapter
        else:
            field._type_adapter = adapter

    v2.ModelField.__post_init__ = shared
