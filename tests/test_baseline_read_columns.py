"""Baseline and input reads leave out the large columns they never use."""
from sqlalchemy import event

READS = ('/baseline', '/baseline/dependencies', '/baseline/refresh-preview', '/inputs', '/closure-proposal')


def test_baseline_and_input_reads_leave_out_the_saved_check(h):
    draft = h.shift(h.workspace('Synthetic read bounds'))['workspace']
    statements = []

    def seen(_connection, _cursor, statement, *_):
        statements.append(statement.lower())
    event.listen(h.app.state.engine, 'before_cursor_execute', seen)
    try:
        for path in READS:
            statements.clear()
            h.get('coordinator', f"/api/workspaces/{draft['id']}{path}")
            assert statements and not any('workspaces.validation' in statement for statement in statements), path
            if path in ('/baseline', '/baseline/dependencies'):
                assert not any('workspace_baselines.canonical_payload' in statement for statement in statements), path
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', seen)
