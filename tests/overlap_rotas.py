"""Small drawn rotas where people on leave are kept, with a typed reason, on duties at the same time.

`counted` says independently of the product who covers which hour: a person who is not away, or one whose typed reason
stands because no other duty of theirs overlaps this one.
"""
import copy
from datetime import timedelta
from random import Random

from packages.domain.time import aware
from tests.rota_strategies import CLINIC, participant, policy, snapshot, uid

REASON = 'Synthetic reviewed reason'
AWAY = 'approved_leave', 'recorded_leave', 'protected_time'
HOUR = timedelta(hours=1)


def shared(minimum):
    return policy('shared', {'kind': 'minimum_cover', 'minimum': minimum, 'aggregation': 'service_group'},
                  {'service_ids': [CLINIC]})


def book(duty, pid, reason, fixed=True):
    duty['participants'].append({**participant(duty['id'], pid, duty['start'], duty['end']), 'fixed': fixed,
                                 'override_reason': reason})


def drawn(seed, *, spare=8):
    """One rota: 3 or 4 duties on one day, p0 and p1 booked on up to three of them, and `spare` people with no duty.
    Eight can always close every gap: at most four duties run at once, each short of two."""
    rng = Random(seed)
    duties = rng.choice([3, 3, 4])
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2 + spare, 'duties': [[0, 'day']] * duties, 'rules': [],
                     'leave': [], 'cover': {'day': [rng.randint(0, 1), 6]}, 'placed': []})
    day = aware('2027-06-14T00:00:00+00:00')
    shape = rng.choice(['same', 'partly', 'mixed'])
    for n, duty in enumerate(data['shifts']):
        start, length = {'same': (8, 8), 'partly': (6 + 4 * n, 6), 'mixed': (rng.randint(5, 15), rng.randint(3, 8))}[shape]
        duty['start'], duty['end'] = ((day + HOUR * at).isoformat() for at in (start, start + length))
    for pid in (uid('p0'), uid('p1')):
        for n in range(rng.choice([0, 1, 1, 1, 2])):
            start = rng.choice([0, 0, rng.randint(5, 14)])
            end = 24 if not start else start + rng.randint(2, 9)
            data['availability'].append({'id': uid(f'leave-{pid}-{n}'), 'person_id': pid, 'kind': rng.choice(AWAY),
                                         'start': (day + HOUR * start).isoformat(), 'end': (day + HOUR * end).isoformat()})
    for pid, places in ((uid('p0'), rng.choice([2, 2, 3])), (uid('p1'), rng.choice([0, 1, 2]))):
        for duty in rng.sample(data['shifts'], places):
            book(duty, pid, rng.choice([REASON, REASON, REASON, None]))
    data['policies'] = [shared(rng.choice([1, 1, 2]))]
    data['generation_options'] = {'mode': 'fill_gaps'}
    return data


def hours(start, end):
    start, end = aware(start), aware(end)
    return [start + HOUR * n for n in range(int((end - start) / HOUR))]


def crosses(a, b):
    return aware(a['start']) < aware(b['end']) and aware(b['start']) < aware(a['end'])


def counted(data):
    """{(duty, hour): people who count}, worked out one hour at a time."""
    result = {}
    for duty in data['shifts']:
        for hour in hours(duty['start'], duty['end']):
            slot = {'start': hour.isoformat(), 'end': (hour + HOUR).isoformat()}
            result[duty['id'], hour] = {
                p['person_id'] for p in duty['participants']
                if not any(row['person_id'] == p['person_id'] and crosses(row, slot) for row in data['availability'])
                or p.get('override_reason') and not any(
                    other['id'] != duty['id'] and crosses(p, theirs) for other in data['shifts']
                    for theirs in other['participants'] if theirs['person_id'] == p['person_id'])}
    return result


def shared_counts(data):
    """{hour: how many distinct people count on the duties running then}."""
    pools = {}
    for (_, hour), people in counted(data).items():
        pools.setdefault(hour, set()).update(people)
    return {hour: len(people) for hour, people in pools.items()}


def short(data):
    """The hours below the shared minimum, and the (duty, hour) pairs below that duty's own minimum."""
    minimum = data['policies'][0]['definition']['rule']['minimum']
    own = {s['id']: s['type_snapshot']['definition']['requirements'][0]['minimum'] for s in data['shifts']}
    return ({hour: n for hour, n in shared_counts(data).items() if n < minimum},
            {key: len(people) for key, people in counted(data).items() if len(people) < own[key[0]]})


def reported(findings):
    """`short`, as the check's findings say it."""
    pooled, own = {}, {}
    for f in findings:
        for hour in hours(f['start'], f['end']) if f['code'] in {'SCOPED_COVERAGE_GAP', 'COVERAGE_GAP'} else ():
            if f['code'] == 'COVERAGE_GAP':
                own[f['shift_id'], hour] = f['detail']['available']
            else:
                pooled[hour] = f['detail']['available']
    return pooled, own


def drawn_edit(data, seed):
    """The rota after one duty's bookings of p0 or p1 change. No other duty changes."""
    rng, data = Random(f'edit {seed}'), copy.deepcopy(data)
    duty, pid = rng.choice(data['shifts']), rng.choice([uid('p0'), uid('p0'), uid('p1')])
    held = [p for p in duty['participants'] if p['person_id'] == pid]
    duty['participants'] = [p for p in duty['participants'] if p['person_id'] != pid]
    if not held:
        book(duty, pid, rng.choice([REASON, None]))
    elif rng.random() < .25:
        book(duty, pid, None if held[0]['override_reason'] else REASON)
    return data, duty['id'], pid
