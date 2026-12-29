"""SQLite bind-safe batching for the calendar's person-scoped reads."""

from apps.api.services.calendar import SQLITE_IN_CHUNK_SIZE, _id_chunks


def test_calendar_person_id_chunks_cover_large_selection_without_oversized_batches():
    person_ids = {f"person-{index:04d}" for index in range(2000)}

    batches = _id_chunks(person_ids)

    assert len(batches) == 5
    assert all(len(batch) <= SQLITE_IN_CHUNK_SIZE for batch in batches)
    assert [person_id for batch in batches for person_id in batch] == sorted(person_ids)
