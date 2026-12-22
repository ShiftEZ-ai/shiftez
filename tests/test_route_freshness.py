"""Every write route beside the command endpoint: after its request no remembered answer is out of date, and a rota whose
content changed has a higher revision (see cache_freshness.py). A new route needs a case in api_route_cases.py, which
test_api_valid_write_route_sweep.py checks."""
import pytest

from .api_refusal_sweep import headers, prepared  # noqa: F401
from .api_route_cases import ROUTES
from .cache_freshness import Freshness, empty, revisions_rise
from .command_freshness import worlds  # noqa: F401


@pytest.mark.parametrize('worlds', ['sqlite'], indirect=True)
@pytest.mark.parametrize('key', sorted(ROUTES), ids=' '.join)
def test_remembered_answers_are_current_after_the_request(prepared, key):  # noqa: F811
    method, template = key
    world, case = prepared(ROUTES[key], method, template)
    client = world.client(case.role)
    empty(world)
    freshness = Freshness(world)
    freshness.warm()

    def send():
        with revisions_rise(world, ' '.join(key)):
            given = {**case.options, **({'json': case.body} if case.body is not None else {})}
            reply = client.request(method, template.format_map(case.path), params=case.params,
                                   **{**given, 'headers': {**headers(world, client), **given.get('headers', {})}})
            assert reply.status_code < 300, reply.text
    freshness.after(send, ' '.join(key))
