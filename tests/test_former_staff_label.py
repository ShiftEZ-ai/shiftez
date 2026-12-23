"""Published rotas show the current label for people who have left. The published record itself stays as it was."""
from datetime import date
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import former_staff, rota_summary, timeline
from apps.api.services.audit_log import former_staff_label
from packages.contracts.schemas import CATALOGUE_SCHEMAS, SCHEDULE_EXPORT_PATH
from .api_command_cases import at
from .test_published_changes import change

FIRST, SECOND, STAYS = 'Synthetic Zephyrine', 'Synthetic Zebedee', 'Synthetic Zenobia'
TEAM = ('coordinator', 'approver', 'admin', 'auditor')


def person(h, ident, **values):
    row = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == ident)
    known = CATALOGUE_SCHEMAS['people'].model_fields
    return h.configure('people', {**{key: value for key, value in row.items() if key in known}, **values}, ident, row['revision'])['record']


def leave(h, ident):
    row = person(h, ident, active=False)
    return h.command('admin', 'person.anonymise', {'reason': 'Synthetic leaver'}, ident, row['revision'])['record']['display_name']


def stored(h, publication):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Publication, publication)
        return json.dumps([row.snapshot, row.validation, row.revision], sort_keys=True, default=str)


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def rota(request, monkeypatch):
    """A published rota with three people on one duty: two leave, one is only renamed."""
    from apps.api import main
    monkeypatch.setattr(main, 'asset_url', lambda name, web: '/assets/' + name)  # the print page's stylesheet needs no build
    h = request.getfixturevalue(request.param)
    publication, people = issue(h)
    before = stored(h, publication)
    labels = [leave(h, ident) for ident in people[:2]]
    person(h, people[2], display_name='Synthetic Renamed')
    return h, publication, people, labels, before


def issue(h):
    """Publish it. Everybody misses the goal, so the saved check names each of them in findings and in the score."""
    people = h.seed['people'][:3]
    for ident, name in zip(people, (FIRST, SECOND, STAYS)):
        person(h, ident, display_name=name)
    h.policy({'kind': 'max_hours', 'hours': 48, 'window': 'week'})  # a rule that every session's list shows
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'target', 'amount': 10, 'period': 'rota', 'tolerance_percent': 0,
              'tolerance_units': 0}, severity='advisory')
    workspace = h.shift(h.workspace(), people=people)['workspace']
    workspace = h.shift(workspace, at(6), at(6, '12:00'), people=people[2:])['workspace']

    def dated(_mapper, _connection, row):
        """The day overview reads errors with a day, and an older record can hold one. A goal's finding is neither, so give it both."""
        days = dict(zip(people, (at(4), at(6), at(6))))
        row.validation = {**row.validation, 'findings': [
            {**one, 'start': days[one['person_id']], 'severity': 'error' if one['person_id'] in people[:2] else 'warning'}
            if one['code'] == 'BALANCE_GOAL' and one['person_id'] in days else one for one in row.validation['findings']]}
    event.listen(m.Publication, 'before_insert', dated)
    try:
        publication = h.publish(workspace)['publication_id']
    finally:
        event.remove(m.Publication, 'before_insert', dated)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Publication, publication)
        db.get(m.Workspace, row.workspace_id).validation = json.loads(json.dumps(row.validation))
    said = str(json.loads(stored(h, publication))[1]['findings'])
    assert all(name in said for name in (FIRST, SECOND, STAYS))
    return publication, people


def published_texts(h, publication, role):
    base = f'/api/publications/{publication}'
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Publication, publication).workspace_id
    detail = h.get(role, base)
    first, last = (detail['publication'][key] for key in ('starts_on', 'ends_on'))
    rota = f'/api/workspaces/{workspace}'
    paths = [base, base + '/coverage', rota, *(f'{rota}/parts?part={part}&start={first}&end={last}' for part in ('shifts', 'validation')),
             *(f"{rota}/shifts/{shift['id']}/rules" for shift in detail['snapshot']['shifts']), rota + '/rule-map', rota + '/summary',
             rota + '/summary?view=causes', rota + '/fix-list', f'/api/fairness/goals?workspace_id={workspace}',
             *(f'/api/schedule/{view}?start={first}&end={last}' for view in ('days', 'sessions')),
             *(f'/api/reports/{publication}?format={name}' for name in ('json', 'csv', 'assignments', 'print'))]
    texts = {}
    for path in paths:
        reply = h.client(role).get(path)
        assert reply.status_code == 200, (path, reply.text[:300])
        texts[path] = reply.text
    source = {'kind': 'published', 'id': publication, 'in_force_until': detail['publication']['ends_on'],
              **{key: detail['publication'][key] for key in ('sequence', 'current')}}
    reply = h.client(role).post(SCHEDULE_EXPORT_PATH, json={'source': source, 'format': 'csv', 'grouping': 'day', 'include_findings': True})
    assert reply.status_code == 200, reply.text[:300]
    return {**texts, 'export': reply.content.decode('utf-8-sig')}


def test_published_answers_and_downloads_show_the_current_label(rota):
    h, publication, people, labels, before = rota
    assert labels == [former_staff_label(ident) for ident in people[:2]] and len(set(labels)) == 2
    for role in TEAM:
        texts = published_texts(h, publication, role)
        for where, text in texts.items():
            assert FIRST not in text and SECOND not in text, (role, where)
        detail = json.loads(texts[f'/api/publications/{publication}'])
        # Two people who left stay distinct, with the same label everywhere; a renamed one keeps the issued name.
        shown = {ident: detail['snapshot']['people'][ident]['display_name'] for ident in people}
        assert shown == dict(zip(people, (*labels, STAYS)))
        for name in ('json', 'csv', 'assignments', 'print'):
            assert all(value in texts[f'/api/reports/{publication}?format={name}'] for value in (*labels, STAYS)), (role, name)
    assert stored(h, publication) == before


def test_what_changed_since_publication_leaves_out_an_earlier_name(rota):
    h, publication, people, labels, _ = rota
    rows = {row['id']: row for row in h.get('coordinator', f'/api/publications/{publication}/coverage')['input_changes'] if row['kind'] == 'people'}
    for ident, name in zip(people[:2], labels):
        if ident in rows:
            assert rows[ident]['name'] == name and name in rows[ident]['message']
            assert 'display_name' not in {change['field'] for change in rows[ident]['changes']}
    assert {'published': {'available': True, 'value': STAYS}, 'current': {'available': True, 'value': 'Synthetic Renamed'},
            'field': 'display_name'} in rows[people[2]]['changes']


def test_words_name_only_the_people_they_belong_to(h):
    """A finding's sentence gets the label of its own people: neither a namesake nor a longer name is touched."""
    gone, namesake, other = h.seed['people'][:3]
    leave(h, gone)
    recorded = {gone: 'Ann Lee', namesake: 'Ann Lee', other: 'Ann Leeson'}
    check = {'findings': [
        {'person_id': gone, 'message': 'Ann Lee has too many hours', 'detail': {'who': {'person_id': gone, 'person_name': 'Ann Lee'}}},
        {'person_id': namesake, 'message': 'Ann Lee has too many hours'},
        {'person_id': other, 'message': 'Ann Leeson before Ann Lee', 'detail': {'skipped': [{'person_id': gone, 'display_name': 'Ann Lee'}]}},
        {'person_id': gone, 'message': 'Ann Lee or Ann Lee', 'detail': {'also': [namesake]}}],
        'fix_list_context': {'people': recorded}, 'by_person': {gone: 'full time'},
        'score': {'people': {gone: {'issues': [{'text': 'Ann Lee · hours', 'rule_id': 'x'}]}, namesake: {'issues': [{'text': 'Ann Lee · hours'}]}}}}
    before = json.dumps(check)
    with transaction(h.app.state.engine) as db:
        shown = former_staff.checked(db, check)
    name = former_staff_label(gone)
    assert shown['findings'][0] == {'person_id': gone, 'message': name + ' has too many hours',
                                    'detail': {'who': {'person_id': gone, 'person_name': name}}}
    assert shown['findings'][1] == check['findings'][1]
    assert shown['findings'][2] == {'person_id': other, 'message': f'Ann Leeson before {name}',
                                    'detail': {'skipped': [{'person_id': gone, 'display_name': name}]}}
    assert shown['findings'][3] == check['findings'][3]  # it names both, so the words cannot be told apart
    assert shown['fix_list_context']['people'] == {gone: name, namesake: 'Ann Lee', other: 'Ann Leeson'}
    assert shown['by_person'] == {gone: 'full time'}
    # A list kept under a person's id is about that person, although its rows do not repeat the id.
    assert shown['score']['people'] == {gone: {'issues': [{'text': name + ' · hours', 'rule_id': 'x'}]}, namesake: check['score']['people'][namesake]}
    assert json.dumps(check) == before


@pytest.mark.parametrize('recorded', [True, False], ids=['with its people', 'without its people'])
def test_a_published_rota_and_its_rules_show_the_current_label(rota, recorded, monkeypatch):
    """The rota page, its parts and one session's rules read the rota's own saved check, not the publication's."""
    h, publication, people, labels, _ = rota
    detail = h.get('coordinator', f'/api/publications/{publication}')
    shift = detail['snapshot']['shifts'][0]['id']
    with transaction(h.app.state.engine) as db:
        page = '/api/workspaces/' + db.get(m.Publication, publication).workspace_id
    rule = h.get('coordinator', f'{page}/shifts/{shift}/rules')['people'][0]['rules'][0]['id']
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Publication, publication).workspace_id
        row = db.get(m.Workspace, workspace)
        saved = json.loads(json.dumps(row.validation))
        saved['findings'].append({**saved['findings'][0], 'code': 'SYNTHETIC', 'rule_id': rule, 'shift_id': shift, 'message': f'{FIRST}, {SECOND}',
                                  'detail': {'skipped_candidates': [{'person_id': ident} for ident in people[:2]]}})
        if not recorded:
            del saved['fix_list_context']['people']
        row.validation = saved
    first, last = (detail['publication'][key] for key in ('starts_on', 'ends_on'))
    for path in (page, f'{page}/parts?part=validation&start={first}&end={last}', f'{page}/shifts/{shift}/rules'):
        text = h.client('coordinator').get(path).text
        assert ', '.join(labels) in text and FIRST not in text and SECOND not in text, path
    # The summary and the Fix list work the check out again once a person has left, unless it still counts as current.
    monkeypatch.setattr(rota_summary, 'reusable_check', lambda *_: True)
    with transaction(h.app.state.engine) as db:
        text = json.dumps(rota_summary.summary_check(db, db.get(m.Workspace, workspace), include_shifts=False)[1])
        assert ', '.join(labels) in text and FIRST not in text and SECOND not in text


def test_a_page_kept_from_before_is_replaced(h):
    """Browsers and the server remember answers. None of them brings the earlier name back."""
    publication, people = issue(h)
    detail = h.get('coordinator', f'/api/publications/{publication}')
    first, last = (detail['publication'][key] for key in ('starts_on', 'ends_on'))
    rota = '/api/workspaces/' + detail['publication']['workspace_id']
    paths = [f'/api/publications/{publication}', f'/api/publications/{publication}/coverage', rota, rota + '/rule-map',
             f'{rota}/parts?part=validation&start={first}&end={last}', '/api/fairness/goals',
             *(f'/api/schedule/{view}?start={first}&end={last}' for view in ('days', 'sessions'))]
    client = h.client('coordinator')
    kept = {path: client.get(path) for path in paths}
    assert all(FIRST in reply.text for reply in kept.values()), [path for path, reply in kept.items() if FIRST not in reply.text]
    name = leave(h, people[0])
    for path, reply in kept.items():
        now = client.get(path, headers={'if-none-match': reply.headers['etag']})
        assert now.status_code == 200 and FIRST not in now.text and name in now.text, (path, now.status_code)


def test_the_timeline_shows_the_current_label(h, monkeypatch):
    """It leaves a check out once its inputs changed, as they do when a person leaves, so let the check count as current."""
    publication, people = issue(h)
    name = leave(h, people[0])
    monkeypatch.setattr(timeline, 'currency_match', lambda *_: True)
    actor = SimpleNamespace(organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'])
    with transaction(h.app.state.engine) as db:
        found = timeline._stored_findings(db, actor, date(2026, 10, 1), date(2026, 10, 31), people[:1], ZoneInfo('Europe/London'))
    assert found and FIRST not in str(found) and name in str(found)


def test_a_changed_rota_carries_no_earlier_name_forward(h):
    """Its check repeats the issued findings about the duties that stay, and its own record knows only the label."""
    publication, people = issue(h)
    name = leave(h, people[0])
    shift = next(row for row in h.get('coordinator', f'/api/publications/{publication}')['snapshot']['shifts'] if len(row['participants']) == 1)
    workspace = change(h, publication, shift, person_id=people[1])['workspace']
    with transaction(h.app.state.engine) as db:
        check = json.dumps(db.get(m.Workspace, workspace['id']).validation)
    assert FIRST not in check and name in check


def test_only_words_change_never_a_code_or_a_reference(h):
    gone = h.seed['people'][0]
    leave(h, gone)
    row = {'person_id': gone, 'code': 'NIGHT', 'rule_id': 'NIGHT', 'also_ids': ['NIGHT'], 'evidence_hash': 'NIGHT', 'message': 'NIGHT is over'}
    with transaction(h.app.state.engine) as db:
        shown = former_staff.checked(db, {'findings': [row]}, {gone: {'display_name': 'NIGHT'}})
    assert shown == {'findings': [{**row, 'message': former_staff_label(gone) + ' is over'}]}


def test_two_of_one_recorded_name_are_not_taken_for_each_other(h):
    """Where words name two people who left and had one name, neither gets the other's label."""
    pair = h.seed['people'][:2]
    names = [leave(h, ident) for ident in pair]
    row = {'message': 'Ann Lee and Ann Lee overlap', 'people': [{'person_id': ident, 'person_name': 'Ann Lee'} for ident in pair]}
    with transaction(h.app.state.engine) as db:
        shown = former_staff.checked(db, {'findings': [row]}, {ident: 'Ann Lee' for ident in pair})['findings'][0]
    assert shown['message'] == 'Former staff member and Former staff member overlap'
    assert [one['person_name'] for one in shown['people']] == names


def test_the_audited_removal_decides_not_the_wording_of_a_name(h):
    """The name on the person's record now is the label; a colleague who is only called like one has not left."""
    gone, stays = h.seed['people'][:2]
    leave(h, gone)
    person(h, stays, display_name=former_staff_label(stays))
    with transaction(h.app.state.engine) as db:
        db.get(m.Person, gone).display_name = 'Synthetic former colleague'
        db.flush()
        assert former_staff.left(db, [gone, stays]) == {gone: 'Synthetic former colleague'}


def test_a_check_that_recorded_no_people_takes_them_from_its_publication(rota):
    h, publication, people, labels, _ = rota
    finding = {'person_id': people[0], 'code': 'SYNTHETIC', 'message': FIRST + ' has a duty'}
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, db.get(m.Publication, publication).workspace_id)
        shown = former_staff.published_check(db, workspace, {'findings': [finding]})
        assert shown == {'findings': [{**finding, 'message': labels[0] + ' has a duty'}]}


def test_a_record_without_people_who_left_is_passed_on_as_it_is(h):
    check = {'findings': [], 'fix_list_context': {'people': {h.seed['people'][0]: 'Ann Lee'}}}
    with transaction(h.app.state.engine) as db:
        assert former_staff.checked(db, check) is check
        assert former_staff.checked(db, None) is None


def test_a_swap_shows_the_current_label_to_its_other_side(h):
    from datetime import timedelta
    from .test_staff_swaps import _build_source_pair
    publication, first, _, _ = _build_source_pair(h)
    offer = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first, 'reason': 'Synthetic',
        'recipient_person_id': h.seed['people'][1], 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})['swap']
    with transaction(h.app.state.engine) as db:
        issued = db.scalar(select(m.Person.display_name).where(m.Person.id == h.seed['people'][0]))
    assert h.get('staff_two', '/api/swaps/' + offer['id'])['swap']['offered_assignment']['person'] == issued
    name = leave(h, h.seed['people'][0])
    assert h.get('staff_two', '/api/swaps/' + offer['id'])['swap']['offered_assignment']['person'] == name
