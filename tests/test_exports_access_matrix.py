"""Insights › Exports and Home's calendar file follow the server's publication read, one row per role in ROLE_NAMES."""
import json

from packages.contracts.schemas import ROLE_NAMES
from tests.governance_support import identity

from .test_client_app_fragments import node


def web_gates(client_modules, readers):
    """Per reader, from the roles and person link /api/me gave it: whether the compiled client shows the Exports tab
    (any of the tab's keys, as the shell's permits) and Home's calendar file (a linked person who reads publications)."""
    routes, dom = (json.dumps((client_modules / name).as_uri()) for name in ('routes.js', 'dom.js'))
    return node(f"const {{PAGE_TABS}}=await import({routes});const {{hasAccess,PUBLICATION_READERS}}=await import({dom});"
                f"const readers={json.dumps(readers)};" + r"""
const exportsTab=PAGE_TABS.insights.find(t=>t.key==='exports');
const may=(roles,keys)=>keys.some(key=>hasAccess(roles,key));
console.log(JSON.stringify(Object.fromEntries(Object.entries(readers).map(([name,me])=>
  [name,{tab:may(me.roles,exportsTab.roles),file:!!me.person_id&&may(me.roles,PUBLICATION_READERS)}]))));""")


def test_exports_rows_match_the_server_publication_read_for_every_role(h, client_modules):
    staff_person = h.get('staff', '/api/me')['person_id']
    workspace = h.workspace()
    workspace = h.shift(workspace, people=[staff_person])['workspace']
    publication = h.publish(workspace)['publication_id']
    # One binding per role in the role list, each linked to a person; and a staff sign-in linked to no one.
    for role in ROLE_NAMES:
        identity(h, 'exports_' + role, [role], staff_person)
    identity(h, 'exports_unlinked_staff', ['staff'])
    names = ['exports_' + role for role in ROLE_NAMES] + ['exports_unlinked_staff']
    # The client's roles are /api/me's: the server's effective roles (an admin inherits department roles).
    readers = {name: {key: h.get(name, '/api/me')[key] for key in ('roles', 'person_id')} for name in names}
    rows = {}
    for name in names:
        listed = h.client(name).get('/api/publications').status_code
        calendar = h.client(name).get(f'/api/reports/{publication}?format=ics&person_id={staff_person}')
        if calendar.status_code == 200:
            assert calendar.headers['content-type'].startswith('text/calendar')
        rows[name] = {'tab': listed == 200, 'file': calendar.status_code == 200}
    # Each reader's row: the tab and the Home file show exactly where the server lets that reader read the files.
    assert web_gates(client_modules, readers) == rows
    # The rule itself, so a widened or narrowed server read is a visible change here too.
    assert sorted(name for name, row in rows.items() if row['tab']) == [
        'exports_admin', 'exports_approver', 'exports_auditor', 'exports_coordinator', 'exports_staff', 'exports_unlinked_staff']
    assert sorted(name for name, row in rows.items() if row['file']) == [
        'exports_admin', 'exports_approver', 'exports_auditor', 'exports_coordinator', 'exports_staff']
