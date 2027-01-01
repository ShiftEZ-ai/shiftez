"""Home from the server's real answers, drawn by the compiled client in Node: the reader's own swap and give-away under My
requests, and a month whose draft has no sessions yet."""
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from packages.domain.time import now as clock_now
from tests.governance_support import identity

from .test_client_home_rota_strip import render_home
from .test_open_swaps import audience_ready


def local_today():
    return clock_now().astimezone(ZoneInfo('Etc/GMT-2')).date()


def month_start(day, n=0):
    k = day.year * 12 + day.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


def _offer(h, **fields):
    """The first person's published duty offered; the second person signs in as staff_two. Both names."""
    colleague = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague)
    start = local_today() + timedelta(days=5)
    w = h.workspace('Home swap rota', start.isoformat(), (start + timedelta(days=7)).isoformat())
    for person, day in ((h.seed['people'][0], start), (colleague, start + timedelta(days=1))):
        w = h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person])['workspace']
    publication = h.publish(w)['publication_id']
    duty = h.get('staff', '/api/swaps/options')['assignments'][0]
    h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': duty['assignment_id'],
              'expires_at': (clock_now() + timedelta(days=1)).isoformat(), 'reason': 'Home wording check', **fields})
    names = {p['id']: p['display_name'] for p in h.get('admin', '/api/catalogues')['people']}
    return names[h.seed['people'][0]], names[colleague]


def _my_requests(h, client_modules, role):
    me = h.get(role, '/api/me')
    return render_home(client_modules, roles=me['roles'], rotas=[], person_id=me['person_id'], today=local_today().isoformat(),
                       my_requests=h.get(role, '/api/home')['my_requests'])['requests']


def test_a_swap_offer_waits_for_your_reply_or_for_the_colleague_named(h, client_modules):
    proposer, colleague = _offer(h, recipient_person_id=h.seed['people'][1])
    received, = _my_requests(h, client_modules, 'staff_two')
    sent, = _my_requests(h, client_modules, 'staff')
    assert received['badge'] == 'Waiting for your reply' and received['text'].startswith(f'Swap with {proposer}')
    assert sent['badge'] == f'Waiting for {colleague}' and sent['text'].startswith(f'Swap with {colleague}')


def test_an_open_give_away_is_named_as_requests_names_it(h, client_modules):
    """Issue 3245: never '<name> and null'."""
    _offer(h, kind='give')
    audience_ready(h)
    for role in ('staff_two', 'staff'):
        row, = _my_requests(h, client_modules, role)
        assert row['text'].startswith('Open give-away') and row['badge'] == 'Waiting for a colleague', role
        assert 'null' not in row['text'], role


def test_a_month_with_an_empty_draft_reports_no_staffing(h, client_modules):
    """An empty draft has no staffing progress or missing minimum to report, even when its check is current."""
    today = local_today()
    start, after = month_start(today, 1), month_start(today, 2)
    draft = h.workspace('Empty next-month draft', start.isoformat(), after.isoformat())
    h.workspace('Last month draft', month_start(today, -1).isoformat(), month_start(today).isoformat())
    rotas = h.get('coordinator', f'/api/home/rotas?start={month_start(today, -1)}&end={month_start(today, 3)}')['workspaces']
    health = next(row['health'] for row in rotas if row['id'] == draft['id'])
    assert health['fresh'] and health['summary']['session_count'] == 0
    home = render_home(client_modules, roles=h.get('coordinator', '/api/me')['roles'], rotas=rotas, today=today.isoformat())
    months = home['rota']['months']
    assert [m['month'] for m in months] == [month_start(today, k).isoformat()[:7] for k in range(-1, 3)]
    assert months[2]['stateText'] == 'Draft · Empty next-month draft'
    said = ' '.join([home['footer'], *(m['fullText'] for m in months)])
    # The footer says nothing of either draft: not next month's, not last month's.
    assert 'no staffing minimum set' not in said and '100%' not in said and 'draft' not in home['footer']
