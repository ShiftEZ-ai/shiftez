"""One short form of a service and a place: the server finishes it (whereabouts.short_label) for the catalogue a draft is drawn from
and for the published sessions, so no screen or export makes up its own."""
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
