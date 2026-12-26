"""Publication advisory locks serialize one organisation and permit cross-organisation work."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import text

from apps.api.db import organisation_write_lock_key, publication_engine, transaction


def _hold_publication(engine, entered, release, department_id):
    with transaction(engine, write=True, context={"department_id": department_id,
                                                  "command_kind": "workspace.publish"}):
        entered.set()
        assert release.wait(10), "Publication lock holder was not released"


@pytest.mark.postgres
def test_publication_lock_is_organisation_scoped_and_cross_org_concurrent(pg):
    """Two departments share a publication lock, while separate organisations do not.

    The first half is the race guard for the safety invariant. The second half is deliberately
    simultaneous, so reverting the organisation scope to the installation key fails deterministically.
    """
    base_engine = pg.app.state.engine
    organisation = pg.seed["organisation_id"]
    other_organisation = str(uuid4())
    first_department, second_department = str(uuid4()), str(uuid4())

    same_org_first, same_org_second, same_org_release = Event(), Event(), Event()
    same_org_engine = publication_engine(base_engine, organisation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_hold_publication, same_org_engine, same_org_first, same_org_release, first_department)
        assert same_org_first.wait(10), "First publication did not acquire its organisation lock"
        second = pool.submit(_hold_publication, same_org_engine, same_org_second, same_org_release, second_department)
        with base_engine.connect() as observer:
            assert observer.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                   {"key": organisation_write_lock_key(organisation)}) is False
        assert not same_org_second.is_set(), "Two departments published concurrently in one organisation"
        same_org_release.set()
        first.result(timeout=10)
        second.result(timeout=10)

    cross_org_first, cross_org_second, cross_org_release = Event(), Event(), Event()
    first_org_engine = publication_engine(base_engine, organisation)
    second_org_engine = publication_engine(base_engine, other_organisation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_hold_publication, first_org_engine, cross_org_first, cross_org_release, first_department)
        second = pool.submit(_hold_publication, second_org_engine, cross_org_second, cross_org_release, second_department)
        assert cross_org_first.wait(10), "First organisation did not acquire its publication lock"
        assert cross_org_second.wait(10), "Healthy cross-organisation publication was serialized"
        cross_org_release.set()
        first.result(timeout=10)
        second.result(timeout=10)
