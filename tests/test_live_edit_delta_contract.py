"""Bounded, privacy-safe live edit descriptors for the commit-to-cell fast path."""

from apps.api import live


def result(*, base=4, revision=5, shifts=(), removed=(), assignments=(), findings=(), coverage=(), **workspace):
    return {
        'delta': {
            'base_revision': base,
            'revision': revision,
            'stale': False,
            'shifts': list(shifts),
            'removed_shift_ids': list(removed),
            'assignments': list(assignments),
            'removed_assignment_ids': [],
            'findings': {'shift_ids': list(findings), 'items': []},
            'coverage': {'shift_ids': list(coverage), 'items': []},
        },
        'workspace': {'id': 'rota', 'revision': revision, 'content_revision': revision, **workspace},
        'validation': {}, 'health': {}, 'fix_list_delta': {},
    }


def test_descriptor_names_changed_cells_without_private_rows():
    value = live._edited_sessions(result(shifts=[{'id': '00000000-0000-0000-0000-000000000002'}], removed=['00000000-0000-0000-0000-000000000001'], assignments=[{'shift_id': '00000000-0000-0000-0000-000000000003'}],
                                         findings=['00000000-0000-0000-0000-000000000004'], coverage=['00000000-0000-0000-0000-000000000005']))
    assert value == {'base_revision': 4, 'revision': 5, 'shift_ids': ['00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000004', '00000000-0000-0000-0000-000000000005']}


def test_descriptor_fails_closed_for_unbounded_or_unusable_edits():
    many = result(shifts=[{'id': f's{i}'} for i in range(51)])
    assert live._edited_sessions(many) is None
    assert live._edited_sessions(result(removed=['00000000-0000-0000-0000-000000000001'], base_publication_id='published')) is None
    assert live._edited_sessions(result(delta={'base_revision': 4, 'revision': 5, 'stale': False,
        'shifts': [], 'removed_shift_ids': [], 'assignments': [], 'removed_assignment_ids': [],
        'findings': None, 'coverage': {}})) is None


def test_consecutive_descriptors_join_only_when_revision_chain_is_contiguous():
    first = {'scope': 'workspace', 'id': 'rota', 'edit': {'base_revision': 4, 'revision': 5, 'shift_ids': ['00000000-0000-0000-0000-000000000001']}}
    second = {'scope': 'workspace', 'id': 'rota', 'edit': {'base_revision': 5, 'revision': 6, 'shift_ids': ['00000000-0000-0000-0000-000000000002']}}
    assert live._joined(first, second)['edit'] == {'base_revision': 4, 'revision': 6, 'shift_ids': ['00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000002']}
    gap = {'scope': 'workspace', 'id': 'rota', 'edit': {'base_revision': 7, 'revision': 8, 'shift_ids': ['00000000-0000-0000-0000-000000000003']}}
    assert live._joined(first, gap) == gap


def test_reader_filter_keeps_descriptor_only_for_shared_rota():
    change = {'scope': 'workspace', 'id': 'rota', 'edit': {'base_revision': 4, 'revision': 5, 'shift_ids': ['00000000-0000-0000-0000-000000000001']}, 'shared': True,
              'writer_id': 'owner', 'command': 'key'}
    assert live.changes_for_reader([change], 'other') == [{
        'scope': 'workspace', 'id': 'rota', 'edit': {'base_revision': 4, 'revision': 5, 'shift_ids': ['00000000-0000-0000-0000-000000000001']}}]
    private = {**change, 'shared': False}
    assert live.changes_for_reader([private], 'other') == [{'scope': 'workspace', 'id': 'rota'}]
