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
  readAgain=()=>said.push('again'),againAnew=()=>said.push('no more tries'),failedPageName=()=>'Requests';
""" + heard + r"""
const tell=(status,code,live,list=inside)=>{said=[];lostRota=drawFailure=null;refreshFailed=false;let prevented=false;
  hear({detail:{error:new ApiError(code,'Synthetic failure.',status),list,live},preventDefault(){prevented=true;}});return [prevented,refreshFailed,...said];};
console.log(JSON.stringify({live403:tell(403,'FORBIDDEN',true),search404:tell(404,'NOT_FOUND',false),live503:tell(503,'DATABASE_UNAVAILABLE',true),
  lost:tell(0,'READ_UNAVAILABLE',true),search503:tell(503,'DATABASE_UNAVAILABLE',false),elsewhere:tell(403,'FORBIDDEN',true,{})}));""")
    assert got == {
        'live403': [True, False, 'no more tries', 'badge 0', 'refused 403 true true'], 'search404': [True, False, 'no more tries', 'badge 0', 'refused 404 true true'],
        'live503': [True, True, 'stale 503', 'again'], 'lost': [True, True, 'stale 0', 'again'],
        'search503': [False, False], 'elsewhere': [False, False]}


@pytest.mark.parametrize('before,value,added', [
    ('Department A', 'Fictional department', 'Fictional department'),
    ('Department A', 'Department A of the north', 'of the north'),
    ('Cover by Staff 01', 'Late cover by Staff 01 please', 'Late cover please'),
    ('Cover by Staff 01', 'Cover by nobody, not Staff 01', 'nobody, not'),
    ('Please', 'Please Please', 'Please'),
    ('Please call Please', 'Please call Please Please', 'Please'),
    ('Department A', 'Department', ''),
])
def test_what_was_added_to_somebody_elses_text(client_modules, before, value, added):
    """What a reason, a note or a person's own record came filled in with never comes back."""
    got = run(client_modules, f"const dom = await import(DOM_URL);console.log(JSON.stringify(dom.addedWords({json.dumps(before)}, {json.dumps(value)})));process.exit(0);")
    assert ' '.join(got.split()) == added, got


def test_an_answer_asked_for_before_a_refusal_is_never_used_after_it(client_modules):
    """The page's reads on their way are stopped, and one the app asked for is joined by nobody: the next reader asks anew."""
    got = run(client_modules, r"""
const api = await mod('api.js'), waiting = [];
globalThis.fetch = (url, o) => new Promise((done, stop) => { const n = waiting.length + 1;
  waiting.push(() => done({ ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => ({ n }), text: async () => JSON.stringify({ n }) }));
  o?.signal?.addEventListener('abort', () => stop(Object.assign(new Error('aborted'), { name: 'AbortError' }))); });
const end = p => p.then(d => d.n, e => e.code);
const page = end(api.get('/api/requests/all')), app = end(api.background('/api/directory'));
api.dropEarlierReads();
const pageAgain = end(api.get('/api/requests/all')), appAgain = end(api.background('/api/directory'));
await new Promise(done => setTimeout(done, 5));
waiting.forEach(go => go());
console.log(JSON.stringify([await page, await app, await pageAgain, await appAgain]));
process.exit(0);
""")
    assert got == ['PAGE_LEFT', 2, 3, 4]


def list_loader(source):
    """The app's catalogue reader with its real permission and hydration checks, isolated from page rendering."""
    return r"""
let me,catalogues={people:[]},catalogueReads=0,catalogueApplied=0,catalogueDirty=0,catalogueClean=0,retiredRules,effectiveSources,retiredVisit=0;
const listsRefused=new WeakSet(),missingCatalogueIds=new Set(),sessionKey=()=>me.identity_id;
const setTypeColours=()=>{},setRankColours=()=>{};
""" + '\n'.join([*(cut(source, rf'\n(const {name} = [^\n]*;)\n') for name in ('LIST_ROLES', 'permits', 'may', 'hydrated')),
                 cut(source, r'\n(async function loadLists\(.*?\n\})\n')])


def test_department_lists_preserve_contacts_without_a_directory_read(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(f"const {{ApiError,notReadable}}=await import({json.dumps((client_modules / 'api.js').as_uri())});"
               f"const {{cataloguePath}}=await import({json.dumps((client_modules / 'boot_reads.js').as_uri())});"
               f"const {{hasAccess,grants,CAPABILITY}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
               + list_loader(source) + r"""
const paths=[],out={},people=[{id:'blank',directory_section:'Team'}, {id:'custom',contacts:[{value:'5550103'}]},
  {id:'retired',active:false,work_phone:'5550104'}];
let reply, directory={people:[{id:'blank',directory_section:'Directory',work_phone:'5550101'}]};
const background=async path=>{paths.push(path);if(path!=='/api/directory')return reply;
  if(directory instanceof Error)throw directory;return directory;};
for(const role of ['admin','coordinator']){
  me={identity_id:role,roles:[role]};catalogues={people:[]};
  reply={people,_versions:{people:'v1'}};await loadLists();
  const cold=catalogues.people===people;
  reply={_versions:{people:'v1',policies:'p'}};await loadLists(true);
  const held=catalogues.people===people;
  reply={people,_versions:{people:'v2',policies:'p'}};await loadLists();
  out[role]=[paths.splice(0),cold,held,catalogues.people===people];
}
// The original scope governs a late answer, even when the next account would need a directory read.
let finish;reply=new Promise(resolve=>{finish=resolve;});
const older=loadLists(true);me={identity_id:'other',roles:['credentialer']};catalogues={people:[]};
finish({people,_versions:{people:'old'}});out.late=[await older,paths.splice(0),catalogues.people];
for(const role of ['approver','credentialer','auditor','programme_lead']){
  me={identity_id:role,roles:[role]};catalogues={people:[]};
  reply={people:[{id:'blank',title:'Original'}],_versions:{people:'v1'}};await loadLists(true);
  out[role]=[paths.splice(0),catalogues.people];
}
directory=new ApiError('FORBIDDEN','Synthetic refusal',403);reply={people:[{id:'blank'}],_versions:{people:'v2'}};
const error=await loadLists(true).catch(e=>e);
out.refused=[paths,listsRefused.has(error),catalogues];
console.log(JSON.stringify(out));process.exit(0);""")
    for role in ('admin', 'coordinator'):
        assert got[role] == [['/api/catalogues?boot=true&people_scope=department',
                              '/api/catalogues?known=v1&people_scope=department',
                              '/api/catalogues?known=v1,p&people_scope=department'], True, True, True]
    assert got['late'] == [False, ['/api/catalogues?known=v2,p&people_scope=department'], []]
    for role in ('approver', 'credentialer', 'auditor', 'programme_lead'):
        assert got[role] == [['/api/directory', '/api/catalogues?'],
                             [{'id': 'blank', 'title': 'Original', 'directory_section': 'Directory', 'work_phone': '5550101'}]]
    assert got['refused'] == [['/api/catalogues?known=v1', '/api/directory'], True, {'people': []}]


def test_shared_lists_go_from_memory_only_when_refused_and_are_asked_for_by_those_who_may_read_them(client_modules):
    """A read this role never had changes nothing: the lists are not asked for, and refused leave types are not a failure."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = [list_loader(source), cut(source, r'\n(async function loadCatalogues\(.*?\n\})\n')]
    parts.append(cut(source, r'\n(const leaveTypesRead = .*?;)\n(?:async )?function'))
    got = node(f"const {{ApiError,notReadable}}=await import({json.dumps((client_modules / 'api.js').as_uri())});"
               f"const {{cataloguePath}}=await import({json.dumps((client_modules / 'boot_reads.js').as_uri())});"
               f"const {{hasAccess,grants,CAPABILITY}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});" + r"""
let asked,answers;
const billingOnly=()=>me?.roles?.length===1&&me.roles[0]==='billing',billingAccount=()=>billingOnly(),allowed=id=>id==='configuration'||!billingOnly();
const setLeaveTypes=()=>{},setLeaveTypesUnread=()=>{};
let hold=null;const background=async path=>{if(hold){const h=hold;hold=null;try{return await h(path);}finally{}}asked.push(path.split('?')[0]);const a=answers[path.split('?')[0]];if(a instanceof Error)throw a;return a||{people:[]};};
""" + '\n'.join(parts) + r"""
const refused=status=>new ApiError(status===403?'FORBIDDEN':status===404?'NOT_FOUND':'DATABASE_UNAVAILABLE','Synthetic failure.',status);
const load=async(role,given)=>{me={roles:[role],staff_swap_access:false};asked=[];answers=given;catalogues={people:[{id:'p1',work_phone:''}],_versions:{people:'1'}};let error=null;
  try{await loadCatalogues(true);}catch(e){error=e;}
  return [catalogues.people.length,error?.status??null,!!error&&listsRefused.has(error),asked.includes('/api/catalogues')];};
const out={};
for(const role of ['coordinator','approver','programme_lead','auditor'])out[role]=[await load(role,{'/api/catalogues':refused(403)}),await load(role,{'/api/catalogues':refused(404)}),
  await load(role,{'/api/catalogues':refused(503)}),await load(role,{'/api/leave-types':refused(403),'/api/catalogues':{_versions:{people:'1'}}})];
// An older read (asked first, answered last) is not drawn over the refusal of a newer one.
{me={roles:['coordinator'],staff_swap_access:false};answers={};asked=[];catalogues={people:[{id:'p1',work_phone:''}],_versions:{people:'1'}};let answer;
  const slow=background,held=new Promise(done=>{answer=done;});
  let first=true;hold=async path=>path.startsWith('/api/catalogues')&&first?(first=false,held):slow(path);
  const older=loadLists(true);answers={'/api/catalogues':refused(403)};const newer=await loadLists(true).then(()=>'read',e=>e.status),emptied=catalogues.people.length;
  answer({people:[{id:'p1',work_phone:''},{id:'p2',work_phone:''}],_versions:{people:'2'}});await older.catch(()=>{});hold=null;
  out.late=[newer,emptied,catalogues.people.length];}
out.staff=[await load('staff',{'/api/catalogues':refused(403),'/api/leave-types':refused(403)})];
console.log(JSON.stringify(out));process.exit(0);""")
    for role in ('coordinator', 'approver', 'programme_lead', 'auditor'):
        assert got[role] == [[0, 403, True, True], [0, 404, True, True], [1, 503, False, True], [1, None, False, True]], (role, got[role])
    assert got['late'] == [403, 0, 0]
    assert got['staff'] == [[0, None, False, False]]  # never asked for, so never refused


@pytest.mark.parametrize('status,code', [(404, 'NOT_FOUND'), (403, 'FORBIDDEN')])
def test_one_record_that_is_gone_leaves_the_list_it_stood_in(client_modules, status, code):
    """Its panel says it; the page's list was not refused."""
    got = run(client_modules, "const roles = ['approver'];" + LIST.replace("list && refusal", "refusal && String(url).includes('/api/requests/all?id=')") + f"""
const told = [];
window.addEventListener('page-list-failed', e => told.push(e.detail.error.status));
refusal = [{status}, '{code}'];
document.body.replaceChildren(main);
main.replaceChildren();
await req.requestsPage(c, main, {{ query: new URLSearchParams('open=r1'), setQuery: () => {{}}, showDay: () => {{}} }});
await new Promise(done => setTimeout(done, 20));
const answered = await req.refreshRequests();
console.log(JSON.stringify({{ before, answered, rows: rows(), told, said: document.body.textContent.includes('{'Not available for your role.' if status == 403 else 'Couldn’t load the request.'}') }}));
process.exit(0);
""")
    assert got == {'before': 2, 'answered': True, 'rows': 2, 'told': [], 'said': True}, got
