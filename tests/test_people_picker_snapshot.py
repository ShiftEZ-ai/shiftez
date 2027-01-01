"""A page and its saved session names describe the same authorised roster as every continuation."""
from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services.people import picker_snapshot
from .clock_support import freeze_clock
from .governance_support import identity
from .test_people_picker import add_local_people, other_department_people, set_sharing


def test_snapshot_binds_authority_and_saved_links_even_if_counters_stand_still():
    actor = Actor(m.uid(), m.uid(), m.uid(), 'Synthetic', frozenset({'coordinator'}), None, m.uid())
    org = m.Organisation(id=actor.organisation_id, revision=1, input_revision=7, share_people_between_departments=True)
    day = date(2026, 10, 5)
    draft = (m.uid(), 1, 1, {'access_revision': 1})
    session = (m.uid(), 1, {'a': 'b', 'b': None})
    names = {'a': 'Alpha', 'b': 'Bravo'}

    def tag(who=actor, on=day, rota=draft, shift=session, saved=names):
        return picker_snapshot(who, org, on, rota, shift, saved)

    initial = tag()
    assert initial == tag(saved=dict(reversed(names.items())))
    assert len(initial) == 32 and actor.identity_id not in initial
    for field in ('identity_id', 'session_id', 'person_id', 'department_id', 'agent_grant_id', 'support_grant_id'):
        assert tag(replace(actor, **{field: m.uid()})) != initial
    assert tag(replace(actor, roles=actor.roles | {'staff'})) != initial
    assert tag(on=day + timedelta(days=1)) != initial
    assert tag(rota=(*draft[:3], {'access_revision': 2})) != initial
    assert tag(shift=(*session[:2], {'a': None, 'b': 'a'})) != initial
    assert tag(saved={**names, 'b': 'Changed'}) != initial
    for field, changed in (('id', m.uid()), ('revision', 2), ('input_revision', 8),
                           ('share_people_between_departments', False)):
        previous = getattr(org, field)
        setattr(org, field, changed)
        assert tag() != initial
        setattr(org, field, previous)


def test_snapshot_changes_on_earlier_membership_name_and_active_edits_only_in_this_org(h):
    workspace = h.workspace()
    path = f"/api/people-picker?workspace_id={workspace['id']}&day=2026-10-05&consistent=true"
    with transaction(h.app.state.engine, write=True) as db:
        ids = add_local_people(db, h.seed, [(f'{i:04} Synthetic', date(2020, 1, 1)) for i in range(401)])
        [later] = add_local_people(db, h.seed, [('0000 Replacement', date(2026, 10, 6))])
        foreign = m.Organisation(name='Other synthetic organisation')
        db.add(foreign)
        db.flush()
        _, outsider = other_department_people(db, foreign.id, 'Other synthetic name')

    def page(offset=0):
        return h.get('coordinator', path + f'&offset={offset}')

    first, second = page(), page(199)
    assert first['snapshot'] == second['snapshot']
    assert first['people'][0]['id'] == ids[0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, outsider).display_name = 'Unrelated change'
    assert page() == first
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Membership).where(m.Membership.person_id == ids[0])).ends_on = date(2026, 10, 5)
        db.scalar(select(m.Membership).where(m.Membership.person_id == later)).starts_on = date(2026, 10, 5)
    replaced = page(199)
    assert replaced['people'] == second['people'] and replaced['snapshot'] != second['snapshot']
    assert page()['people'][0]['id'] == later
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, later).display_name = '0000 Changed'
    renamed = page(199)
    assert renamed['people'] == second['people'] and renamed['snapshot'] != replaced['snapshot']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, later).active = False
    inactive = page()
    assert inactive['people'][0]['id'] == ids[1] and inactive['snapshot'] != renamed['snapshot']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_session_continuations_recheck_saved_supervisor_and_scope_without_resending_names(h):
    rota = h.shift(h.workspace())['workspace']
    shift = h.detail(rota)['shifts'][0]['id']
    with transaction(h.app.state.engine, write=True) as db:
        _, first, other = other_department_people(db, h.seed['organisation_id'], 'Synthetic One', 'Synthetic Two')
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift)).supervisor_person_id = first
    set_sharing(h, True)
    path = f"/api/people-picker?workspace_id={rota['id']}&day=2026-10-05&shift_id={shift}"
    legacy = h.get('coordinator', path + '&offset=1')
    assert 'snapshot' not in legacy and legacy['saved_people'][first] == 'Synthetic One'
    path += '&consistent=true'
    original = h.get('coordinator', path + '&local_batch=true')
    assert original['saved_people'] == legacy['saved_people']
    for suffix in ('&offset=1', '&q=Synthetic&limit=1', '&q=Synthetic&offset=1'):
        continuation = h.get('coordinator', path + suffix)
        assert 'saved_people' not in continuation and continuation['snapshot'] == original['snapshot']
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Assignment).where(m.Assignment.shift_id == shift)).supervisor_person_id = other
    changed = h.get('coordinator', path + '&offset=1')
    assert changed['snapshot'] != original['snapshot'] and 'saved_people' not in changed
    retry = h.get('coordinator', path)
    assert retry['snapshot'] == changed['snapshot']
    assert set(retry['saved_people']) == {h.seed['people'][0], other}
    different = h.workspace('Another synthetic rota')
    different_path = path.replace(rota['id'], different['id'])
    h.get('coordinator', different_path + '&offset=1', status=404)
    empty = h.shift(different, people=[])
    assert h.get('coordinator', different_path.replace(shift, empty['shift_id']))['saved_people'] == {}
    h.get('staff', path + '&q=Synthetic', status=403)


def test_picker_reauthorizes_continuations_and_dates_invitations_in_the_organisation_zone(h, monkeypatch):
    clock = [m.now().replace(hour=21, minute=59, second=59, microsecond=0)]
    freeze_clock(monkeypatch, lambda: clock[0])
    invite = '/api/people-picker?consistent=true'
    before = h.get('admin', invite)
    clock[0] += timedelta(seconds=1)  # Midnight in the seeded UTC+2 organisation.
    assert h.get('admin', invite + '&offset=1')['snapshot'] != before['snapshot']
    workspace = h.workspace()
    path = f"/api/people-picker?workspace_id={workspace['id']}&day=2026-10-05&consistent=true"
    editor = identity(h, 'picker-editor', ['coordinator', 'auditor'])
    original = h.get('picker-editor', path)
    assert h.get('coordinator', path)['snapshot'] != original['snapshot']
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == editor,
                                             m.RoleBinding.role == 'coordinator')).revoked = True
    h.get('picker-editor', path + '&offset=1', status=403)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_commit_between_saved_names_and_roster_read_cannot_split_one_page(h, monkeypatch):
    from apps.api.services import people

    made = h.shift(h.workspace())
    path = (f"/api/people-picker?workspace_id={made['workspace']['id']}&day=2026-10-05"
            f"&shift_id={made['shift_id']}&consistent=true")
    before = h.get('coordinator', path)
    participant = h.seed['people'][0]
    original = people.picker_people

    def rename_then_read(*args, **kwargs):
        with transaction(h.app.state.engine, write=True) as writer:
            writer.get(m.Person, participant).display_name = 'Synthetic new name'
        return original(*args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(people, 'picker_people', rename_then_read)
        assert h.get('coordinator', path) == before
    after = h.get('coordinator', path)
    assert after['snapshot'] != before['snapshot']
    assert after['saved_people'][participant] == 'Synthetic new name'
    assert {'id': participant, 'name': 'Synthetic new name'} in after['people']
