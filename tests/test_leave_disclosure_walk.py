"""Leave is cleaned on every object of an answer, whatever plain values lie between."""
from apps.api.services import leave_disclosure


def test_leave_is_cleaned_at_any_depth_and_never_in_opaque_fields():
    leave = {'type': 'Annual leave', 'starts_on': '2026-10-01', 'ends_on': '2026-10-02', 'note': 'private'}
    def body():
        return {'findings': [[{'code': 'UNAVAILABLE', 'leave': dict(leave), 'detail': {'leave': dict(leave), 'n': 1}}], 'text'],
                'score': {'code': 'UNAVAILABLE', 'leave': dict(leave)}, 'other': {'leave': dict(leave)}}
    shown = {key: value for key, value in leave.items() if key != 'note'}
    cleaned = leave_disclosure.sanitize_leave_details(body(), 'type', True, opaque_fields=('score',))
    assert cleaned == {'findings': [[{'code': 'UNAVAILABLE', 'leave': shown, 'detail': {'leave': shown, 'n': 1}}], 'text'],
                       'score': {'code': 'UNAVAILABLE', 'leave': leave}, 'other': {'leave': leave}}
    hidden = leave_disclosure.sanitize_leave_details(body(), 'none', False)
    assert 'leave' not in hidden['findings'][0][0] and 'leave' not in hidden['findings'][0][0]['detail'] and 'leave' not in hidden['score']
