"""The email contract is fixed, but each recipient and contact must be checked afresh."""
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter

from apps.api.errors import Problem
from apps.api.services import contacts, email_messages


def test_recipient_and_contact_reuse_one_adapter_but_validate_every_value(monkeypatch):
    validate = TypeAdapter.validate_python
    calls = []

    def track(adapter, value, *args, **kwargs):
        calls.append((adapter, value))
        return validate(adapter, value, *args, **kwargs)

    monkeypatch.setattr(TypeAdapter, 'validate_python', track)
    typ = SimpleNamespace(kind='email', action_off=False)
    values = ['one@example.test', 'invalid', 'two@example.test', 'one@example.test', 'invalid']
    for value in values:
        email_messages.recipient_address(value, None)
        contacts.dial_target(typ, value)
    assert [value for _, value in calls] == [value for value in values for _ in range(2)]
    assert len({id(adapter) for adapter, _ in calls}) == 1


LIMIT = 'a' * 241 + '@example.test'


@pytest.mark.parametrize('value, target', [
    ('Staff+2@example.test', 'mailto:Staff+2@example.test'),
    ('é?x#y@example.test', 'mailto:%C3%A9%3Fx%23y@example.test'),
    (LIMIT, 'mailto:' + LIMIT),
    ('a' + LIMIT, None),
    (' name@example.test', None),
    ('name@example.test\r\nBcc:other@example.test', None),
    ('"name"@example.test', None),
    ('name@@example.test', None),
    ('name@example', None),
])
def test_email_address_and_contact_link(value, target):
    typ = SimpleNamespace(kind='email', action_off=False)
    assert contacts.dial_target(typ, value) == target
    assert email_messages.recipient_address(value, 'backup@example.test') == (value if target else '')


def test_retry_uses_current_work_address_and_only_falls_back_when_empty():
    identity = SimpleNamespace(disabled=False)
    account = SimpleNamespace(email='backup@example.test')
    person = SimpleNamespace(work_email='first@example.test')
    assert email_messages._address(identity, person, account) == 'first@example.test'
    person.work_email = 'invalid'
    assert email_messages._address(identity, person, account) == ''
    person.work_email = ''
    assert email_messages._address(identity, person, account) == 'backup@example.test'
    identity.disabled = True
    assert email_messages._address(identity, person, account) == ''
    assert email_messages.recipient_address(None, None) == ''
    assert contacts.dial_target(SimpleNamespace(kind='email', action_off=True), account.email) is None


def test_contact_edits_still_follow_the_configured_format():
    typ = SimpleNamespace(required=False, legacy_field=None, format={'pattern': '^a@'})
    contacts.validate_value(typ, 'a@example.test')
    typ.format = {'pattern': '^b@'}
    with pytest.raises(Problem) as error:
        contacts.validate_value(typ, 'a@example.test')
    assert (error.value.status, error.value.code) == (422, 'CONTACT_FORMAT')
