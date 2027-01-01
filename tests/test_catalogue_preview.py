"""Exact content/revision/authority-bound impact. A preview must leave no writes."""
import copy
import uuid
from datetime import date
import pytest
from sqlalchemy import func, select
from apps.api import models as m
from apps.api.db import transaction
from .test_resources_calendars import pool, typ, calendar, attach
from .unit_seed import (
    PgTemplatePool,
    SqliteScenarioPool,
    fast_publish,
    fast_shift,
    fast_workspace,
    restore_scenario,
)


def _preauth_catalogue_roles(harness):
    for role in ('admin', 'coordinator', 'approver', 'credentialer', 'staff', 'auditor', 'operator'):
        harness.client(role)


@pytest.fixture(scope='module')
def _catalogue_preview_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool_inst = SqliteScenarioPool(
        tmp_path_factory.mktemp('catalogue-preview'),
        template_path,
        seed,
        base_setup=_preauth_catalogue_roles,
    )
    try:
        yield pool_inst
    finally:
        pool_inst.close()


@pytest.fixture(scope='module')
def _catalogue_preview_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool_inst = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preauth_catalogue_roles)
    try:
        yield pool_inst
    finally:
        pool_inst.close()


@pytest.fixture
def pg(_catalogue_preview_pg_pool):
    with _catalogue_preview_pg_pool.test_harness() as harness:
        yield harness


@pytest.fixture
def h(_catalogue_preview_sqlite_pool, request):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        return request.getfixturevalue('pg')
    return _catalogue_preview_sqlite_pool.prepare_test()


def cached_pool(h):
    return restore_scenario(h, ('pool',), lambda target: pool(target))


def _build_pool_and_shift(h):
    r = pool(h)
    w = fast_shift(h, fast_workspace(h))['workspace']
    return r, w


def cached_pool_and_shift(h):
    return restore_scenario(h, ('pool_and_shift',), _build_pool_and_shift)


def change(resource, **values):
    return {'kind':'catalogue.update','target_id':resource['id'],'expected_revision':resource['revision'],
        'payload':{'catalogue':'resource_pools','value':{'name':resource['name'],'starts_on':resource['starts_on'],
            'capacity':resource['capacity'],**values},'reason':'Preview a synthetic capacity change'}}


def preview(h,cmd,role='admin',status=200):
    response=h.client(role).post('/api/catalogue/preview',json=cmd)
    assert response.status_code==status,response.text
    return response.json()


def apply(h,cmd,token,status=200,key=None):
    response=h.client('admin').post('/api/commands',headers={'idempotency-key':key or str(uuid.uuid4())},
        json={**cmd,'expected_fingerprint':token})
    assert response.status_code==status,response.text
    return response.json()


def state(h):
    with transaction(h.app.state.engine) as db:
        org=db.get(m.Organisation,h.seed['organisation_id'])
        return [db.scalar(select(func.count()).select_from(cls)) for cls in [m.ResourcePool,m.OperatingCalendar,
            m.Workspace,m.Shift,m.Assignment,m.DefinitionHistory,m.ChangeSet,m.AuditEvent,m.CommandReceipt,m.Outbox]]+[org.input_revision,org.availability_revision]


def test_preview_uses_proposed_capacity_but_rolls_back_everything(h):
    r=pool(h,capacity=2);t=typ(h,r,resources=[{'resource_pool_id':r['id'],'units':2}])
    result=fast_shift(h,fast_workspace(h),typ=t['id']);w=result['workspace'];cmd=change(r,capacity=1)
    before=state(h);detail=h.detail(w);value=preview(h,cmd)
    assert state(h)==before and h.detail(w)==detail
    assert value['before']['capacity']==2 and value['proposed']['capacity']==1
    assert value['workspace_count']==1 and not value['partial'] and not value['committed']
    assert 'POOLED_RESOURCE_CAPACITY' in {f['code'] for f in value['impacts'][0]['introduced']}
    assert value['impacts'][0]['before_error_count']==0 and value['impacts'][0]['after_error_count']>0
    saved=apply(h,cmd,value['source_fingerprint'])
    assert saved['record']['capacity']==1
    assert h.detail(w)['workspace']['revision']==w['revision']
    assert not h.lifecycle(w,'validate')['validation']['valid']


def test_calendar_preview_compares_current_openings_without_advancing_the_draft(h):
    opening = calendar(h)
    attach(h, opening)
    saved = fast_shift(h, fast_workspace(h))
    draft = saved['workspace']
    original = h.detail(draft)
    definition = opening['definition']
    command = {'kind': 'catalogue.update', 'target_id': opening['id'], 'expected_revision': opening['revision'],
               'payload': {'catalogue': 'operating_calendars', 'reason': 'Review synthetic opening hours',
                           'value': {'name': opening['name'], 'starts_on': opening['starts_on'],
                                     'definition': {**definition, 'week': []}}}}
    before = state(h)
    result = preview(h, command)
    impact, = result['impacts']
    closed, = impact['introduced']
    assert (closed['code'], closed['shift_id']) == ('CALENDAR_CLOSED', saved['shift_id'])
    assert impact['resolved'] == [] and impact['saved_draft_validation']['valid']
    assert state(h) == before and h.detail(draft) == original

    committed = apply(h, command, result['source_fingerprint'])['record']
    reopen = {**command, 'expected_revision': committed['revision'],
              'payload': {**command['payload'], 'value': {**command['payload']['value'], 'definition': definition}}}
    before = state(h)
    impact, = preview(h, reopen)['impacts']
    assert impact['resolved'] == [closed] and impact['introduced'] == []
    assert impact['saved_draft_validation']['valid'] and state(h) == before
    assert h.detail(draft)['workspace']['baseline'] == original['workspace']['baseline']


def _build_rank_cover_fixture(h):
    person, unaffected = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        rank = db.scalar(select(m.Membership).where(m.Membership.person_id == person))
        rank.starts_on = date(2026, 10, 4)
        ident, revision = rank.id, rank.revision
    duties = {}
    for kind, start, end, day in [('published', '2026-10-04', '2026-10-11', '2026-10-06'),
                                  ('draft', '2026-10-11', '2026-10-18', '2026-10-12')]:
        rota = fast_workspace(h, f'Synthetic {kind} cover', start, end)
        first = fast_shift(h, rota, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person])
        rota = fast_shift(h, first['workspace'], f'{day}T13:00:00+02:00', f'{day}T17:00:00+02:00', people=[unaffected])['workspace']
        duties[kind] = first['shift_id']
        if kind == 'published':
            fast_publish(h, rota)
    return ident, revision, duties


def rank_cover_fixture(h):
    return restore_scenario(h, ('rank_cover',), _build_rank_cover_fixture)


@pytest.mark.parametrize('action', ['end', 'withdraw'])
def test_rank_cover_preview_lists_only_newly_invalid_duties_and_rolls_back(h, action):
    ident, revision, duties = rank_cover_fixture(h)
    payload = {'reason': 'Review a synthetic rank change'}
    if action == 'end':
        payload['ends_on'] = '2026-10-05'
    cmd = {'kind': 'membership.' + action, 'target_id': ident, 'expected_revision': revision, 'payload': payload}
    before = state(h)
    result = preview(h, cmd, role='coordinator')
    assert not result['partial'] and not result['committed']
    for kind, duty in duties.items():
        impact = result['rank_cover'][f'{kind}_impact']
        assert impact['count'] == 1
        assert [row['shift_id'] for row in impact['sessions']] == [duty]
    assert state(h) == before
    with transaction(h.app.state.engine) as db:
        rank = db.get(m.Membership, ident)
        assert rank.revision == revision and not rank.withdrawn and rank.ends_on is None

    preview(h, cmd, role='staff', status=403)
    changed = {**cmd, 'payload': {**payload, 'reason': 'A different reason'}}
    assert apply(h, changed, result['source_fingerprint'], 409)['error']['code'] == 'STALE_PREVIEW'
    saved = apply(h, cmd, result['source_fingerprint'])['record']
    assert saved['ends_on'] == payload.get('ends_on') and saved['withdrawn'] == (action == 'withdraw')


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('action', ['end', 'withdraw'])
def test_rank_cover_preview_rolls_back_on_postgresql(h, action):
    test_rank_cover_preview_lists_only_newly_invalid_duties_and_rolls_back(h, action)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_catalogue_preview_refuses_a_missing_policy_ordinal(h, monkeypatch):
    from apps.api import catalogue_snapshot_sources as capture

    policy = h.policy({'kind': 'min_rest', 'hours': 11})
    fast_shift(h, fast_workspace(h))
    resource = pool(h, capacity=2)
    before = state(h)
    read = capture._raw_rows

    def omit_ordinal(db, cls, *args, **kwargs):
        keys, rows = read(db, cls, *args, **kwargs)
        if cls is m.RecordInsertion:
            assert db.in_nested_transaction()
            record_at = keys.index('record_id')
            kept = [row for row in rows if row[record_at] != policy['id']]
            assert len(kept) == len(rows) - 1
            return keys, kept
        return keys, rows

    monkeypatch.setattr(capture, '_raw_rows', omit_ordinal)
    result = preview(h, change(resource, capacity=1), status=409)
    assert result['error']['code'] == 'PREVIEW_INPUTS_INCOMPLETE'
    assert state(h) == before
    with transaction(h.app.state.engine) as db:
        assert db.get(m.ResourcePool, resource['id']).capacity == 2


def test_pattern_preview_does_not_revalidate_or_rewrite_existing_duties(h, monkeypatch):
    from .test_series_reconciliation import template, materialise
    series = template(h)
    workspace = materialise(h, series)
    before = h.detail(workspace)
    value = {k: series[k] for k in ('name', 'starts_on', 'ends_on', 'assignment_type_id', 'location_id', 'definition')}
    value = copy.deepcopy(value)
    value['definition']['days'][0]['start_time'] = '09:00'
    cmd = {'kind': 'catalogue.update', 'target_id': series['id'], 'expected_revision': series['revision'],
           'payload': {'catalogue': 'recurring_series', 'value': value, 'reason': 'Change future pattern timing'}}
    monkeypatch.setattr('apps.api.services.catalogue_preview.evaluate',
                        lambda *_: pytest.fail('Pattern edits do not change materialised duties'))
    result = preview(h, cmd)
    assert result['inventory_only'] and result['impacts'] == [] and not result['committed']
    assert h.detail(workspace) == before
    saved = apply(h, cmd, result['source_fingerprint'])['record']
    assert saved['definition'] == value['definition'] and saved['revision'] == series['revision'] + 1
    after = h.detail(workspace)
    assert after['shifts'] == before['shifts'] and after['workspace'] == before['workspace']
    assert after['current_input_revision'] == before['current_input_revision'] + 1
    assert after['current_fingerprint'] == before['current_fingerprint']


@pytest.mark.parametrize('mutate',['reason','value','target','kind','revision'])
def test_exact_proposed_content_and_reason_must_match(h,mutate):
    r=cached_pool(h);cmd=change(r,capacity=2);value=preview(h,cmd);other=copy.deepcopy(cmd)
    if mutate=='reason':other['payload']['reason']='An entirely different reason'
    elif mutate=='value':other['payload']['value']['capacity']=3
    elif mutate=='target':other['target_id']=str(uuid.uuid4())
    elif mutate=='kind':other['kind']='catalogue.create'
    else:other['expected_revision']+=1
    assert apply(h,other,value['source_fingerprint'],409)['error']['code']=='STALE_PREVIEW'


@pytest.mark.parametrize('mutate',['new_workspace','edit_workspace','availability','configuration'])
def test_current_input_and_draft_changes_invalidate_configuration_preview(h,mutate):
    r,w=cached_pool_and_shift(h);cmd=change(r,capacity=2);p=preview(h,cmd)
    if mutate=='new_workspace':fast_workspace(h,'A new active draft')
    elif mutate=='edit_workspace':fast_shift(h,w,start='2026-10-05T08:00:00+02:00',end='2026-10-05T12:00:00+02:00')
    elif mutate=='availability':h.command('coordinator','availability.record',{'person_id':h.seed['people'][0],
        'start':'2026-10-04T08:00:00+02:00','end':'2026-10-04T09:00:00+02:00','kind':'actual_absence','private_reason':'A secret never displayed'})
    else:pool(h,name='Another configured pool')
    assert apply(h,cmd,p['source_fingerprint'],409)['error']['code']=='STALE_PREVIEW'


def test_successful_receipt_replays_even_after_inputs_change(h):
    r=cached_pool(h);cmd=change(r,capacity=2);p=preview(h,cmd);key=str(uuid.uuid4())
    saved=apply(h,cmd,p['source_fingerprint'],key=key);fast_workspace(h,'Later draft')
    assert apply(h,cmd,p['source_fingerprint'],key=key)==saved


@pytest.mark.parametrize('role',['staff','coordinator','approver','credentialer','auditor','operator'])
def test_configuration_preview_permissions_match_real_commands(h,role):
    r=cached_pool(h);preview(h,change(r),role,status=403)


def test_configuration_preview_csrf_and_unknown_command_fail_closed(h):
    r=cached_pool(h);cmd=change(r)
    response=h.client('admin').post('/api/catalogue/preview',json=cmd,headers={'x-csrf-token':'wrong'})
    assert response.status_code==403
    preview(h,{**cmd,'kind':'workspace.publish'},status=422)
    preview(h,{**cmd,'payload':{**cmd['payload'],'catalogue':'unknown'}},status=422)
    preview(h,{**cmd,'target_id':str(uuid.uuid4())},status=404)


def test_failed_schema_preview_rolls_back_without_bumping_inputs(h):
    r=cached_pool(h);before=state(h)
    preview(h,change(r,capacity=-1),status=422)
    assert state(h)==before


def test_new_catalogue_preview_and_apply_do_not_create_duplicate_records(h):
    cmd={'kind':'catalogue.create','payload':{'catalogue':'operating_calendars','value':{
        'name':'Preview not a real row','starts_on':'2020-01-01','definition':{'timezone':'Etc/GMT-2'}},
        'reason':'Create bounded weekly opening'}}
    h.client('admin')  # Establish the audited sign-in before measuring preview side effects.
    before=state(h);p=preview(h,cmd)
    assert state(h)==before and p['before'] is None
    saved=apply(h,cmd,p['source_fingerprint'])
    records=h.get('admin','/api/catalogues')['operating_calendars']
    # The demo seed already contains the departmental working-days calendar.
    assert len(records)==2 and saved['record']['id'] in {record['id'] for record in records}


def test_current_publications_included_without_rewriting_frozen_snapshot(h):
    cal=calendar(h);attach(h,cal)
    w=fast_shift(h,fast_workspace(h))['workspace'];pub=fast_publish(h,w)
    old=h.get('coordinator','/api/publications/'+pub['publication_id'])['snapshot']
    cmd={'kind':'catalogue.update','target_id':cal['id'],'expected_revision':cal['revision'],
        'payload':{'catalogue':'operating_calendars','value':{'name':cal['name'],'starts_on':cal['starts_on'],
            'definition':{'timezone':'Etc/GMT-2','week':[]}},'reason':'Propose closed opening'}}
    p=preview(h,cmd);assert p['impacts'][0]['status']=='published'
    assert 'CALENDAR_CLOSED' in {f['code'] for f in p['impacts'][0]['introduced']}
    apply(h,cmd,p['source_fingerprint'])
    assert h.get('coordinator','/api/publications/'+pub['publication_id'])['snapshot']==old


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_published_rota_is_read_once_unless_an_unsent_change_waits_in_its_copy(h):
    """The working copy stays after a discard and repeats the published rota (#4573)."""
    cal = calendar(h); attach(h, cal)
    pub = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])['publication_id']
    cmd = {'kind': 'catalogue.update', 'target_id': cal['id'], 'expected_revision': cal['revision'],
           'payload': {'catalogue': 'operating_calendars', 'value': {'name': cal['name'], 'starts_on': cal['starts_on'],
               'definition': {'timezone': 'Etc/GMT-2', 'week': []}}, 'reason': 'Propose closed opening'}}
    def read():
        found = preview(h, cmd)
        assert found['workspace_count'] == len(found['impacts'])
        return found['source_fingerprint'], sorted(row['status'] for row in found['impacts'])
    shift = h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts'][0]
    h.command('coordinator', 'publication.changes.prepare', {'reason': 'Look at a replacement'}, pub)
    before, rotas = read()
    assert rotas == ['published']
    revision = h.get('coordinator', f'/api/publications/{pub}/pending-changes')['workspace']['revision']
    changed = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': shift['id'],
        'assignment_id': shift['participants'][0]['id'], 'person_id': h.seed['people'][2], 'reason': 'Arrange cover'}, pub, revision)
    during, rotas = read()
    assert rotas == ['draft', 'published'] and during != before  # a preview read before the change is stale
    h.command('coordinator', 'publication.change.undo', {'change_id': changed['change']['id'], 'reason': 'Keep it as issued'},
              pub, changed['workspace']['revision'])
    assert read()[1] == ['published']


def test_archived_published_rota_is_outside_preview_until_restore(h):
    cal=calendar(h);attach(h,cal)
    w=fast_shift(h,fast_workspace(h))['workspace'];fast_publish(h,w)
    cmd={'kind':'catalogue.update','target_id':cal['id'],'expected_revision':cal['revision'],
        'payload':{'catalogue':'operating_calendars','value':{'name':cal['name'],'starts_on':cal['starts_on'],
            'definition':{'timezone':'Etc/GMT-2','week':[]}},'reason':'Propose closed opening'}}
    w=h.detail(w)['workspace']
    w=h.command('coordinator','workspace.archive',{'reason':'Keep only as archived history'},w['id'],w['revision'],
                hydrate_validation=False)['workspace']
    archived=preview(h,cmd);assert archived['workspace_count']==0 and archived['impacts']==[]
    h.command('coordinator','workspace.restore',{'reason':'Restore this rota'},w['id'],w['revision'],hydrate_validation=False)
    restored=preview(h,cmd);assert [i['workspace_id'] for i in restored['impacts']]==[w['id']]


def test_fresh_type_change_shows_operational_and_explicit_refresh_consequences(h):
    w=fast_shift(h,fast_workspace(h))['workspace']
    t=next(t for t in h.get('admin','/api/catalogues')['assignment_types'] if t['id']==h.seed['type'])
    definition=copy.deepcopy(t['definition']);definition['requirements'][0]['minimum']=3
    cmd={'kind':'catalogue.update','target_id':t['id'],'expected_revision':t['revision'],
        'payload':{'catalogue':'assignment_types','value':{'name':t['name'],'description':t['description'],'starts_on':t['starts_on'],'definition':definition},'reason':'New staffing level'}}
    p=preview(h,cmd);impact=p['impacts'][0]
    assert 'COVERAGE_GAP' in {f['code'] for f in impact['introduced']}
    findings = impact['saved_draft_validation']['findings']
    assert any(f['code'] == 'COVERAGE_GAP' and f['detail']['required'] == 3 for f in findings)
    assert 'TYPE_VERSION_CHANGED' not in {f['code'] for f in findings}
    assert h.detail(w)['workspace']['revision']==w['revision']


def test_colour_only_type_change_needs_no_draft_refresh(h):
    w=fast_shift(h,fast_workspace(h))['workspace']
    t=next(t for t in h.get('admin','/api/catalogues')['assignment_types'] if t['id']==h.seed['type'])
    definition={**copy.deepcopy(t['definition']),'colour':'violet'}
    cmd={'kind':'catalogue.update','target_id':t['id'],'expected_revision':t['revision'],
        'payload':{'catalogue':'assignment_types','value':{'name':t['name'],'description':t['description'],'starts_on':t['starts_on'],'definition':definition},'reason':'Planner colour'}}
    p=preview(h,cmd);apply(h,cmd,p['source_fingerprint'])
    codes={f['code'] for f in h.lifecycle(w,'validate')['workspace']['validation']['findings']}
    assert 'TYPE_VERSION_CHANGED' not in codes


def _build_pool_four_drafts(h):
    r = pool(h)
    for n in range(4):
        fast_shift(h, fast_workspace(h, 'Bounded draft ' + str(n)))
    return r


@pytest.mark.parametrize('bounds', [(3, 5000), (40, 1)])
def test_preview_above_its_bound_reports_exact_totals_and_never_blocks_save(h, monkeypatch, bounds):
    # SW3-D-01: a department-scale forward scope used to refuse the preview (409), so the save was never sent.
    from apps.api.services import catalogue_preview
    r = restore_scenario(h, ('pool_four_drafts',), _build_pool_four_drafts)
    monkeypatch.setattr(catalogue_preview, 'limits', lambda db: bounds)
    result=preview(h,change(r,capacity=2))
    assert result['partial'] and result['impacts']==[]
    assert (result['workspace_count'], result['session_count'])==(4, 4)
    apply(h,change(r,capacity=2),result['source_fingerprint'])
    assert next(p for p in h.get('admin','/api/catalogues')['resource_pools'] if p['id']==r['id'])['capacity']==2


def test_preview_bound_counts_only_upcoming_sessions(h, monkeypatch):
    from apps.api.services import catalogue_preview
    r=pool(h)
    w=fast_workspace(h,'Spans today','2026-10-01','2026-10-11')
    w=fast_shift(h,w,start='2026-10-02T08:00:00+02:00',end='2026-10-02T12:00:00+02:00')['workspace']
    w=fast_shift(h,w,start='2026-10-05T08:00:00+02:00',end='2026-10-05T12:00:00+02:00')['workspace']
    monkeypatch.setattr(catalogue_preview, 'limits', lambda db: (40, 1))
    result=preview(h,change(r,capacity=2))
    assert not result['partial'] and result['session_count']==1
    assert [i['workspace_id'] for i in result['impacts']]==[w['id']]


def test_catalogue_refuses_to_silently_omit_rules_at_display_bound(h):
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Policy(department_id=h.seed['department_id'], name=f'Bound check {i}',
            kind='min_rest', definition={'rule': {'kind': 'min_rest', 'hours': 12}},
            owner='Synthetic owner', source='Synthetic display-bound check', starts_on=date(2026, 1, 1),
            created_by=h.seed['identities']['coordinator']) for i in range(4001))
    response = h.get('coordinator', '/api/catalogues', status=409)
    assert response['error']['code'] == 'CATALOGUE_LIMIT'


def test_programme_impact_is_operational_but_does_not_commit(h):
    cmd={'kind':'catalogue.create','payload':{'catalogue':'programmes','value':{
        'name':'Not a clinical credit engine','starts_on':'2020-01-01'},'reason':'Catalogue inventory'}}
    p=preview(h,cmd,role='coordinator')
    assert not p['inventory_only'] and not p['committed']


def test_completed_periods_do_not_accumulate_against_forward_operational_preview(h):
    r=pool(h)
    old=fast_workspace(h,'Completed historical period','2025-01-06','2025-01-13')
    old=fast_shift(h,old,start='2025-01-06T08:00:00+02:00',end='2025-01-06T12:00:00+02:00')['workspace']
    issued=fast_publish(h,old);snapshot=h.get('coordinator','/api/publications/'+issued['publication_id'])['snapshot']
    current=fast_shift(h,fast_workspace(h))['workspace']
    value=preview(h,change(r,capacity=2))
    assert value['workspace_count']==1 and value['impacts'][0]['workspace_id']==current['id']
    assert 'Completed periods' in value['scope'] and value['scope_starts_on']
    apply(h,change(r,capacity=2),value['source_fingerprint'])
    assert h.get('coordinator','/api/publications/'+issued['publication_id'])['snapshot']==snapshot


def _build_discarded_draft_fixture(h):
    resource = pool(h)
    current = fast_shift(h, fast_workspace(h, 'Current draft'))['workspace']
    discarded = fast_shift(h, fast_workspace(h, 'Discarded draft'))['workspace']
    discarded = h.command('coordinator', 'workspace.archive', {'reason': 'Keep only as discarded history'},
                          discarded['id'], discarded['revision'], hydrate_validation=False)['workspace']
    return resource, current, discarded


@pytest.mark.parametrize('bound', [(1, 5000), (40, 1)])
def test_discarded_drafts_are_outside_preview_and_its_bounds(h, monkeypatch, bound):
    from apps.api.services import catalogue_preview
    resource, current, discarded = restore_scenario(h, ('discarded_draft',), _build_discarded_draft_fixture)
    before, detail = state(h), h.detail(discarded)
    # Each draft has one session. Discarded rows must consume neither bound, regardless of retained history.
    monkeypatch.setattr(catalogue_preview, 'limits', lambda db: bound)
    result = preview(h, change(resource, capacity=2))
    assert not result['partial'] and result['workspace_count'] == 1 and [i['workspace_id'] for i in result['impacts']] == [current['id']]
    assert 'discarded drafts' in result['scope']
    assert state(h) == before and h.detail(discarded) == detail


def test_discard_and_restore_each_invalidate_configuration_preview(h):
    resource, workspace = cached_pool_and_shift(h)
    command = change(resource, capacity=2)
    active = preview(h, command)
    workspace = h.command('coordinator', 'workspace.archive', {'reason': 'Discard this draft'},
                          workspace['id'], workspace['revision'], hydrate_validation=False)['workspace']
    assert apply(h, command, active['source_fingerprint'], 409)['error']['code'] == 'STALE_PREVIEW'
    discarded = preview(h, command)
    assert discarded['workspace_count'] == 0 and discarded['impacts'] == []
    workspace = h.command('coordinator', 'workspace.restore', {'reason': 'Restore this draft'},
                          workspace['id'], workspace['revision'], hydrate_validation=False)['workspace']
    assert apply(h, command, discarded['source_fingerprint'], 409)['error']['code'] == 'STALE_PREVIEW'
    restored = preview(h, command)
    assert restored['workspace_count'] == 1 and restored['impacts'][0]['workspace_id'] == workspace['id']
    assert apply(h, command, restored['source_fingerprint'])['record']['capacity'] == 2


def test_organisation_local_date_rollover_invalidates_forward_scope_preview(h,monkeypatch):
    from datetime import timedelta
    from apps.api.services import catalogue_preview
    r=cached_pool(h);cmd=change(r,capacity=2);value=preview(h,cmd)
    original=catalogue_preview.operational_day
    monkeypatch.setattr(catalogue_preview,'operational_day',lambda db,actor:original(db,actor)+timedelta(days=1))
    assert apply(h,cmd,value['source_fingerprint'],409)['error']['code']=='STALE_PREVIEW'


def lifecycle_preview_command(kind, row, **payload):
    return {'kind': kind, 'target_id': row['id'], 'expected_revision': row['revision'],
            'payload': {'reason': 'Review synthetic forward cover', **payload}}


def lifecycle_preview_apply(h, cmd, result, role, status=200):
    response = h.client(role).post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
        json={**cmd, 'expected_fingerprint': result['source_fingerprint']})
    assert response.status_code == status, response.text
    return response.json()


def lifecycle_duties(h, *, typ=None, people=None):
    duties = {}
    for kind, first, last, day in (('published', 4, 11, 6), ('draft', 11, 18, 12)):
        w = fast_workspace(h, f'Synthetic {kind} lifecycle', f'2026-10-{first:02}', f'2026-10-{last:02}')
        a, b = f'2026-10-{day:02}T08:00:00+03:00', f'2026-10-{day:02}T12:00:00+03:00'
        placed = fast_shift(h, w, a, b, typ=typ, people=people(a, b) if callable(people) else people)
        duties[kind] = placed['shift_id']
        if kind == 'published':
            fast_publish(h, placed['workspace'])
    return duties


def assert_lifecycle_duties(result, duties):
    assert not result.get('partial') and not result['committed']
    for kind, duty in duties.items():
        group = result[f'{kind}_impact']
        assert group['count'] == 1
        assert [row['shift_id'] for row in group['sessions']] == [duty]


def _build_clinic_lifecycle_fixture(h):
    from apps.api.serialization import record

    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.Eligibility).where(m.Eligibility.person_id == h.seed['people'][0],
            m.Eligibility.service_id == h.seed['services'][0]))
        row.starts_on = date(2026, 10, 4)
        row.ends_on = date(2026, 10, 18)
        credential = record(row)
    duties = lifecycle_duties(h)
    # An already broken draft duty cannot enter the removal report.
    other = fast_workspace(h, 'Synthetic already uncovered', '2026-10-18', '2026-10-25')
    placed = fast_shift(h, other, '2026-10-19T08:00:00+03:00', '2026-10-19T12:00:00+03:00', people=[])
    with transaction(h.app.state.engine, write=True) as db:
        shift = db.get(m.Shift, placed['shift_id'])
        db.add(m.Assignment(shift_id=shift.id, person_id=h.seed['people'][0], start=shift.start, end=shift.end))
    return credential, duties


@pytest.mark.parametrize('action', ['end', 'withdraw', 'update_dates'])
def test_clinic_lifecycle_previews_only_newly_lost_cover(h, action):
    credential, duties = restore_scenario(h, ('clinic_lifecycle',), _build_clinic_lifecycle_fixture)
    retained = None
    if action != 'withdraw':  # a covered duty of the same person and clinic inside the shortened dates keeps its cover
        kept = fast_workspace(h, 'Synthetic retained cover', '2026-10-04', '2026-10-11')
        retained = fast_shift(h, kept, '2026-10-04T08:00:00+03:00', '2026-10-04T12:00:00+03:00')['shift_id']
    cmd = lifecycle_preview_command('eligibility.' + action, credential,
        **({'ends_on': '2026-10-05'} if action != 'withdraw' else {}))
    h.client('credentialer')  # Keep the first sign-in audit outside the preview's state comparison.
    before = state(h)
    result = preview(h, cmd, role='credentialer')
    assert_lifecycle_duties(result, duties)
    assert retained not in {row['shift_id'] for kind in duties for row in result[f'{kind}_impact']['sessions']}
    assert state(h) == before
    changed = {**cmd, 'payload': {**cmd['payload'], 'reason': 'Different reviewed content'}}
    assert lifecycle_preview_apply(h, changed, result, 'credentialer', 409)['error']['code'] == 'STALE_PREVIEW'
    saved = lifecycle_preview_apply(h, cmd, result, 'credentialer')['record']
    if action == 'withdraw':
        assert saved['withdrawn']
    else:
        assert saved['ends_on'] == '2026-10-05'


def test_rank_date_shortening_uses_the_same_preview(h):
    ident, revision, duties = rank_cover_fixture(h)
    cmd = lifecycle_preview_command('membership.update_dates', {'id': ident, 'revision': revision}, ends_on='2026-10-05')
    assert_lifecycle_duties(preview(h, cmd, role='coordinator'), duties)


def _build_grant_lifecycle_fixture(h):
    from apps.api.serialization import record
    from .governance_support import identity
    from .test_attachments import setup

    trainee, _, supervisor, typ = setup(h)
    with transaction(h.app.state.engine) as db:
        grant = record(db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == supervisor,
            m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])).one())

    def pair(a, b):
        return [{'person_id': trainee, 'start': a, 'end': b, 'participation': 'trainee', 'supervisor_person_id': supervisor},
                {'person_id': supervisor, 'start': a, 'end': b, 'participation': 'supervisor'},
                {'person_id': h.seed['people'][1], 'start': a, 'end': b, 'participation': 'supervisor'}]

    duties = lifecycle_duties(h, typ=typ, people=pair)
    identity(h, 'cover-review', ['credentialer', 'coordinator'])
    h.client('cover-review')
    return grant, duties


@pytest.mark.parametrize('action', ['revoke', 'update_dates'])
def test_losing_a_grant_previews_the_named_supervision_gap_without_expanding_read_access(h, action):
    grant, duties = restore_scenario(h, ('grant_lifecycle',), _build_grant_lifecycle_fixture)
    cmd = lifecycle_preview_command('grant.' + action, grant, ends_on='2026-10-05')
    assert_lifecycle_duties(preview(h, cmd, role='cover-review'), duties)
    limited = preview(h, cmd, role='credentialer')
    assert limited['cover_limited'] and 'workspace_count' not in limited and 'session_count' not in limited
    assert limited['published_impact'] == limited['draft_impact'] == {'count': 0, 'sessions': []}
    assert all(duty not in str(limited) for duty in duties.values())
    preview(h, cmd, role='staff', status=403)


@pytest.mark.parametrize('kind', ['programme_membership.withdraw', 'rotation.remove'])
def test_ending_a_training_record_previews_scoped_cover(h, kind):
    from .test_alpha_calendar import programme

    programme_row, member, cohort = programme(h)
    if kind == 'programme_membership.withdraw':
        member = h.configure('programme_memberships', {'person_id': member['person_id'], 'programme_id': programme_row['id'],
            'starts_on': '2026-10-04', 'ends_on': '2026-11-01'}, member['id'], member['revision'], role='coordinator')['record']
        scope = {'programme_id': programme_row['id']}
        cmd = lifecycle_preview_command(kind, member)
    else:
        typ = h.configure('rotation_types', {'name': 'Synthetic cover rotation', 'starts_on': '2020-01-01'})['record']
        rotation = h.configure('rotations', {'rotation_type_id': typ['id'], 'person_id': member['person_id'],
            'cohort_id': cohort['id'], 'starts_on': '2026-10-04', 'ends_on': '2026-11-01'}, role='coordinator')['record']
        scope = {'rotation_type_id': typ['id']}
        cmd = {'kind': kind, 'payload': {'items': [{'id': rotation['id'], 'revision': rotation['revision']}],
                                       'reason': 'Review synthetic rotation withdrawal'}}
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope)
    duties = lifecycle_duties(h)
    before = state(h)
    result = preview(h, cmd, role='coordinator')
    assert_lifecycle_duties(result, duties)
    assert state(h) == before
    lifecycle_preview_apply(h, cmd, result, 'coordinator')


def _build_person_lifecycle_fixture(h):
    from .test_contact_preview_perf import person

    duties = lifecycle_duties(h)
    row = person(h)
    return duties, row


@pytest.mark.parametrize('bulk', [False, True])
def test_switching_off_a_person_previews_assigned_duties(h, bulk):
    from .test_contact_preview_perf import change as person_change

    duties, row = restore_scenario(h, ('person_lifecycle',), _build_person_lifecycle_fixture)
    cmd = ({'kind': 'catalogue.bulk_update', 'payload': {'catalogue': 'people', 'active': False,
        'items': [{'id': row['id'], 'revision': row['revision']}], 'reason': 'Review synthetic deactivation'}}
        if bulk else person_change(row, active=False))
    h.client('admin')
    before = state(h)
    result = preview(h, cmd)
    assert_lifecycle_duties(result, duties)
    assert state(h) == before
    saved = lifecycle_preview_apply(h, cmd, result, 'admin')
    assert (saved['records'][0] if bulk else saved['record'])['active'] is False


def test_bulk_shortening_binds_the_combined_duty_preview(h):
    ident, revision, duties = rank_cover_fixture(h)
    item = lifecycle_preview_command('membership.update_dates', {'id': ident, 'revision': revision}, ends_on='2026-10-05')
    body = {'kind': 'bulk.apply', 'payload': {'reason': 'Review synthetic bulk shortening',
        'items': [{'item_kind': item['kind'], 'target_id': ident, 'expected_revision': revision, 'payload': item['payload']}],
        'resolutions': {'0': 'shorten_anyway'}}}
    before = state(h)
    response = h.client('coordinator').post('/api/commands/preview', json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert state(h) == before
    assert result['published_impact']['sessions'][0]['shift_id'] == duties['published']
    assert result['draft_impact']['sessions'][0]['shift_id'] == duties['draft']
    fast_shift(h, fast_workspace(h, 'Changed after preview', '2026-10-18', '2026-10-25'),
               '2026-10-19T08:00:00+03:00', '2026-10-19T12:00:00+03:00')
    assert lifecycle_preview_apply(h, body, result, 'coordinator', 409)['error']['code'] == 'STALE_PREVIEW'


@pytest.mark.parametrize('family', ['person.workload', 'person.overtime'])
def test_retiring_an_approved_fact_is_previewed_without_changing_the_live_fact(h, family):
    from .test_scheduling_facts_api import decide, workload

    if family == 'person.workload':
        payload = workload(h)
    else:
        payload = {'kind': 'overtime_offer', 'person_id': h.seed['people'][0], 'catalogue_id': 'overtime_offers',
            'line': {'id': str(uuid.uuid4()), 'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
                     'numbers': {'apply': {'level': 'medium'}}},
            'reason': 'Synthetic overtime allowance'}
    row = h.command('coordinator', family + '.propose', payload)['fact']
    row = decide(h, row)['fact']
    cmd = lifecycle_preview_command(family + '.retire', row)
    before = state(h)
    result = preview(h, cmd, role='approver')
    assert result['cover_preview'] and not result['committed'] and state(h) == before
    assert result['published_impact'] == result['draft_impact'] == {'count': 0, 'sessions': []}
    assert lifecycle_preview_apply(h, cmd, result, 'approver')['fact']['status'] == 'retired'


@pytest.mark.parametrize('kind', ['contact', 'cover'])
def test_prepare_preview_trial_restores_session_info_and_revisions(h, kind):
    from apps.api.auth import Actor, effective_roles
    from apps.api.db import bind_organisation
    from apps.api.services import bulk, catalogue_preview
    from packages.contracts import schemas as s
    from .test_contact_preview_perf import change as person_change, person

    if kind == 'contact':
        raw = person_change(person(h), title='Synthetic trial contact title')
        role = 'admin'
    else:
        ident, revision, _ = rank_cover_fixture(h)
        raw = lifecycle_preview_command('membership.end', {'id': ident, 'revision': revision}, ends_on='2026-10-05')
        role = 'coordinator'

    command = s.Command.model_validate(raw)
    actor = Actor(h.seed['identities'][role], h.seed['department_id'], h.seed['organisation_id'],
                  'Synthetic reviewer', effective_roles({role}), None, 'session')
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)
        org = db.get(m.Organisation, actor.organisation_id)
        original_revisions = (org.input_revision, org.availability_revision)
        before = catalogue_preview.capture_before(db, actor, command, skip_contact_snapshots=(kind == 'contact'))
        bulk_state = {'operations': 1, 'history': [('availability.update', org, 'Synthetic preview', {'revision': 1})]}
        db.info['bulk'] = bulk_state
        db.info['event_recipient_contexts'] = {'existing': {'name': 'Synthetic recipient'}}
        assert '_snapshot_input_revisions' not in db.info
        before_info = bulk._copy_preview_metadata(db.info)
        prepared = catalogue_preview.prepare_preview(db, actor, command, before, h.settings)
        assert prepared is not None
        assert '_snapshot_input_revisions' not in db.info
        assert db.info['bulk'] is bulk_state
        # Session-level SQLAlchemy listener markers (*_events) intentionally survive rollback.
        strip_events = lambda info: {k: v for k, v in info.items() if not (isinstance(k, str) and k.endswith('_events'))}
        assert strip_events(db.info) == strip_events(before_info)
        assert (org.input_revision, org.availability_revision) == original_revisions


def test_catalogue_preview_replays_capacity_slot_closures_with_large_shift_batch(h, monkeypatch):
    resource = pool(h, capacity=2)
    duty_type = typ(h, resource, resources=[{'resource_pool_id': resource['id'], 'units': 2}])
    saved = fast_shift(h, fast_workspace(h), typ=duty_type['id'])
    workspace_id, first_shift_id = saved['workspace']['id'], saved['shift_id']

    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, workspace_id)
        template = db.get(m.Shift, first_shift_id)
        department = db.get(m.Department, workspace.department_id)
        organisation = db.get(m.Organisation, department.organisation_id)
        for _ in range(1000):
            db.add(m.Shift(
                workspace_id=workspace.id, assignment_type_id=template.assignment_type_id,
                type_revision=template.type_revision, type_snapshot=template.type_snapshot,
                location_id=template.location_id, start=template.start, end=template.end,
                cancelled=True, cancellation_reason='Synthetic cancelled shift for preview batching',
                attributes={}, template_skipped=[]))
        db.add(m.CapacitySlotAbsenceClosure(
            organisation_id=organisation.id, department_id=department.id, workspace_id=workspace.id,
            shift_id=template.id, service_id=h.seed['services'][0], person_id=h.seed['people'][0],
            capacity_slot_key='synthetic-slot-1', closure_scope='person_capacity',
            reason='Synthetic capacity closure for preview regression', effective_start=template.start,
            effective_end=template.end, status='active'))

    built = {}
    from apps.api.services import catalogue_preview
    evaluate = catalogue_preview.evaluate_preview

    def inspect_build(prepared):
        shifts = prepared['workspaces'][0]['after']['shifts']
        projected = next(row for row in shifts if row['id'] == first_shift_id)
        built['closure'] = projected['capacity_slot_closures'][0]
        assert built['closure']['shift_id'] == first_shift_id
        return evaluate(prepared)

    monkeypatch.setattr(catalogue_preview, 'evaluate_preview', inspect_build)
    result = preview(h, change(resource, capacity=1))
    assert result['committed'] is False
    assert built['closure']['capacity_slot_key'] == 'synthetic-slot-1'

