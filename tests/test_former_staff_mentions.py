"""ID discovery in saved answers, before and during former staff relabelling."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api.auth import Actor
from apps.api.services import former_staff
from apps.api.services.leave_disclosure import disclose_leave


def test_mentions_match_keys_and_string_values_only_and_stay_local_to_each_scan():
    shared = {'by_id': {'key': [[{'person_id': 'value'}]]}, 7: None}
    answer = [shared, shared, 'value', 'partial-id', ('tuple', ['hidden']), 8, False, None, {}, []]
    before = deepcopy(answer)
    ids = {'key', 'value', 'partial', 'tuple', 'hidden', 7, 8, False, None}
    found = former_staff._mentioned(answer, ids)
    assert found == {'key', 'value', 7}
    assert former_staff._mentioned(answer, {'value': 'Name'}.keys()) == {'value'}
    assert found == {'key', 'value', 7}
    found.clear()
    assert former_staff._mentioned(answer, ids) == {'key', 'value', 7}
    assert former_staff._mentioned('value', ids) == {'value'}
    assert answer == before and answer[0] is answer[1] is shared


def test_wide_answer_builds_one_result_set_even_on_a_miss(monkeypatch):
    findings = [{'person_id': 'active', 'detail': [None, i, 'unrelated']} for i in range(256)]
    allocate = Mock(wraps=set)
    monkeypatch.setattr(former_staff, 'set', allocate, raising=False)
    for ids in ({'former'}, {'active'}):
        assert former_staff._mentioned(findings, ids) == ids & {'active'}
        assert allocate.call_count == 1
        allocate.reset_mock()


@pytest.mark.parametrize('role,grant', [('coordinator', None), ('approver', None), ('coordinator', 'support')])
def test_job_labels_follow_id_keys_without_changing_place_names_or_disclosed_leave(role, grant):
    name, clinic = 'Synthetic Robin', 'Synthetic Robin Clinic'
    label = former_staff.former_staff_label('former')
    actor = Actor('reader', 'dept', 'org', 'Reader', frozenset({role}), None, 'session', support_grant_id=grant)
    db = SimpleNamespace(info={}, get=lambda model, ident: SimpleNamespace(leave_reason_display='details'),
                         scalars=lambda query: ['former'], execute=lambda query: [('former', label)],
                         scalar=lambda query: {'former': name, 'active': 'Synthetic Alex'})
    leave = {'type': 'Annual leave', 'note': 'Synthetic note'}
    finding = {'by_id': {'former': {'display_name': name, 'tags': ['old']}},
               'message': f'{name} at {clinic}', 'clinic_name': clinic}
    other = {'person_id': 'active', 'person_name': 'Synthetic Alex', 'code': 'UNAVAILABLE', 'leave': leave}
    answer = {'result': {'findings': [finding, other], 'lean_patch': {'sentence': name}}}
    disclosed = disclose_leave(db, actor, deepcopy(answer))
    before = deepcopy(disclosed)
    shown = former_staff.of_run(db, actor, 'job', disclosed)
    assert shown == {'result': {'findings': [
        {'by_id': {'former': {'display_name': label, 'tags': []}},
         'message': f'{label} at {clinic}', 'clinic_name': clinic},
        {'person_id': 'active', 'person_name': 'Synthetic Alex', 'code': 'UNAVAILABLE',
         **({} if grant else {'leave': leave})},
    ]}}
    assert disclosed == before
