"""Fix-list pages: at 51, 100 and 500 synthetic causes every cause is read exactly once, Filter and Sort hold on every
page, and the pages' published finding keys add up to the server's own counts."""
import base64
import json

import pytest

from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import rota_summary as service
from packages.contracts.schemas import FIX_LIST_PAGE_MAX, FIX_LIST_PAGE_SIZE
from packages.domain.rota_summary import cause_order, rota_summary

SIZES = (51, 100, 500)


def finding(n, **extra):
    """Its own rule, so its own cause; every third is mandatory."""
    return {'code': 'MAX_DUTIES', 'severity': 'warning' if n % 3 else 'error', 'message': 'Too many duties',
            'shift_id': None, 'person_id': f'synthetic-{n % 7}', 'rule_id': f'rule-{n:03}',
            'remediation_type': 'configuration' if n % 4 == 0 else 'schedule',
            'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00', 'detail': None, **extra}


def check(size):
    """`size` causes. Every 10th also covers a colleague (another key); every 25th repeats its own key once."""
    findings = [finding(n) for n in range(size)]
    findings += [finding(n, person_id='synthetic-colleague') for n in range(0, size, 10)]
    findings += [finding(n, end='2026-10-04T13:00:00+02:00') for n in range(0, size, 25)]
    errors = sum(f['severity'] == 'error' for f in findings)
    return {'findings': findings, 'coverage': [], 'valid': False, 'error_count': errors,
            'warning_count': len(findings) - errors, 'evaluated_at': '2026-10-01T08:00:00+00:00'}


@pytest.fixture(scope='module')
def listed():
    """Each size's canonical Fix list, built once; paging never changes it."""
    built = {}

    def of(size):
        if size not in built:
            value = rota_summary(check(size))['fix_list']
            built[size] = {**value, 'workspace_id': 'synthetic-rota',
                           'causes': [{**c, 'new': n % 5 == 0} for n, c in enumerate(value['causes'])]}
        return built[size]
    return of


@pytest.fixture
def rota(h, monkeypatch):
    """A real rota whose current check holds `size` synthetic causes, read through the real route."""
    def make(size, name='Synthetic large rota'):
        workspace = h.workspace(name)
        monkeypatch.setattr(service, 'summary_check', lambda db, w, **_: (
            'synthetic-fingerprint', {**check(size), **service.NO_CHECK_JOB}, [], None))
        return f"/api/workspaces/{workspace['id']}/fix-list"
    return make


def walk(read, limit):
    pages, cursor = [], None
    while True:
        page = read(limit=limit, cursor=cursor)
        pages.append(page)
        at = page['pagination']
        assert at['shown'] == len(page['causes']) <= limit
        assert at['has_more'] is (at['next_cursor'] is not None)
        cursor = at['next_cursor']
        if cursor is None:
            return pages
        assert len(pages) <= at['total'], 'paging never ends'


def ids(pages):
    return [cause['id'] for page in pages for cause in page['causes']]


@pytest.mark.parametrize('size', SIZES)
@pytest.mark.parametrize('limit', [1, 7, FIX_LIST_PAGE_SIZE, FIX_LIST_PAGE_MAX])
def test_every_cause_is_on_exactly_one_page_in_the_canonical_order(listed, size, limit):
    value = listed(size)
    pages = walk(lambda **at: service.fix_list_page(value, **at), limit)
    assert ids(pages) == [c['id'] for c in sorted(value['causes'], key=cause_order)]
    assert len(set(ids(pages))) == size == sum(p['pagination']['shown'] for p in pages)
    # The same cursor read again gives the same page.
    if len(pages) > 1:
        again = service.fix_list_page(value, limit=limit, cursor=pages[0]['pagination']['next_cursor'])
        assert ids([again]) == ids([pages[1]])


@pytest.mark.parametrize('size', SIZES)
def test_the_pages_reconcile_with_the_servers_counts(listed, size):
    value = listed(size)
    pages = walk(lambda **at: service.fix_list_page(value, **at), 40)
    counts = {k: v for k, v in pages[0]['pagination'].items() if k not in ('shown', 'has_more', 'next_cursor')}
    assert all(counts.items() <= page['pagination'].items() for page in pages)  # every page says the same totals
    colleagues, repeats = len(range(0, size, 10)), len(range(0, size, 25))
    rows = [row for page in pages for cause in page['causes'] for row in cause['evidence']]
    assert counts['total'] == size == value['summary']['must'] + value['summary']['could']
    assert counts['raw_finding_count'] == size + colleagues + repeats == len(rows)
    assert counts['unique_finding_key_count'] == size + colleagues == len({row['finding_key'] for row in rows})
    assert counts['merged_finding_count'] == repeats and counts['deduplicated'] is True


@pytest.mark.parametrize('level,remediation_type,sort', [
    ('must', None, 'priority'), ('could', None, 'new'), (None, 'configuration', 'priority'),
    ('must', 'configuration', 'new'), (None, None, 'new')])
def test_filter_and_sort_hold_on_every_page(listed, level, remediation_type, sort):
    value = listed(100)
    asked = {'level': level, 'remediation_type': remediation_type, 'sort': sort}
    pages = walk(lambda **at: service.fix_list_page(value, **asked, **at), 4)
    wanted = [c for c in value['causes'] if level in (None, c['level'])
              and remediation_type in (None, c['remediation_type'])]
    wanted.sort(key=lambda c: (sort == 'new' and not c['new'], *cause_order(c)))
    assert len(pages) > 1 and ids(pages) == [c['id'] for c in wanted]
    for page in pages:
        assert asked.items() <= page['pagination'].items()
        assert page['pagination']['total'] == len(wanted)
        assert page['summary'] == value['summary']  # the gate stays the whole rota's


def test_causes_of_one_finding_each_are_not_called_deduplicated(listed):
    value = listed(51)
    alone = {**value, 'causes': [c for c in value['causes'] if len(c['evidence']) == 1]}
    at = service.fix_list_page(alone, limit=10)['pagination']
    assert (at['deduplicated'], at['merged_finding_count']) == (False, 0)
    assert at['raw_finding_count'] == at['unique_finding_key_count'] == at['total'] == len(alone['causes'])
    nothing = service.fix_list_page({**value, 'causes': []}, limit=10)['pagination']
    assert (nothing['total'], nothing['has_more'], nothing['deduplicated']) == (0, False, False)


def test_a_key_repeated_across_causes_counts_as_deduplicated(listed):
    # As many findings as causes, so only the repeated key says that two findings were merged.
    alone = [c for c in listed(51)['causes'] if len(c['evidence']) == 1][:3]
    causes = [alone[0], {**alone[1], 'evidence': alone[0]['evidence']}, alone[2]]
    at = service.fix_list_page({**listed(51), 'causes': causes})['pagination']
    assert (at['total'], at['raw_finding_count'], at['unique_finding_key_count']) == (3, 3, 2)
    assert (at['merged_finding_count'], at['deduplicated']) == (1, True)


def refused(value, **asked):
    with pytest.raises(Problem) as error:
        service.fix_list_page(value, **asked)
    return error.value.status, error.value.code


def test_a_cursor_works_only_for_the_view_and_list_it_was_cut_from(listed):
    value = listed(51)
    cursor = service.fix_list_page(value, limit=10)['pagination']['next_cursor']
    for other in ({'level': 'must'}, {'remediation_type': 'schedule'}, {'sort': 'new'}, {'group_version_id': 'group'},
                  {'view': 'lean'}, {'include_evidence': False}):
        assert refused(value, limit=10, cursor=cursor, **other) == (422, 'INVALID_CURSOR')
    lean_cursor = service.fix_list_page(value, limit=10, view='lean', include_evidence=False)['pagination']['next_cursor']
    for other in ({'view': 'full', 'include_evidence': False}, {'view': 'lean', 'include_evidence': True},
                  {'view': 'full', 'include_evidence': True}):
        assert refused(value, limit=10, cursor=lean_cursor, **other) == (422, 'INVALID_CURSOR')
    assert refused({**value, 'workspace_id': 'other-rota'}, cursor=cursor) == (422, 'INVALID_CURSOR')
    # A cause gone, added, changed or moved since the first page would skip or repeat one.
    causes = value['causes']
    for changed in (causes[1:], [*causes, {**causes[-1], 'id': 'zz'}], [{**causes[0], 'evidence_hash': 'x'}, *causes[1:]],
                    [{**causes[0], 'checks': 0}, *causes[1:]]):
        assert refused({**value, 'causes': changed}, cursor=cursor) == (409, 'FIX_LIST_CHANGED')


def encoded(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def test_a_corrupt_cursor_is_refused(listed):
    value = listed(51)
    good = service.fix_list_page(value, limit=10)['pagination']['next_cursor']
    view, content, _ = json.loads(base64.urlsafe_b64decode(good))
    for bad in ('', 'x', '%%%', 'é', good[:-6], good + '!', encoded(None), encoded(7), encoded({}), encoded([view]),
                encoded([view, content, 'missing']), encoded([view, content, None]), encoded([[], {}, []])):
        assert refused(value, limit=10, cursor=bad) == (422, 'INVALID_CURSOR'), bad


@pytest.mark.parametrize('size', SIZES)
def test_the_route_pages_lean_rows_without_evidence(h, rota, size):
    path, limit = rota(size), 50 if size < 500 else FIX_LIST_PAGE_MAX

    def read(limit, cursor):
        return h.get('coordinator', f'{path}?view=lean&limit={limit}' + (f'&cursor={cursor}' if cursor else ''))
    pages = walk(read, limit)
    at = pages[0]['pagination']
    assert len(set(ids(pages))) == at['total'] == size
    assert not any('evidence' in cause for page in pages for cause in page['causes'])
    keys = {key for page in pages for cause in page['causes'] for key in cause['canonical_finding_keys']}
    assert len(keys) == at['unique_finding_key_count']


def test_existing_callers_keep_the_whole_list_and_gain_only_its_counts(h, rota):
    path = rota(51)
    lean, full = h.get('coordinator', path + '?view=lean'), h.get('coordinator', path)
    for body in (lean, full):
        at = body['pagination']
        assert (len(body['causes']), at['shown'], at['total'], at['limit']) == (51, 51, 51, None)
        assert at['has_more'] is False and at['next_cursor'] is None
    assert ids([lean]) == ids([full])
    assert not any('canonical_finding_keys' in cause for cause in lean['causes'])
    paged = h.get('coordinator', path + '?limit=50')
    assert paged['causes'] == full['causes'][:50]
    # One cause's evidence is still read on its own.
    detail = h.get('coordinator', f"{path}?view=detail&cause_id={full['causes'][50]['id']}")
    assert detail['cause'] == full['causes'][50]


READS = ('view=lean&include_evidence=false', 'view=lean&include_evidence=true',
         'view=full&include_evidence=false', 'view=full&include_evidence=true')


def test_a_cursor_never_changes_what_a_read_shows(h, rota):
    """A cursor from a read without evidence opens no page with it, nor the other way round."""
    path = rota(51)
    cursors = {read: h.get('coordinator', f'{path}?{read}&limit=50')['pagination']['next_cursor'] for read in READS}
    for made_by, cursor in cursors.items():
        for read in READS:
            reply = h.get('coordinator', f'{path}?{read}&limit=50&cursor={cursor}', status=200 if read == made_by else 422)
            if read == made_by:
                assert len(reply['causes']) == 1
            else:
                assert reply['error']['code'] == 'INVALID_CURSOR', (made_by, read)


def test_the_route_refuses_bad_page_requests(h, rota):
    path = rota(51)
    for query in ('limit=0', f'limit={FIX_LIST_PAGE_MAX + 1}', 'limit=ten', 'cursor=' + 'x' * 301, 'cursor=%25%25',
                  'level=urgent', 'remediation_type=other', 'sort=random'):
        assert h.client('coordinator').get(f'{path}?{query}').status_code == 422, query
    cause = h.get('coordinator', path)['causes'][0]['id']
    refusal = h.get('coordinator', f'{path}?view=detail&cause_id={cause}&limit=5', status=422)
    assert refusal['error']['code'] == 'CAUSE_NOT_PAGED'


def test_each_page_and_filter_has_its_own_etag(h, rota):
    path, client = rota(51), h.client('coordinator')
    first = client.get(path + '?view=lean&limit=10')
    cursor = first.json()['pagination']['next_cursor']
    headers = {'If-None-Match': first.headers['etag']}
    assert client.get(path + '?view=lean&limit=10', headers=headers).status_code == 304
    for query in (f'limit=10&cursor={cursor}', 'limit=11', 'limit=10&level=must', 'limit=10&sort=new',
                  'limit=10&remediation_type=schedule'):
        assert client.get(f'{path}?view=lean&{query}', headers=headers).status_code == 200, query


def test_pages_stay_inside_the_organisation_and_its_reviewing_roles(h, rota):
    from apps.api.auth import PASSWORDS
    from .conftest import TEST_PASSWORD
    from .test_organisation_isolation import second_organisation

    with transaction(h.app.state.engine, write=True) as db:
        h.seed['identities'].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))['identities'])
    path = rota(51)
    first = h.get('coordinator', path + '?view=lean&limit=10')
    cursor = first['pagination']['next_cursor']
    for query in ('', '?view=lean&limit=10', f'?view=lean&limit=10&cursor={cursor}', '?view=lean&level=must&sort=new'):
        for role in ('b_coordinator', 'b_admin', 'b_auditor'):
            reply = h.client(role).get(path + query)
            assert reply.status_code in (403, 404), (role, query)
            assert first['causes'][0]['id'] not in reply.text and 'synthetic-' not in reply.text
        assert h.client('staff').get(path + query).status_code == 403
        assert h.client('auditor').get(path + query).status_code == 200
    # A cursor names its rota: it opens nothing on another one, even in the same department.
    other = rota(51, 'Another synthetic rota')
    refusal = h.get('coordinator', f'{other}?view=lean&limit=10&cursor={cursor}', status=422)
    assert refusal['error']['code'] == 'INVALID_CURSOR'
