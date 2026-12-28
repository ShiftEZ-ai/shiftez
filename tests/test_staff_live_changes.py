"""Staff keep up with what concerns them, and an edited draft leaves their Home alone.

A live change names scopes; a page reads again only for the scopes it shows (app.ts `paths`, `liveNeeds`). Home follows
`workspace` only for who reads drafts or the audit log, so whatever a staff Home shows must be announced by another scope.
Here the server's own changes go through the compiled client's own decision: each event that staff must see reads the
pages it changed, and no command announced as `workspace` alone changes a Home that does not follow it."""
from contextlib import contextmanager
import json
import re

import pytest

from apps.api import live
from apps.api.auth import effective_roles
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_command_cases import CASES
from .api_command_sweep import request_body, wire
from .api_refusal_sweep import headers, prepared  # noqa: F401
from .command_freshness import worlds  # noqa: F401
from .governance_support import identity, transition
from .outbox_support import dispatch_batch_after_undo
from .test_client_app_fragments import cut, node

# What Home follows for everyone; `workspace` is the one scope that asks for a permission (test_who_follows_an_edited_draft).
HOME = {'publication', 'rules', 'catalogue', 'requests', 'swaps', 'availability', 'access', 'inbox', 'settings'}
DRAFT_READERS = {*s.PERMISSIONS['planning.read'], *s.PERMISSIONS['audit.read']}
DAYS = 'start=2026-10-03&end=2026-10-17'
# What each page of a member of staff reads (home.ts homePage, with the list of its Calendar file window; agenda.ts upcoming; the
# Schedule, Requests and Inbox lists).
PAGES = {
    'home': ('/api/home', f'/api/calendar?{DAYS}&person_id={{person}}', '/api/content?page_size=4', '/api/publications'),
    'schedule': (f'/api/schedule/sessions?{DAYS}',),
    'requests': ('/api/requests/all?limit=50',),
    'inbox': ('/api/notifications',),
}
# Counters that the pulse itself carries, and clocks: no news on a page.
COUNTERS = {'as_of', 'input_revision', 'availability_revision', 'current_input_revision', 'current_availability_revision'}


def news(value):
    if isinstance(value, dict):
        return {key: news(item) for key, item in value.items() if key not in COUNTERS}
    return [news(item) for item in value] if isinstance(value, list) else value


def reads_again(client_modules, questions):
    """For each (roles, page, changes): whether the compiled client reads that page again."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = [cut(source, pattern) for pattern in (
        r'\n(const SECTION_PERMISSION = \{.*?\};)\n', r'\n(const paths = withoutPrototype\(\{.*?\n\}\);)\n',
        r'\n(const permits = [^\n]*;)\n', r'\n(function liveNeeds\(c\) \{.*?\n\})\n',
        r'\n(const heardRotas = [^\n]*;)\n', r'\n(const newRota = [^\n]*;)\n')]
    module = {name: json.dumps((client_modules / f'{name}.js').as_uri()) for name in ('generated', 'terms')}
    return node(f"""
globalThis.window=globalThis;globalThis.addEventListener=()=>{{}};
const {{CAPABILITIES}}=await import({module['generated']});
const withoutPrototype=map=>Object.setPrototypeOf(map,null),TERMS={{inbox:'Inbox'}};
const CAPABILITY=new Proxy({{}},{{get:(_,name)=>({json.dumps(capabilities(client_modules))})[name]}});
const hasAccess=(roles,key)=>Object.hasOwn(CAPABILITIES,key)?roles.some(r=>CAPABILITIES[key].includes(r)):roles.includes(key);
let me,view,routeParts=[],workspaceId='',compareId='',publicationId='',sourcePublication='',rotaRows=[];
const schedSubPage=()=>false;
""" + '\n'.join(parts) + f"""
console.log(JSON.stringify({json.dumps(questions)}.map(([roles,page,changes])=>{{me={{roles}};view=page;return changes.some(liveNeeds);}})));
""")


def capabilities(client_modules):
    """CAPABILITY as compiled (dom.js): its names for the keys the page table uses."""
    found = re.search(r'export const CAPABILITY = (?:Object\.freeze\()?\{(.*?)\}', (client_modules / 'dom.js').read_text(encoding='utf-8'), re.S)
    return dict(re.findall(r"(\w+): '([^']+)'", found[1]))


@pytest.fixture
def heard(monkeypatch):
    """Every change the server announces to a whole department, with its writer, as it would go out."""
    changes, announce = [], live.signal

    def signal(db, topic, **change):
        announce(db, topic, **change)
        if ':' not in str(topic):  # a job's own topic reaches planners only
            changes.append({key: value for key, value in change.items() if key in ('scope', 'id', 'command', 'writer_id')})
    monkeypatch.setattr(live, 'signal', signal)
    return changes


def test_who_follows_an_edited_draft(client_modules):
    edit, issued = [{'scope': 'workspace', 'id': 'draft'}], [{'scope': 'publication', 'id': None}]
    roles = {role: sorted(effective_roles({role})) for role in sorted(s.ROLE_NAMES)}  # as /api/me sends them: an administrator plans too
    followed = dict(zip(roles, reads_again(client_modules, [(held, 'home', edit) for held in roles.values()])))
    assert followed == {role: not DRAFT_READERS.isdisjoint(held) for role, held in roles.items()}
    assert {role for role, follows in followed.items() if not follows} == {*HOMES, *NO_HOME}  # those the command sweep below compares
    assert reads_again(client_modules, [(['staff', 'approver'], 'home', edit)]) == [True]  # one of two roles is enough
    assert all(reads_again(client_modules, [(held, 'home', issued) for held in roles.values()]))
    assert all(reads_again(client_modules, [(['staff'], 'home', [{'scope': scope, 'id': None}]) for scope in sorted(HOME)]))


@pytest.mark.parametrize('kind', ['workspace.archive', 'workspace.restore'])
@pytest.mark.parametrize('status, issued', [('draft', False), ('submitted', False), ('approved', False),
                                            ('published', True), ('superseded', True), (None, True)])
def test_archive_and_restore_are_announced_to_staff_only_for_an_issued_rota(kind, status, issued):
    """A state the reply does not name counts as issued: one read too many, never a duty that stays on the page."""
    reply = {'workspace': {'id': 'rota', **({'status': status} if status else {})}}
    scopes = {change['scope'] for change in live.command_changes(kind, {}, reply)}
    assert scopes == ({'workspace', 'publication', 'swaps', 'requests', 'availability'} if issued else {'workspace'})


class Watch:
    """The pages of one member of staff, open while others work: what an event changed on them, and what announced it."""

    def __init__(self, h, heard, who, person):
        self.h, self.heard, self.who, self.person, self.events = h, heard, who, person, []

    def answers(self):
        return {page: [news(self.h.get(self.who, path.format(person=self.person))) for path in paths]
                for page, paths in PAGES.items()}

    @contextmanager
    def learns(self, event, *pages):
        before = self.answers()
        self.heard.clear()
        yield
        changes = live.changes_for_reader(self.heard, self.h.seed['identities'][self.who])
        after = self.answers()
        changed = [page for page in PAGES if before[page] != after[page]]
        assert set(pages) <= set(changed), (event, changed)  # else this event proves nothing for that page
        self.events.append((event, changed, changes))

    def check(self, client_modules):
        asked = [(event, page, changes) for event, changed, changes in self.events for page in changed]
        answers = reads_again(client_modules, [(['staff'], page, changes) for _, page, changes in asked])
        missed = [(event, page, changes) for (event, page, changes), read in zip(asked, answers) if not read]
        assert not missed, missed


def test_staff_learn_of_every_change_to_an_issued_rota(h, heard, client_modules):
    person, other = h.seed['people'][0], h.seed['people'][2]
    watch = Watch(h, heard, 'staff', person)
    draft = h.shift(h.workspace(), people=[person])['workspace']
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[person])['workspace']
    approved = h.lifecycle(h.lifecycle(draft, 'submit')['workspace'], 'approve', 'approver')['workspace']
    with watch.learns('publish', 'home', 'schedule'):
        published = h.lifecycle(approved, 'publish')
    rota = h.detail(published['workspace'])['workspace']
    with watch.learns('archive', 'home', 'schedule'):
        rota = h.command('coordinator', 'workspace.archive', {'reason': 'Synthetic archive'}, rota['id'], rota['revision'])['workspace']
    with watch.learns('restore', 'home', 'schedule'):
        h.command('coordinator', 'workspace.restore', {'reason': 'Synthetic restore'}, rota['id'], rota['revision'])

    publication = published['publication_id']
    for event, kind, extra in (('replaced', 'replace', {'person_id': other}), ('session cancelled', 'cancel', {})):
        session = next(row for row in h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
                       if not row['cancelled'] and person in [seat['person_id'] for seat in row['participants']])
        waiting = h.get('coordinator', f'/api/publications/{publication}/pending-changes')['workspace']
        change = h.command('coordinator', 'publication.change', {'kind': kind, 'shift_id': session['id'],
            **({'assignment_id': session['participants'][0]['id']} if kind == 'replace' else {}), 'reason': 'Synthetic change', **extra},
            publication, waiting['revision'] if waiting else None)
        sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Synthetic review'}, publication,
                         change['workspace']['revision'])
        approved = h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
        with watch.learns(event, 'home', 'schedule'):
            publication = h.lifecycle(approved, 'publish')['publication_id']
    with watch.learns('its notices', 'inbox'), transaction(h.app.state.engine, write=True) as db:
        dispatch_batch_after_undo(db)
    watch.check(client_modules)


def test_staff_learn_of_absences_swaps_and_announcements(h, heard, client_modules):
    first, second = h.seed['people'][:2]
    identity(h, 'staff_two', ['staff'], second)
    draft = h.shift(h.workspace(), people=[first])['workspace']
    draft = h.shift(draft, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[second])['workspace']
    publication = h.publish(draft)['publication_id']
    mine, theirs = [row['participants'][0]['id'] for row in
                    h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']]
    watch = Watch(h, heard, 'staff_two', second)

    with watch.learns('swap offered', 'home', 'requests'):
        swap = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': mine,
            'recipient_person_id': second, 'expires_at': '2026-10-04T00:00:00+00:00', 'reason': 'Synthetic offer'})['swap']
    swap = transition(h, swap, 'counteroffer', 'staff_two', {'assignment_id': theirs, 'reason': 'Synthetic answer'})['swap']
    with watch.learns('swap confirmed', 'requests'):
        swap = transition(h, swap, 'confirm')['swap']
    review = next(row for row in h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces'] if row['status'] == 'submitted')
    with watch.learns('swap approved', 'home', 'schedule', 'requests'):
        h.lifecycle(review, 'approve', 'approver')

    report = h.command('staff_two', 'request.create', {'person_id': second, 'kind': 'leave',
        'start': '2026-10-12T00:00:00+02:00', 'end': '2026-10-13T00:00:00+02:00', 'private_reason': 'Synthetic leave'})['record']
    with watch.learns('absence decided', 'home', 'requests'):
        h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Synthetic decision'}, report['id'], report['revision'])
    with watch.learns('announcement', 'home'):
        h.configure('department_content', {'name': 'Synthetic notice', 'description': 'Synthetic', 'starts_on': '2020-01-01',
            'audience': {'everyone': True}, 'notify': True}, role='coordinator')
    with watch.learns('their notices', 'inbox'), transaction(h.app.state.engine, write=True) as db:
        dispatch_batch_after_undo(db)
    watch.check(client_modules)


# ---- Every command that is announced as `workspace` and nothing else Home follows ----

def quiet(kind):
    scopes = {change['scope'] for change in live.command_changes(kind, {}, {'workspace': {'status': 'draft'}}) or ()}
    return 'workspace' in scopes and not scopes & HOME


# What the Home of each role that does not follow `workspace` reads (test_who_follows_an_edited_draft holds this list complete).
NOTICES = '/api/content?page_size=4'
HOMES = {'staff': PAGES['home'], 'credentialer': ('/api/home', '/api/home/expiring-credentials', NOTICES),
         'installation_admin': ('/api/home', NOTICES)}
# A role without a Home is refused what a Home reads, before the command and after it.
NO_HOME = {'billing': ('/api/home', NOTICES)}
# Sign-ins with that one role (api_command_world.py).
SIGN_IN = {'staff': 'staff', 'credentialer': 'local_credentialer', 'installation_admin': 'local_installation_admin',
           'billing': 'local_billing'}


@pytest.mark.parametrize('name', sorted(name for name in CASES if quiet(wire(name))))
def test_a_rota_command_leaves_a_home_that_does_not_follow_it_as_it_was(prepared, heard, name):  # noqa: F811
    world, change = prepared(CASES[name], name)

    def homes():
        return {role: [news(world.client(SIGN_IN[role]).get(path.format(person=world.setup.seed['people'][0])).json()) for path in paths]
                for role, paths in HOMES.items()}

    def refused():
        return {(role, path): world.client(SIGN_IN[role]).get(path).status_code for role, paths in NO_HOME.items() for path in paths}
    client, before = world.client(change.role), homes()
    assert not any('error' in answer for answers in before.values() for answer in answers), before
    assert set(refused().values()) == {403}
    heard.clear()
    reply = client.post('/api/commands', headers=headers(world, client), json=request_body(name, change))
    assert reply.status_code < 300, reply.text
    if not {row['scope'] for row in heard} & HOME:
        assert homes() == before
    assert set(refused().values()) == {403}
