"""A page that asks for a check of a rota already checked gets that answer, and nobody else hears of it (issue 4482)."""
from apps.api import live


def test_a_check_of_a_checked_rota_is_announced_to_nobody(h, monkeypatch):
    w = h.lifecycle(h.workspace(), 'validate')['workspace']
    told, signal = [], live.signal
    monkeypatch.setattr(live, 'signal', lambda db, department, **change: (told.append(change['scope']), signal(db, department, **change)))

    def ask(revision, automatic):
        return h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation', 'automatic': automatic}, revision=revision)
    reply = ask(w['revision'], True)
    assert (reply['job'], reply['validation_current'], told) == (None, True, [])
    assert ask(w['revision'], False)['job']['status'] == 'queued'  # a person's own Check again always runs
    assert 'jobs' in told
