"""Every write route, with a request that is valid: refused for everyone who may not make it, then accepted (Refs #109).

The command endpoint has its own sweep, one case per command kind (test_api_valid_command_tenant_sweep.py)."""
import pytest

from .api_refusal_sweep import Expected, headers, older, prepared, refuse_then_accept, worlds  # noqa: F401
from .api_route_cases import ROUTES
from .api_security_support import enumerate_routes
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_api_write_and_command_sweep import WRITE_ROUTE_EXPECTATIONS

# Write routes without a valid request here, each with its reason. A route in neither list fails the first test below.
UNEXERCISED_WRITE_ROUTES = {
    ('POST', '/api/commands'): 'One case per command kind in test_api_valid_command_tenant_sweep.py',
}
# What each route answers where that is not the usual refusal (see Expected). Every entry was read against the handler.
EXPECTED = {}


def test_every_write_route_has_a_valid_request_or_a_reason(h):
    routes = {(method, path) for method, path, _ in enumerate_routes(h.app)
              if method not in {'GET', 'MOUNT', 'WS'} and (method, path) not in PUBLIC_ROUTES}
    assert not set(ROUTES) & set(UNEXERCISED_WRITE_ROUTES), 'a route with a valid request needs no reason'
    assert not routes - set(ROUTES) - set(UNEXERCISED_WRITE_ROUTES), 'add a case to api_route_cases.py, or a reason'
    assert not (set(ROUTES) | set(UNEXERCISED_WRITE_ROUTES)) - routes, 'no such write route'
    assert set(EXPECTED) <= set(ROUTES), 'an expectation without its case'


@pytest.mark.parametrize('key', sorted(ROUTES), ids=' '.join)
def test_valid_write_is_refused_for_everyone_else_then_accepted(prepared, key):
    method, template = key
    world, case = prepared(ROUTES[key], method, template)

    def send(client, value, csrf):
        body, params, data = value['body'], value['params'], value['data']
        sent = {**case.options, **({'data': data} if data else {}), **({'json': body} if body is not None else {})}
        return client.request(method, template.format_map(case.path), params=params,
                              **{**sent, 'headers': {**headers(world, client, csrf), **sent.get('headers', {})}})

    request = {'body': case.body, 'params': case.params, 'data': case.options.get('data'), 'path': case.path}
    stale = older(request)
    spec = WRITE_ROUTE_EXPECTATIONS[key]
    refuse_then_accept(world, case.role, request, stale if stale != request else None, send, Expected(
        spec.allowed, reads=not spec.mutates, csrf=spec.csrf, **EXPECTED.get(key, {})))
