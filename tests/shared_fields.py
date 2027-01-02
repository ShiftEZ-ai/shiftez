"""Request and response field validators built once per test worker, as a server builds them once per process.

Every test app declares the same routes, and FastAPI builds a pydantic validator for each of their fields: half the cost of
an app. A validator never changes once it is built, and depends on the field's annotation, constraints and attributes and on
nothing else of the app. A field whose parts are not all equal, and of the same types, gets its own."""
from functools import wraps

from fastapi._compat import v2
from pydantic._internal._fields import PydanticMetadata

_built = {}


def _same(one, other):
    if type(one) is not type(other):
        return False
    if isinstance(one, dict):
        return one.keys() == other.keys() and all(_same(value, other[key]) for key, value in one.items())
    if isinstance(one, (list, tuple)):
        return len(one) == len(other) and all(map(_same, one, other))
    if isinstance(one, PydanticMetadata):  # a constraint such as a pattern, which has no equality of its own
        return _same(vars(one), vars(other))
    return one is other or (one == other) is True


def use():
    build = v2.ModelField.__post_init__
    if hasattr(build, '__wrapped__'):
        return

    @wraps(build)
    def shared(field):
        parts = v2.asdict(field.field_info), field.config
        try:
            known = _built.setdefault((parts[0]['annotation'], parts[0]['attributes'].get('alias')), [])
        except TypeError:  # an annotation that cannot be looked up
            return build(field)
        for other, adapter in known:
            if _same(parts, other):
                field._type_adapter = adapter
                return
        build(field)
        known.append((parts, field._type_adapter))

    v2.ModelField.__post_init__ = shared
