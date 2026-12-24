"""A page is emptied when it answers "Not available for your role", also when only its list was read again in place; a read
without an answer keeps the list. Runs the compiled client in Node. Synthetic data only."""
import json

import pytest

from .test_client_app_fragments import cut, node
from .test_client_empty_state_actions import run

LIST = r"""
const dom = await import(DOM_URL), tv = await mod('table_view.js'), req = await mod('requests.js');
const leave = (id, person_id, person_name) => ({ id, revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'waiting',
  leave_type_name: 'Annual', person_id, person_name, start: '2026-10-05T00:00:00+02:00', end: '2026-10-06T00:00:00+02:00',
  proposed_at: '2026-10-01T10:00:00Z', can_decide: roles.includes('approver') });
const items = roles.includes('approver') ? [leave('r1', 'p1', 'Staff 01(test)'), leave('r2', 'p2', 'Staff 02(test)')] : [leave('r1', 'p1', 'Staff 01(test)')];
let refusal = null;
globalThis.fetch = async url => {
  const list = String(url).includes('/api/requests/all'), failed = list && refusal;
  const body = failed ? { error: { code: refusal[1], message: 'Synthetic failure.' } }
    : list ? { items, total: items.length, limit: 100, offset: 0, has_more: false, counts: { to_decide: 1, stages: { waiting: items.length } }, wishes: null }
    : String(url).includes('/api/table-views') ? { views: [], defaults: {} } : { balances: [], eligible: false, assignments: [], colleagues: [] };
  return { ok: !failed, status: failed ? refusal[0] : 200, headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body, text: async () => JSON.stringify(body) };
};
const people = [{ id: 'p1', display_name: 'Staff 01(test)' }, { id: 'p2', display_name: 'Staff 02(test)' }];
const c = { ...ctx, me: { roles, person_id: 'p1', identity_id: 'id-me', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
  permits: (...ks) => ks.some(k => dom.hasAccess(roles, k)), refresh: async () => {}, navigate: () => {},
  catalogues: { people, leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [] } };
tv.clearTableViews();
tv.openTableState('requests', { filters: {}, group: '', layout: 'table' });
const main = dom.el('main', { id: 'main' });
document.body.replaceChildren(main);
await req.requestsPage(c, main, { query: new URLSearchParams(''), setQuery: () => {}, showDay: () => {} });
const rows = () => main.querySelectorAll('tbody tr').filter(r => items.some(i => i.id === (r.dataset?.row ?? r.attrs?.['data-row']))).length;
const before = rows();
"""


@pytest.mark.parametrize('roles', [['staff'], ['approver']], ids=['staff', 'approver'])
@pytest.mark.parametrize('status,code', [(403, 'FORBIDDEN'), (404, 'NOT_FOUND'), (503, 'DATABASE_UNAVAILABLE')])
def test_a_page_read_again_in_place_is_emptied_when_not_available(client_modules, roles, status, code):
    got = run(client_modules, f"const roles = {json.dumps(roles)};" + LIST + f"""
refusal = [{status}, '{code}'];
const answered = await req.refreshRequests();
console.log(JSON.stringify({{ before, answered, after: rows(), says: main.textContent }}));
process.exit(0);
""")
    assert got['before'] == (2 if roles == ['approver'] else 1) and got['answered'] is False, got
    if status == 503:
        assert got['after'] == got['before'] and 'The list has not been updated.' in got['says'], got
    else:
        assert got['after'] == 0 and 'Annual' not in got['says'], got
        assert ('Not available for your role.' if status == 403 else 'Couldn’t load requests.') in got['says'], got


def test_the_page_is_told_and_then_says_it_alone(client_modules):
    """app.ts takes the failure over (the event is prevented): the list adds no second note."""
    got = run(client_modules, "const roles = ['staff'];" + LIST + r"""
const told = [];
window.addEventListener('page-list-failed', e => { told.push([e.detail.error.status, e.detail.live, main.contains(e.detail.list)]); e.preventDefault(); });
refusal = [503, 'DATABASE_UNAVAILABLE'];
await req.refreshRequests();
console.log(JSON.stringify({ told, rows: rows(), notes: main.querySelectorAll('.read-failed').length }));
process.exit(0);
""")
    assert got == {'told': [[503, True, True]], 'rows': 1, 'notes': 0}


def test_a_part_of_a_page_goes_alone(client_modules):
    """Refused, a list that is only a part of its page (a person's requests, wishes, events) empties that part."""
    got = run(client_modules, r"""
const dom = await import(DOM_URL), { ApiError } = await mod('api.js');
const say = (status, code) => { const at = dom.el('div'), part = dom.el('section', {}, dom.el('h2', {}, 'List'), at, dom.el('p', {}, 'A row')), rest = dom.el('p', {}, 'The rest');
  document.body.replaceChildren(dom.el('main', { id: 'main' }, part, rest));
  dom.keptListFailed(at, 'events', new ApiError(code, 'Synthetic failure.', status), () => {}, { part });
  return [part.textContent.includes('A row'), rest.isConnected !== false && document.body.textContent.includes('The rest')]; };
console.log(JSON.stringify([say(403, 'FORBIDDEN'), say(404, 'NOT_FOUND'), say(503, 'DATABASE_UNAVAILABLE')]));
process.exit(0);
""")
    assert got == [[False, True], [False, True], [True, True]]


def test_the_page_draws_the_refusal_of_its_list_as_its_own(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    heard = cut(source, r"\n(window\.addEventListener\('page-list-failed', .*?\n\}\);)\n")
    got = node(f"const {{ApiError,notReadable,notAnswered}}=await import({json.dumps((client_modules / 'api.js').as_uri())});" + r"""
let hear,me={},view='requests',lostRota=null,drawFailure=null,refreshFailed=false,said=[];
const inside={},window={addEventListener:(_,f)=>{hear=f;}},document={querySelector:()=>({contains:n=>n===inside})};
const setRequestsBadge=n=>said.push('badge '+n),renderPage=(live,_,e)=>said.push(`refused ${e.status} ${live} ${e===lostRota}`),showStale=(on,e)=>said.push('stale '+e.status),
  readAgain=()=>said.push('again'),failedPageName=()=>'Requests';
""" + heard + r"""
const tell=(status,code,live,list=inside)=>{said=[];lostRota=drawFailure=null;refreshFailed=false;let prevented=false;
  hear({detail:{error:new ApiError(code,'Synthetic failure.',status),list,live},preventDefault(){prevented=true;}});return [prevented,refreshFailed,...said];};
console.log(JSON.stringify({live403:tell(403,'FORBIDDEN',true),search404:tell(404,'NOT_FOUND',false),live503:tell(503,'DATABASE_UNAVAILABLE',true),
  lost:tell(0,'READ_UNAVAILABLE',true),search503:tell(503,'DATABASE_UNAVAILABLE',false),elsewhere:tell(403,'FORBIDDEN',true,{})}));""")
    assert got == {
        'live403': [True, False, 'badge 0', 'refused 403 true true'], 'search404': [True, False, 'badge 0', 'refused 404 true true'],
        'live503': [True, True, 'stale 503', 'again'], 'lost': [True, True, 'stale 0', 'again'],
        'search503': [False, False], 'elsewhere': [False, False]}
