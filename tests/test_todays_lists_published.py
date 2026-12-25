"""A rota made on older lists is published: it answers with the lists its mandatory limits were checked on (#4592).

Today's lists let go of a limit after the draft was made, so the draft is clean and goes out. Whoever reads the
published rota afterwards must hear the same: nothing. The lists are kept with the publication, as they were then.
"""
import copy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.validation import evaluate, finding_observations
from .test_todays_lists import add_entry, room, rule_for, step, stored_blank
from .test_todays_lists_history import SEASON, SHARE, draft, named

# Tags on people are not here: a draft always read their members of today, and a published rota reads them in its own way.
LISTS = ('rank', 'skill', 'programme', 'cohort', 'rotation type', 'clinic tag', 'area', 'date set')
KIND = {'rank': 'categories', 'skill': 'capabilities', 'programme': 'programmes', 'cohort': 'cohorts', 'rotation type': 'rotation_types'}
DAYS = ('2026-10-05', '2026-10-06', '2026-10-09')
LIMITS = {
    'duties': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'hours': {'kind': 'max_hours', 'hours': 5, 'window': 'week'},
    'days in a row': {'kind': 'max_consecutive_days', 'maximum': 1}, 'quota': {**SEASON, 'comparison': 'maximum', 'amount': 1},
    'share': SHARE}


def list_entry(h, about):
    """The scope that names a new entry covering every duty, and the edits that take it away and bring it back."""
    if about == 'date set':
        def value(last):
            return {'name': 'Synthetic season', 'entries': [{'name': 'Synthetic days', 'first_day': '2026-09-01', 'last_day': last}]}
        row = h.configure('date_sets', value('2026-10-31'))['record']

        def dated(last):
            now = catalogue(h, 'date_sets', row['id'])
            h.configure('date_sets', value(last), now['id'], now['revision'])
        return {'conditions': named('date_set_ids', row['id'])}, lambda: dated('2026-09-02'), lambda: dated('2026-10-31')
    scope = add_entry(h, 'area around the room' if about == 'area' else about)
    [ident] = scope['conditions']['conditions'][0]['values']
    if about == 'area':
        def place(parent):
            now = room(h)
            fields = ('name', 'location_type_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
            h.configure('locations', {**{key: now[key] for key in fields if key in now}, 'parent_id': parent}, now['id'], now['revision'])
        return scope, lambda: place(None), lambda: place(ident)
    if about == 'clinic tag':
        def members(change):
            now = catalogue(h, 'tags', ident)
            h.command('admin', 'tag.members', {change: [{'kind': 'services', 'id': h.seed['services'][0]}], 'reason': 'Synthetic'}, ident, now['revision'])
        return scope, lambda: members('remove'), lambda: members('add')

    def ends(day):
        from packages.contracts.schemas import CATALOGUE_SCHEMAS
        now = catalogue(h, KIND[about], ident)
        h.configure(KIND[about], {**{key: now[key] for key in CATALOGUE_SCHEMAS[KIND[about]].model_fields if key in now}, 'ends_on': day},
                    ident, now['revision'])
    return scope, lambda: ends('2026-10-02'), lambda: ends('2027-01-01')


def catalogue(h, kind, ident):
    return next(row for row in h.get('admin', f'/api/catalogues?include={kind}')[kind] if row['id'] == ident)


def errors(check, rules):
    return sorted((row['code'], row['rule_id']) for row in finding_observations(check) if row['severity'] == 'error' and row.get('rule_id') in rules)


def publish(h, made):
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver'), step(h, made, 'publish')] == ['accepted'] * 3
    return h.detail(made)['workspace']


def publication(h, made):
    with transaction(h.app.state.engine) as db:
        row = db.query(m.Publication).filter_by(workspace_id=made['id']).one()
        return row.id, copy.deepcopy(row.snapshot)


def read_everywhere(h, made, rules):
    """What each reader of a published rota says about these rules."""
    from apps.api.snapshots import domain_snapshot
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, made['id'])
        again, operational = (evaluate(domain_snapshot(db, row, operational=flag)) for flag in (False, True))
    causes = h.get('coordinator', f"/api/workspaces/{made['id']}/fix-list")['causes']
    summary = h.get('coordinator', f"/api/workspaces/{made['id']}/summary")['fix_list']['causes']
    return {'stored check': errors(made['validation'], rules), 'check again': errors(again, rules), 'operational check': errors(operational, rules),
            **{name: sorted(row['rule_id'] for row in rows if row['level'] == 'must' and row.get('rule_id') in rules)
               for name, rows in (('fix list', causes), ('summary', summary))}}


NOTHING = dict.fromkeys(('stored check', 'check again', 'operational check', 'fix list', 'summary'), [])


@pytest.mark.parametrize('made_on', ['older lists', "today's lists"])
@pytest.mark.parametrize('about,limits', [*((about, 'every limit') for about in LISTS),
                                          *((about, 'a blank strength') for about in ('rank', 'clinic tag', 'date set'))])
def test_a_published_rota_answers_with_the_lists_it_was_checked_on(h, about, limits, made_on):
    scope, leave, join = list_entry(h, about)
    everything = named('assignment_type_ids', h.seed['type'])
    rules = ({stored_blank(h, scope)['id']} if limits == 'a blank strength' else
             {rule_for(h, {**rule, 'within': everything} if rule is SHARE else rule, scope)['id'] for rule in LIMITS.values()})
    if made_on == 'older lists':
        made = draft(h, 'Synthetic rota', DAYS)
        assert {rule for _, rule in errors(h.lifecycle(made, 'validate')['validation'], rules)} == rules
        leave()
    else:
        leave()
        made = draft(h, 'Synthetic rota', DAYS)
    made = publish(h, made)
    assert read_everywhere(h, made, rules) == NOTHING
    ident, snapshot = publication(h, made)
    assert ('checked_lists' in snapshot['fairness_qualification']) == (made_on == 'older lists')
    # A follow-up change is a draft of its own: it reads today's lists and keeps nothing of the earlier publication.
    change = h.workspace('Synthetic change', '2026-10-04', '2026-10-18', base=ident)
    assert not errors(h.lifecycle(h.detail(change)['workspace'], 'validate')['validation'], rules)
    if about == 'area' and made_on != 'older lists':
        return  # Nothing had moved, so no list was kept; such a rota follows its rooms into other areas, as before (#4592).
    # The entry comes back after the publication: that is for later rotas.
    join()
    after = read_everywhere(h, made, rules)
    assert {**after, 'operational check': []} == NOTHING
    assert publication(h, made)[1] == snapshot


def test_a_limit_that_todays_lists_put_on_somebody_still_holds_after_publishing(h):
    """The mirror: the draft did not know the person as one of the rank, today's list does, and one duty is allowed."""
    scope, leave, join = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    leave()
    made = draft(h, 'Synthetic rota', DAYS[:1])
    refused = draft(h, 'Synthetic refused', DAYS)
    join()
    assert 'MAX_DUTIES' in step(h, refused, 'submit')
    made = publish(h, made)
    data = h.snapshot(made)
    first = data['shifts'][0]
    for day in ('06', '07'):  # what a later replacement on the published rota would add
        extra = copy.deepcopy(first)
        extra.update(id=f'{first["id"][:-2]}{day}', start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00')
        extra['participants'] = [{**row, 'id': f'{row["id"][:-2]}{day}', 'start': extra['start'], 'end': extra['end']} for row in extra['participants']]
        data['shifts'].append(extra)
        data['focus_ids'].append(extra['id'])
    data.pop('fingerprint', None)
    assert errors(evaluate(dict(data)), rules)


def every_row_that_names(h, text):
    """The tables whose rows contain this text, in any column."""
    from sqlalchemy import Text, cast, or_, select
    with transaction(h.app.state.engine) as db:
        return {table.name for table in m.Base.metadata.sorted_tables
                if db.execute(select(1).select_from(table).where(or_(*(cast(column, Text).contains(text) for column in table.columns))).limit(1)).first()}


def test_the_kept_lists_stay_private_and_with_their_publication(h):
    scope, leave, _ = list_entry(h, 'rank')
    [rank] = scope['conditions']['conditions'][0]['values']
    rule_for(h, LIMITS['duties'], scope)
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    made = publish(h, made)
    ident, snapshot = publication(h, made)
    kept = snapshot['fairness_qualification']['checked_lists']
    assert kept['lists'].keys() == {'categories'} and rank in kept['moved']['categories']
    # Dates, places in the tree and members by id: no person's row, no name of a person.
    names = {row['display_name'] for row in h.get('admin', '/api/catalogues?include=people')['people']}
    assert not [name for name in names if name in str(kept)]
    change = h.workspace('Synthetic change', '2026-10-04', '2026-10-18', base=ident)
    # Nothing else in the database holds them: no event, audit row, job, stored answer, or the follow-up change.
    assert every_row_that_names(h, 'checked_lists') == {'publications'}
    asked = 0
    for route in h.app.routes:
        path = getattr(route, 'path', '')
        if 'GET' not in (getattr(route, 'methods', None) or ()) or not path.startswith('/api/'):
            continue
        path = path.replace('{publication_id}', ident).replace('{workspace_id}', made['id'])
        if '{' in path or path.startswith('/api/events'):  # a stream; its rows are read above
            continue
        for role in ('admin', 'coordinator', 'approver', 'auditor', 'staff'):
            reply = h.client(role).get(path)
            asked += reply.status_code == 200
            assert 'checked_lists' not in reply.text, (role, path)
    assert asked > 100
    change = publish(h, h.detail(change)['workspace'])
    assert 'checked_lists' not in publication(h, change)[1]['fairness_qualification']


def test_a_list_that_changes_between_approval_and_publishing_is_checked_first(h):
    """The kept lists are the ones the publish check read; a change in between stops the publishing."""
    scope, leave, join = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver')] == ['accepted'] * 2
    join()
    assert 'MAX_DUTIES' in step(h, made, 'publish')
    leave()
    made = publish(h, made) if step(h, made, 'reopen') == 'accepted' else None
    [rank] = scope['conditions']['conditions'][0]['values']
    kept = publication(h, made)[1]['fairness_qualification']['checked_lists']
    assert kept['lists']['categories'][rank]['ends_on'] == '2026-10-02' and read_everywhere(h, made, rules) == NOTHING


def test_an_older_build_ignores_the_kept_lists_and_changes_nothing(h, monkeypatch):
    from apps.api import publication_rules
    scope, leave, _ = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    made = publish(h, made)
    before = publication(h, made)
    with monkeypatch.context() as older:
        older.setattr(publication_rules, 'bind_checked_lists', lambda *args, **more: None)
        assert read_everywhere(h, made, rules)['check again']
    assert publication(h, made) == before and read_everywhere(h, made, rules) == NOTHING


def test_the_next_rota_counts_a_share_with_the_places_the_earlier_one_was_checked_on(h):
    """The room left the area before the rota went out, so its duties were never inside it, whenever its draft was made."""
    scope, leave, _ = list_entry(h, 'area')
    rule = rule_for(h, {**SHARE, 'within': scope['conditions']}, {})['id']
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    publish(h, made)
    following = h.workspace('Synthetic next rota', '2026-10-18', '2026-11-01')
    following = h.shift(following, '2026-10-19T08:00:00+02:00', '2026-10-19T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    assert not errors(h.lifecycle(following, 'validate')['validation'], {rule})


def test_undoing_a_new_entry_is_not_stopped_by_a_list_that_a_publication_kept(h):
    from apps.api.services.catalogue import _publication_reference_strings
    _, leave, _ = list_entry(h, 'rank')
    made = draft(h, 'Synthetic rota', DAYS)
    unused = h.configure('categories', {'name': 'Synthetic unused rank', 'starts_on': '2020-01-01'})['record']['id']
    leave()
    snapshot = publication(h, publish(h, made))[1]
    assert unused in str(snapshot['fairness_qualification']['checked_lists'])
    assert unused not in _publication_reference_strings(snapshot)


def test_no_file_made_from_the_publication_holds_the_kept_lists(h):
    """A rank nobody has, with a name of its own, is in the kept lists and nowhere else in the publication."""
    from io import BytesIO
    from zipfile import ZipFile, is_zipfile
    from packages.contracts.schemas import SCHEDULE_EXPORT_PATH
    from .test_schedule_export import published_source
    _, leave, _ = list_entry(h, 'rank')
    marked = h.configure('categories', {'name': 'Synthetic marked rank 7Q', 'short_code': '7Q', 'starts_on': '2020-01-01'})['record']
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    ident, snapshot = publication(h, publish(h, made))
    signs = ('marked rank 7Q', marked['id'], 'checked_lists')
    assert all(sign in str(snapshot['fairness_qualification']) for sign in signs)
    source = published_source(h, ident)
    asked = [('POST', SCHEDULE_EXPORT_PATH, {'source': source, 'format': 'csv', 'grouping': grouping, 'include_findings': True}) for grouping in ('day', 'person')]
    asked.append(('POST', SCHEDULE_EXPORT_PATH, {'source': source, 'format': 'xlsx', 'include_findings': True}))
    asked += [('GET', f'/api/reports/{ident}?format={kind}', None) for kind in ('json', 'csv', 'quotas', 'assignments', 'ics', 'print')]
    files = 0
    for method, path, body in asked:
        for role in ('coordinator', 'approver', 'staff'):
            reply = h.client(role).request(method, path, json=body)
            parts = [reply.content]
            if is_zipfile(BytesIO(reply.content)):
                with ZipFile(BytesIO(reply.content)) as book:
                    parts = [book.read(name) for name in book.namelist()]
            files += reply.status_code == 200
            for sign in signs:
                assert not any(sign.encode() in part for part in parts), (role, path, sign)
    assert files >= 12, files


def test_a_follow_up_published_by_an_older_build_and_the_earlier_publication_each_answer_as_they_should(h, monkeypatch):
    """Back to v0.1.4, a follow-up change made and published there, and forward again."""
    from apps.api import publication_rules, workspace_baselines
    from packages.domain import supervision_continuity
    from .test_blank_strength_stored import numbered
    scope, leave, join = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    made = publish(h, made)
    ident, snapshot = publication(h, made)
    with numbered(monkeypatch, 'manual-core-77', 'cp-sat-77', 'bounded-greedy-55') as older:
        older.setattr(workspace_baselines, 'bind_todays_lists', lambda data, lists: None)
        older.setattr(supervision_continuity, '_trainee_ranks', lambda data, policy: data)
        older.setattr(publication_rules, 'moved_lists', lambda lists: None)
        older.setattr(publication_rules, 'bind_checked_lists', lambda *args, **more: None)
        change = h.workspace('Synthetic follow-up', '2026-10-04', '2026-10-18', base=ident)
        change = publish(h, h.detail(change)['workspace'])
        there = read_everywhere(h, change, rules)
    later, kept = publication(h, change)
    assert 'checked_lists' not in kept['fairness_qualification']
    # The earlier publication still has its lists; the later one was made on today's and needs none.
    assert publication(h, made) == (ident, snapshot)
    assert read_everywhere(h, change, rules) == there == NOTHING
    assert read_everywhere(h, h.detail(made)['workspace'], rules) == NOTHING
    # A third one on this build, from the older build's publication, is checked on today's lists as ever.
    third = h.workspace('Synthetic third', '2026-10-04', '2026-10-18', base=later)
    join()
    third = h.shift(h.detail(third)['workspace'], '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')['workspace']
    assert 'MAX_DUTIES' in step(h, third, 'submit')  # one duty more: an unchanged follow-up is never stopped by what is already out
    leave()
    third = publish(h, third)
    assert publication(h, third)[1]['fairness_qualification'].get('checked_lists') is None
    assert read_everywhere(h, third, rules) == NOTHING
