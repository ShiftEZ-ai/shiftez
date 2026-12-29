"""SQL-count and response-parity regressions for batched search, bulk, PWA, schedule_view, and job_reads."""
from datetime import date, timedelta
import base64
import os
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import event, insert, select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import bind_organisation, transaction
from apps.api.services import bulk, bulk_selection, bulk_staged, job_reads, pwa, schedule_view, search
from packages.contracts import schemas as s
from scripts.system_command import LEGACY_PREFIX

DATA_KEY_ATTR = f'{LEGACY_PREFIX}_data_key'


def _capture_sql(engine, fn):
    sqls = []

    def listen(_conn, _cursor, stmt, _params, _ctx, _many):
        sqls.append(' '.join(stmt.lower().split()))

    event.listen(engine, 'before_cursor_execute', listen)
    try:
        return fn(), sqls
    finally:
        event.remove(engine, 'before_cursor_execute', listen)


def _actor(h, role='coordinator', roles=None):
    role_set = frozenset(roles or ({'admin', 'coordinator', 'approver'} if role == 'coordinator' else {role}))
    person_id = h.seed['people'][0] if role != 'staff' else h.seed['people'][1]
    return Actor(h.seed['identities'][role], h.seed['department_id'], h.seed['organisation_id'],
                 f'Synthetic {role}', role_set, person_id, f'sess-{role}')


def test_search_batches_matching_entities_and_skips_unused_queries(h):
    actor = _actor(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)
        tag = m.Tag(department_id=actor.department_id, name='Priority Search Tag', labels=['people', 'policies'])
        db.add(tag)
        db.flush()
        db.add(m.TagMember(department_id=actor.department_id, tag_id=tag.id, kind='people', member_id=h.seed['people'][0]))

    def run_matching():
        with transaction(engine) as db:
            bind_organisation(db, actor.organisation_id)
            kinds = tuple(search.registry()['policies']['reference_kinds'])
            return search.matching_entities(db, actor, kinds, 'Priority', s.SearchOptions(scope='all'))

    found, sqls = _capture_sql(engine, run_matching)
    assert len(sqls) == 1, f'Expected 1 batched UNION ALL query, got {len(sqls)}: {sqls}'
    assert found['tags'] and 'Priority Search Tag' in found['_tag_names']

    first_name = _tx(engine, actor, lambda db: db.get(m.Person, h.seed['people'][0]).display_name)

    def run_self():
        with transaction(engine) as db:
            bind_organisation(db, actor.organisation_id)
            pred = search.predicate(db, actor, 'people', first_name, s.SearchOptions(scope='self'))
            return list(db.scalars(select(m.Person.id).where(pred)))

    self_ids, self_sqls = _capture_sql(engine, run_self)
    assert len(self_sqls) == 1, f'Expected 0 extra queries for scope=self, got {len(self_sqls)}: {self_sqls}'
    assert all('from departments' not in q and 'from organisations' not in q for q in self_sqls)
    assert h.seed['people'][0] in self_ids


def test_bulk_selection_rows_and_parent_counts_stay_bounded_with_parity(h):
    actor = _actor(h)
    engine = h.app.state.engine
    w = h.workspace('Bulk selection speed', '2026-10-04', '2026-10-18')
    for day in range(4, 14):
        w = h.shift(w, f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00')['workspace']

    bulk_selection._ROWS_CACHE.clear()
    payload = {'selection': {'collection': 'people', 'where': {}}, 'columns': ['display_name'],
               'sort': [{'field': 'status'}], 'offset': 0, 'limit': 100}
    miss_res, miss_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk_selection.rows(db, actor, payload)))
    hit_res, _ = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk_selection.rows(db, actor, payload)))
    assert len(miss_sqls) <= 4, f'Expected <=4 SQL on people rows miss, got {len(miss_sqls)}: {miss_sqls}'
    assert miss_res == hit_res

    bulk_selection._ROWS_CACHE.clear()
    sess_payload = {'selection': {'collection': 'sessions', 'where': {}},
                    'columns': ['start', 'end', 'location_id'],
                    'sort': [{'field': 'start'}], 'offset': 0, 'limit': 5}
    sess_res, sess_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk_selection.rows(db, actor, sess_payload)))
    full_res = _tx(engine, actor, lambda db: bulk_selection.rows(db, actor, {**sess_payload, 'columns': []}))
    assert len(sess_sqls) <= 5, f'Expected <=5 SQL on light sessions rows, got {len(sess_sqls)}: {sess_sqls}'
    assert not any('from assignments' in q or 'from shift_services' in q for q in sess_sqls)
    assert sess_res['count'] == full_res['count'] == 10
    assert [{k: r[k] for k in ('id', 'revision', 'status', 'start', 'end', 'location_id')} for r in sess_res['rows']] == [
        {k: r[k] for k in ('id', 'revision', 'status', 'start', 'end', 'location_id')} for r in full_res['rows']]

    parent_res, parent_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk_selection.resolve(db, actor, {
        'collection': 'eligibilities', 'parent': {'collection': 'people', 'selection': {'where': {}}}})))
    assert len(parent_sqls) <= 5, f'Expected <=5 SQL for parent resolve, got {len(parent_sqls)}: {parent_sqls}'
    assert parent_res['count'] == sum(parent_res['by_parent'].values())


def test_bulk_preview_preloads_contacts_and_tags_without_n_plus_1(h):
    actor = _actor(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)
        extra = [m.Person(organisation_id=actor.organisation_id, display_name=f'Bulk Person {i:02d}') for i in range(25)]
        db.add_all(extra)
        tag = m.Tag(department_id=actor.department_id, name='Bulk Perf Tag', labels=['people'])
        db.add(tag)
        db.flush()
        db.execute(insert(m.Membership), [
            {'department_id': actor.department_id, 'person_id': p.id, 'category_id': h.seed['category'],
             'starts_on': date(2026, 1, 1)} for p in extra
        ])
        tag_id = tag.id

    upd_cmd = s.Command(kind='bulk.apply', payload={
        'selection': {'collection': 'people', 'where': {}}, 'item_kind': 'catalogue.update',
        'common': {'catalogue': 'people'}, 'changes': [{'field': 'given_name', 'how': 'set', 'value': 'Synth'}],
        'reason': 'Batch update names'})
    upd_res, upd_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk.preview(db, actor, upd_cmd, h.settings)))
    assert upd_res['counts']['ready'] >= 25
    assert sum('from contact_types' in q for q in upd_sqls) <= 2
    assert sum('from person_contacts' in q for q in upd_sqls) <= 2

    tag_cmd = s.Command(kind='bulk.apply', payload={
        'selection': {'collection': 'people', 'where': {}}, 'common': {'catalogue': 'people'},
        'changes': [{'action': 'tag', 'how': 'add', 'value': [tag_id]}],
        'reason': 'Batch tag people'})
    tag_res, tag_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk.preview(db, actor, tag_cmd, h.settings)))
    assert tag_res['counts']['ready'] >= 25
    assert sum('from tag_members' in q for q in tag_sqls) <= 2


def test_bulk_staged_receipt_reply_batches_reviews(h):
    actor = _actor(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)
        rows = [m.BulkStaged(
            department_id=actor.department_id, owner_id=h.seed['identities']['approver'],
            payload={'items': [{'item_kind': 'catalogue.update', 'target_id': h.seed['people'][0],
                                'expected_revision': 1, 'payload': {'catalogue': 'people', 'value': {'given_name': f'G{i}'}}}],
                     'reason': f'Review {i}'},
            created_at=m.now(), expires_at=m.now() + timedelta(days=7),
            status='waiting', review_role='coordinator') for i in range(6)]
        db.add_all(rows)
        db.flush()
        body = {'reviews': [{'id': r.id, 'payload': {}} for r in rows]}

    reply, sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: bulk_staged.receipt_reply(db, actor, body, receipt=None)))
    assert len(sqls) <= 5, f'Expected batched staged lookup, got {len(sqls)}: {sqls}'
    assert len(reply['reviews']) == 6


def test_pwa_status_and_queue_project_columns_and_skip_ciphertexts(h):
    actor = _actor(h)
    engine = h.app.state.engine
    key = ec.generate_private_key(ec.SECP256R1())
    b64 = lambda v: base64.urlsafe_b64encode(v).rstrip(b'=').decode()
    for name, val in {DATA_KEY_ATTR: os.urandom(32).hex(),
                      'vapid_private_key': b64(key.private_numbers().private_value.to_bytes(32, 'big')),
                      'vapid_key_id': 'test-k', 'vapid_subject': 'mailto:push@example.org'}.items():
        object.__setattr__(h.settings, name, val)
    h.command('operator', 'pwa.system.update', {**s.PwaSystemSettings(enabled=True).model_dump(), 'reason': 'Enable'}, revision=1)
    h.command('admin', 'notification.policy.update', {'department_id': actor.department_id, 'push_enabled': True, 'reason': 'Enable'}, revision=1)
    with transaction(engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)
        inst = m.PushInstallation(identity_id=actor.identity_id, department_id=actor.department_id,
                                  installation_hint='perf-dev', label='Phone', platform='ios',
                                  state='enabled', state_reason='', last_reconciled_at=m.now())
        db.add(inst); db.flush()
        db.add(m.PushEnrollment(installation_id=inst.id, department_id=actor.department_id))
        db.add(m.PushSubscriptionVersion(installation_id=inst.id, revision=1, endpoint_digest='d1',
                                         endpoint_ciphertext='enc-ep', p256dh_ciphertext='enc-p', auth_ciphertext='enc-a',
                                         vapid_key_id='test-k', state='active', last_accepted_at=m.now()))

    status_res, status_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: pwa.status(db, actor, h.settings)))
    assert len(status_sqls) <= 6, f'Expected <=6 SQL for pwa.status, got {len(status_sqls)}: {status_sqls}'
    assert not any('endpoint_ciphertext' in q or 'p256dh_ciphertext' in q for q in status_sqls)
    assert status_res['readiness'] == 'ready' and len(status_res['installations']) == 1

    eff_res, eff_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: pwa.effective_events(db, actor)))
    assert len(eff_sqls) == 1, f'Expected 1 SQL for pwa.effective_events, got {len(eff_sqls)}: {eff_sqls}'
    assert eff_res == status_res['preferences']

    empty_reach, reach_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: pwa.reach_channels(db, None, [], h.settings)))
    assert empty_reach == {} and reach_sqls == []


def test_schedule_view_reuses_shifts_and_directory_queries(h):
    actor = _actor(h)
    engine = h.app.state.engine
    w = h.shift(h.workspace('Sched perf', '2026-10-04', '2026-10-11'))['workspace']
    h.publish(w)

    schedule_view._summaries.clear(); schedule_view._operational_cache.clear(); schedule_view._schedule_etags.clear()
    (_, days_body), days_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db:
        schedule_view.days(db, actor, date(2026, 10, 1), date(2026, 11, 1))))
    assert sum(q.startswith('select shifts.') for q in days_sqls) == 1, f'Expected shifts queried once in days(): {days_sqls}'
    assert sum(q.startswith('select assignments.') or q.startswith('select shifts.workspace_id, assignments.') for q in days_sqls) == 1
    assert days_body['days']['2026-10-04'][0]['sessions'] == 1

    schedule_view._schedule_etags.clear()
    (_, sess_body), sess_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db:
        schedule_view.sessions(db, actor, date(2026, 10, 1), date(2026, 11, 1))))
    assert sum(q.startswith('select people.id, people.display_name') for q in sess_sqls) == 1
    assert sum(q.startswith('select services.') for q in sess_sqls) == 1
    assert len(sess_body['shifts']) == 1 and len(sess_body['people']) >= 1


def test_job_reads_status_metadata_and_single_draft_proposals(h):
    actor = _actor(h)
    engine = h.app.state.engine
    w = h.shift(h.workspace('Jobs perf'))['workspace']
    with transaction(engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)
        job = m.Job(id='perf-job-1', department_id=actor.department_id, workspace_id=w['id'],
                    requested_by=actor.identity_id, kind='generation', status='succeeded',
                    input_fingerprint='fp-1', input_snapshot={'generation_engine': 'cp_sat'},
                    read_metadata={'input_snapshot': {'generation_engine': 'cp_sat'}, 'input_fingerprint': 'fp-1',
                                   'result': {'status': 'candidate_feasible', 'summary': {'changed': 1}}},
                    result_summary={'result': {'status': 'candidate_feasible', 'additions': [], 'removals': [],
                                               'optimality_proven': False}},
                    result={'status': 'candidate_feasible', 'additions': [], 'removals': [], 'optimality_proven': False})
        db.add(job)

    meta_a, sqls_a = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: job_reads.status_metadata(db, 'perf-job-1')))
    meta_b, sqls_b = _capture_sql(engine, lambda: _tx(engine, actor, lambda db: job_reads.status_metadata(db, 'perf-job-1', version=(1, 0))))
    assert len(sqls_a) == 1 and len(sqls_b) == 1
    assert meta_a == meta_b and meta_a['input_fingerprint'] == 'fp-1'

    props, prop_sqls = _capture_sql(engine, lambda: _tx(engine, actor, lambda db:
        job_reads.proposals(db, actor, [db.get(m.Workspace, w['id'])])))
    assert any('from jobs' in q and 'row_number()' not in q for q in prop_sqls)
    assert w['id'] in props and props[w['id']]['job_id'] == 'perf-job-1'


def _tx(engine, actor, fn):
    with transaction(engine) as db:
        bind_organisation(db, actor.organisation_id)
        return fn(db)
