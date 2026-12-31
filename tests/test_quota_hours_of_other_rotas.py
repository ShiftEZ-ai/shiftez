"""A limit on hours in a month, reached partly by the rotas before and after: the scheduler counts their hours once."""
import pytest

from packages.domain.cp_sat import generate
from tests.rota_strategies import participant, policy, snapshot, uid


def month(published, open_days, hours, metric='scheduled_hours'):
    """One person, day duties of 8 h: `published` days belong to other rotas, `open_days` wait to be filled."""
    days = sorted([*published, *open_days])
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 1, 'duties': [[day, 'day'] for day in days],
                     'rules': [], 'leave': [], 'cover': {'day': [0, None]}, 'placed': []})
    data['workspace']['ends_on'] = '2027-06-24'
    data['quota_context'] = {'complete': True, 'start': '2027-06-01T00:00:00+00:00', 'end': '2027-07-01T00:00:00+00:00', 'publications': []}
    data['policies'] = [policy('hours', {'kind': 'block_quota', 'starts_on': '2027-06-01', 'ends_on': '2027-07-01', 'metric': metric,
                                         'window_alignment': 'calendar_month', 'comparison': 'maximum', 'amount': hours})]
    for day, shift in zip(days, data['shifts'], strict=True):
        shift['type_snapshot']['definition']['requirements'][0]['target'] = 1
        if day in published:
            data['focus_ids'].remove(shift['id'])
            shift['workspace_id'] = uid('other-rota')
            shift['participants'] = [participant(shift['id'], uid('p0'), shift['start'], shift['end'])]
    for kind in data['types'].values():
        kind['definition']['requirements'][0]['target'] = 1
    return data


@pytest.mark.parametrize('metric', ['scheduled_hours', 'reserved_hours'])
@pytest.mark.parametrize('hours, added', [(40, 0), (48, 1), (56, 2), (80, 5)])
def test_published_hours_of_the_month_count_once(metric, hours, added):
    # 40 h are published (four days before this rota, one after), and five open duties would make it 80 h.
    result = generate(month([-6, -5, -4, -3, 11], [0, 2, 4, 6, 8], hours, metric), 6, deterministic=True)
    assert result['status'] != 'translation_error', result['message']
    assert len(result['additions']) == added
    assert not [f for f in result['validation']['findings'] if f['severity'] == 'error']
