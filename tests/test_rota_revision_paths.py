"""Ways to change a rota that the one case per command does not take (see cache_freshness.py)."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from .api_command_cases import REASON
from .api_refusal_sweep import prepared  # noqa: F401
from .cache_freshness import Freshness, empty, revisions_rise
from .command_freshness import worlds  # noqa: F401
from .test_published_changes import change


class Nothing:
    patches, environ = (), {}


@pytest.mark.parametrize('worlds', ['sqlite'], indirect=True)
def test_a_returned_change_set_is_withdrawn(prepared):  # noqa: F811
    """The approver has already sent the changes back, so withdrawing them only puts their rota away."""
    world, _ = prepared(lambda h: Nothing())
    h = world.setup
    empty(world)
    publication = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    shift, = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    changed = change(h, publication, shift)
    h.command('coordinator', 'publication.changes.submit', {'reason': REASON}, publication, changed['workspace']['revision'])
    W = m.Workspace.__table__.c
    with world.owner.connect() as db:
        candidate = dict(db.execute(select(W.id, W.revision).where(W.base_publication_id == publication, W.status == 'submitted')).mappings().one())
    h.lifecycle(candidate, 'reopen', 'approver')
    pending = h.get('coordinator', f'/api/publications/{publication}/pending-changes')['workspace']

    def withdraw():
        with revisions_rise(world, 'publication.changes.withdraw after a return'):
            h.command('coordinator', 'publication.changes.withdraw', {'reason': REASON}, publication, pending['revision'])
    Freshness(world).after(withdraw, 'the withdrawal')
