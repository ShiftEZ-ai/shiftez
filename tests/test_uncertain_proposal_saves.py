"""A proposal whose answer was lost after the commit (issue 4637): its operation key says that it is stored, at which
revision, and never stores it twice. And what the save computes while every other save waits for it."""
import uuid

import pytest
from sqlalchemy import func, select

from apps.api import main, models as m
from apps.api.db import DatabaseCommitUnconfirmed, transaction
from packages.contracts import schemas as s

LINE = {'id': '6b0b0e0e-0000-4000-8000-000000000001', 'numbers': {'max': {'value': 5}}}
PROPOSALS = {
    'rule.propose': {'catalogue_id': 'duties_per_week', 'expected_policy_id': None, 'expected_revision': None,
                     'lines': [LINE], 'reason': 'Synthetic weekly cap'},
    'policy.create': {'name': 'Synthetic weekly cap', 'owner': 'Synthetic owner', 'source': 'Synthetic lost answer',
                      'starts_on': '2026-10-01', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 6}}},
}
KINDS = pytest.mark.parametrize('kind', list(PROPOSALS))


def send(h, kind, key, role='coordinator', **changes):
    return h.client(role).post('/api/commands', headers={'idempotency-key': key},
                               json={'kind': kind, 'payload': {**PROPOSALS[kind], **changes}})


def proposals(h):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(func.count()).select_from(m.Policy).where(
            m.Policy.department_id == h.seed['department_id'], m.Policy.status == 'proposed'))


def lose_the_answer(h, monkeypatch, kind, key):
    """The command commits; what comes back is the reply of a connection that ended before the commit's answer."""
    execute = main.execute

    def committed_without_an_answer(*args, **kwargs):
        execute(*args, **kwargs)
        raise DatabaseCommitUnconfirmed()

    with monkeypatch.context() as patch:
        patch.setattr(main, 'execute', committed_without_an_answer)
        lost = send(h, kind, key)
    assert lost.status_code == 503 and lost.json()['error']['code'] == s.COMMAND_WRITE_TIMEOUT


@KINDS
def test_a_lost_answer_is_settled_by_the_operation_key_before_any_retry(h, monkeypatch, kind):
    before, key = proposals(h), str(uuid.uuid4())
    assert h.committed('coordinator', key) is None
    lose_the_answer(h, monkeypatch, kind, key)
    stored = h.committed('coordinator', key)['record']
    assert (stored['status'], stored['revision']) == ('proposed', 1)
    for _ in range(2):
        again = send(h, kind, key)
        assert again.status_code == 200, again.text
        assert (again.json()['record']['id'], again.json()['record']['revision']) == (stored['id'], 1)
    assert proposals(h) == before + 1


@KINDS
def test_the_key_still_answers_after_the_proposal_was_decided(h, monkeypatch, kind):
    """The rule has moved on when the retry arrives. It is answered with the proposal it made, never refused as stale and
    never proposed once more."""
    before, key = proposals(h), str(uuid.uuid4())
    lose_the_answer(h, monkeypatch, kind, key)
    stored = h.committed('coordinator', key)['record']
    h.command('approver', 'policy.decline', {'reason': 'Synthetic decision'}, stored['id'], stored['revision'])
    again = send(h, kind, key)
    assert again.status_code == 200 and again.json()['record']['id'] == stored['id'], again.text
    assert proposals(h) == before


@KINDS
def test_the_key_never_answers_for_other_content_or_another_person(h, monkeypatch, kind):
    before, key = proposals(h), str(uuid.uuid4())
    lose_the_answer(h, monkeypatch, kind, key)
    words = 'reason' if kind == 'rule.propose' else 'source'
    other = send(h, kind, key, **{words: 'Another synthetic reason'})
    assert other.status_code == 409 and other.json()['error']['code'] == 'IDEMPOTENCY_CONFLICT'
    assert h.committed('admin', key) is None
    assert proposals(h) == before + 1


@KINDS
def test_a_proposal_is_saved_without_working_out_whom_it_reaches(h, monkeypatch, kind):
    """Whom each line reaches is the editor's preview. Saving held the one writer for it and dropped the answer."""
    from packages.domain import rule_map
    asked, reach_details = [], rule_map.reach_details

    def counted(*args, **kwargs):
        asked.append(kind)
        return reach_details(*args, **kwargs)

    monkeypatch.setattr(rule_map, 'reach_details', counted)
    saved = send(h, kind, str(uuid.uuid4()))
    assert saved.status_code == 200, saved.text
    assert asked == []
    path, body = (('/api/rules/catalogue/duties_per_week/check', {'lines': [LINE]}) if kind == 'rule.propose'
                  else ('/api/policies/check', {'definition': PROPOSALS[kind]['definition']}))
    preview = h.client('coordinator').post(path, json=body)
    assert preview.status_code == 200 and 'reach_details' in preview.json(), preview.text
    assert asked
