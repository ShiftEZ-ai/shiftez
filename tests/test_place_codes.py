"""One short form of a service and a place: the server finishes it (whereabouts.short_label) for the catalogue a draft is drawn from
and for the published sessions, so no screen or export makes up its own."""
import pytest

from packages.contracts.schemas import CATALOGUE_SCHEMAS
from packages.domain.whereabouts import short_label


def test_the_catalogue_and_the_published_sessions_send_the_same_finished_code(h):
    seen = h.get('coordinator', '/api/catalogues')
    for kind in ('services', 'locations'):
        assert seen[kind] and all(row['code'] == short_label(row['name'], row['short_code']) for row in seen[kind])
    workspace = h.shift(h.workspace(), '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00')['workspace']
    h.publish(h.lifecycle(workspace, 'validate')['workspace'])
    by_id = {kind: {row['id']: row for row in seen[kind]} for kind in ('services', 'locations')}
    for role in ('coordinator', 'staff'):
        window = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
        for kind in ('services', 'locations'):
            assert window[kind], (role, kind)
            for i, row in window[kind].items():
                assert row == {'id': i, 'name': by_id[kind][i]['name'], 'code': by_id[kind][i]['code']}


@pytest.mark.parametrize('kind', ['services', 'locations'])
def test_every_save_answers_with_the_code_the_list_carries(h, kind):
    """The lists in memory take a save's answer as it is, so a rename must not leave the old short form in the next export."""
    def listed(i):
        return next(row for row in h.get('admin', '/api/catalogues')[kind] if row['id'] == i)
    first = listed(h.seed[kind][0])
    made = h.configure(kind, {**{k: first[k] for k in ('location_type_id',) if k in first}, 'name': 'Fictional North Clinic',
                              'starts_on': '2026-01-01'})['record']
    assert made['code'] == 'FNC' and listed(made['id']) == made

    def change(row, **fields):
        reply = h.command('admin', 'catalogue.bulk_update', {'catalogue': kind, 'items': [{'id': row['id'], 'revision': row['revision']}],
                                                             'set': fields, 'reason': 'Inline edit'})
        assert listed(row['id']) == reply['records'][0]
        return reply['records'][0], reply['undo']
    renamed, undo = change(made, name='Fictional South Annexe')
    assert renamed['code'] == 'FSA'
    h.command('admin', undo['kind'], undo['payload'])
    assert listed(made['id'])['code'] == 'FNC'
    coded, _ = change(listed(made['id']), short_code='ZX9')
    assert coded['code'] == 'ZX9'
    # The form sends its own fields; the finished code is never one of them.
    assert 'code' not in CATALOGUE_SCHEMAS[kind].model_fields
