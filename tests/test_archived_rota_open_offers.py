"""An open offer that went on through a publication (issue 4571), when its rota is archived (issue 4840): nobody can take it
while the rota is archived, and an Undo gives it back as it was. What ends for good with the archive: issue 4801."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_archived_rota_withdrawn import deliver
from .test_open_offer_continuation import (OPEN_TITLE, PUBLISH, audience_ready, both, continued, give, h, titles,  # noqa: F401
                                           _base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, fixed_clock, pg)
from .governance_support import transition


@pytest.mark.parametrize('how', list(PUBLISH))
def test_an_offer_that_went_on_through_a_publication_cannot_be_taken_while_its_rota_is_archived(both, how):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    offer = give(h, publication, first)
    audience_ready(h)
    latest = PUBLISH[how](h, publication, second)
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        ident, rota = continued(db, offer['id']).id, db.get(m.Publication, latest).workspace_id

    def seen(role='staff_three'):
        return h.get(role, '/api/swaps/' + ident)['swap']
    assert seen('staff')['effective_status'] == 'offered'
    known = titles(h, 'staff_three'), titles(h, 'staff')
    archived = h.lifecycle(h.detail(rota)['workspace'], 'archive')['workspace']
    assert seen('staff')['effective_status'] == 'stale'
    refused = transition(h, seen('staff'), 'accept', 'staff_three', status=409)['error']
    assert refused['code'] == 'SWAP_STALE'
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert seen('staff')['effective_status'] == 'offered' and (titles(h, 'staff_three'), titles(h, 'staff')) == known
    assert titles(h, 'staff_three').count(OPEN_TITLE) == 1
    assert transition(h, seen(), 'accept', 'staff_three')['swap']['status'] == 'counteroffered'
