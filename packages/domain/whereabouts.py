"""The one-line day precedence and period area selection, shared by all timeline consumers."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from heapq import heappop, heappush
from itertools import pairwise
import re

DAY = timedelta(days=1)


def short_label(name, explicit='', *, academic=False):
    if explicit and explicit.strip():
        return explicit.strip()
    words = re.findall(r'\w+', name, flags=re.UNICODE)
    if not words:
        return name
    if len(words) > 1 and not academic:
        return ''.join(word[0].upper() for word in words)
    # One word stays whole up to 8 letters (Annual, Business); academic words keep their 4-letter form (Acad).
    return words[0] if len(words[0]) <= (5 if academic else 8) else words[0][:4]


def short_code(name, explicit=''):
    """`short_label` for a bar as narrow as a month: at most a stored short code's 6 characters. A longer stored short
    name is no code, so the name gives one: its initials, or one word's 4-letter form."""
    explicit = explicit.strip() if explicit else ''
    return short_label(name, explicit if len(explicit) <= 6 else '', academic=len(re.findall(r'\w+', name)) < 2)[:6]


def period(day, bucket):
    if bucket == 'day':
        return day
    if bucket == 'week':
        return day - timedelta(days=day.weekday())
    return day.replace(day=1)


def roster_periods(start, end, bucket, roster):
    """Select each visible period's source and rota once for the whole page."""
    keys, starts = {}, {}
    day = start
    while day < end:
        first = day
        key = period(day, bucket)
        states = Counter()
        rotas = defaultdict(Counter)
        while day < end and period(day, bucket) == key:
            keys[day] = key
            source, rota = roster.get(day, ('usual', None))
            states[source] += 1
            rotas[source][rota] += 1
            day += DAY
        # A strict published majority; draft wins a tie. Usual only fills rota-free months.
        source = ('published' if states['published'] * 2 > sum(states.values()) else
                  'draft' if states['draft'] else 'usual' if states['usual'] else 'published')
        rota = rotas[source].most_common(1)[0][0] if rotas[source] else None
        starts[first] = (key, source, rota)
    return keys, starts


def _intervals(start, end, starts, spans):
    """The winner can change only at a period boundary or a clipped span edge."""
    order = {'outside': 0, 'leave': 1, 'academic': 2, 'protected': 3, 'away': 4, 'home': 5}
    edges = set(starts)
    edges.add(end)
    entering = defaultdict(list)
    for index, span in enumerate(spans):
        first, last = max(start, span['starts_on']), min(end, span['ends_on'])
        if first < last and span['kind'] != 'work':
            edges.update((first, last))
            # Preserve input order even for repeated spans of the same fact.
            entering[first].append((order[span['kind']], span['id'], index, span))
    active = []
    for first, last in pairwise(sorted(edges)):
        for entry in entering.get(first, ()):
            heappush(active, entry)
        while active and active[0][-1]['ends_on'] <= first:
            heappop(active)
        yield first, last, active[0][-1] if active else None


def _period_work(counts, duties, areas, area_share, max_areas, source, rota):
    ranked = sorted(counts, key=lambda identifier: (-counts[identifier], identifier))
    top = [identifier for identifier in ranked if counts[identifier] * 100 >= duties * area_share][:max_areas]
    # Choose by share, then display in department order even when the leading area changes.
    top = sorted(top or ranked[:1], key=lambda identifier: (
        areas[identifier]['short_name'].casefold(), areas[identifier]['label'].casefold(), identifier))
    chosen = [areas[identifier] for identifier in top]
    return {'kind': 'work', 'label': ' · '.join(a['label'] for a in chosen),
            'short_label': ' · '.join(a['short_name'] for a in chosen), 'areas': chosen,
            'source': source, 'rota': rota}


def _add_clinics(segments, work, clinics, end):
    """Count each work day only in its visible stretch, skipping masked and out-of-window days."""
    days = iter(sorted(work))
    day = next(days, end)
    for segment in segments:
        if segment['kind'] != 'work':
            continue
        counts = {}
        while day < segment['ends_on']:
            if day >= segment['starts_on']:
                for identifier, count in work[day]['clinics'].items():
                    counts[identifier] = counts.get(identifier, 0) + count
            day = next(days, end)
        segment['clinics'] = [{'id': identifier, 'label': clinics[identifier]['label'], 'count': count}
                              for identifier, count in sorted(counts.items())]


def project(start, end, bucket, work, spans, areas, clinics, roster, *, show_work=True, area_share=25, max_areas=2,
            periods=None):
    """Work fills open days of its period. Precedence masks days without moving counts to other days.

    Identity excludes counts and the rota: one stretch spans the rotas it crosses; `rotas` names them in order and
    `rota` stays the first (rota names may themselves contain " · ", so they are never joined into one string).
    """
    keys, starts = periods if periods is not None else roster_periods(start, end, bucket, roster)
    buckets = defaultdict(dict)
    duties = defaultdict(int)
    totals = {}
    for day, row in work.items():
        # A running duty can start before the window but still contribute to its first period.
        key = keys.get(day) or period(day, bucket)
        counts = buckets[key]
        for identifier, count in row['areas'].items():
            counts[identifier] = counts.get(identifier, 0) + count
            totals[identifier] = totals.get(identifier, 0) + count
        duties[key] += row['duties'] if 'duties' in row else sum(row['areas'].values())

    result = []
    previous_identity = None
    for day, stop, span in _intervals(start, end, starts, spans):
        if day in starts:
            key, source, rota = starts[day]
            work_row = None
            if show_work and buckets.get(key):
                work_row = _period_work(buckets[key], duties[key], areas, area_share, max_areas, source, rota)
        if work_row and (span is None or span['kind'] == 'home'):
            row = work_row
        elif span is not None:
            row = {k: v for k, v in span.items() if k not in {'starts_on', 'ends_on'}}
            row.setdefault('source', source)
            row.setdefault('rota', rota)
        else:
            previous_identity = None
            continue
        identity = {k: v for k, v in row.items() if k not in {'id', 'rota'}}
        if previous_identity == identity:
            segment = result[-1]
            segment['ends_on'] = stop
            if row['rota'] and row['rota'] not in segment['rotas']:
                segment['rotas'].append(row['rota'])
        else:
            result.append({**row, 'id': f"{row['kind']}:{day.isoformat()}", 'starts_on': day, 'ends_on': stop,
                           'clinics': [], 'rotas': [row['rota']] if row['rota'] else []})
        previous_identity = identity
    _add_clinics(result, work, clinics, end)
    window = [{k: areas[identifier][k] for k in ('id', 'label', 'short_name')} | {'count': count}
              for identifier, count in sorted(totals.items(), key=lambda item: (-item[1], item[0]))]
    return {'segments': result, 'areas': window}
