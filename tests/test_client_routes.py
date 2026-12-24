"""Route lookups and the feedback reporter's page labels use the real compiled client in Node."""
import json

from .test_client_app_fragments import cut, node


def test_route_maps_have_no_inherited_entries_and_keep_real_routes(client_modules):
    got = node(f"const r=await import({json.dumps((client_modules / 'routes.js').as_uri())});" + r"""
const context={today:'2026-11-17',planner:true,publication:'version-1'};
const parsed=hash=>{const route=r.parseRoute(hash,context);return {...route,query:[...route.query]};};
const unknown=['constructor','__proto__','hasOwnProperty','toString'];
console.log(JSON.stringify({
  nullPrototypes:[r.ROUTE_ALIASES,r.PAGE_TABS].map(map=>Object.getPrototypeOf(map)===null),
  absent:unknown.map(key=>r.ROUTE_ALIASES[key]===undefined&&r.PAGE_TABS[key]===undefined),
  unknown:unknown.map(key=>parsed('#'+key)),
  aliases:['#overview','#directory','#planner/draft-1/person.rota?mode=edit',
    '#timeline','#calendar','#published'].map(parsed),
  tabs:Object.fromEntries(Object.entries(r.PAGE_TABS).map(([page,tabs])=>[page,tabs.map(tab=>tab.key)]))
}));""")
    assert got['nullPrototypes'] == [True, True]
    assert got['absent'] == [True] * 4
    assert got['unknown'] == [
        {'page': key, 'parts': [], 'query': []}
        for key in ['constructor', '__proto__', 'hasOwnProperty', 'toString']
    ]
    assert got['aliases'] == [
        {'page': 'home', 'parts': [], 'query': []},
        {'page': 'people', 'parts': [], 'query': []},
        {'page': 'schedule', 'parts': ['people'], 'query': [['edit', 'draft-1'], ['mode', 'edit']]},
        {'page': 'schedule', 'parts': ['year', '2026-11-17'], 'query': []},
        {'page': 'schedule', 'parts': ['people', '2026-11-17'], 'query': [['leave', '1']]},
        {'page': 'schedule', 'parts': ['month'], 'query': [['source', 'version-1']]},
    ]
    assert got['tabs'] == {
        'insights': ['fairness', 'workload', 'exports'],
        'access': ['people', 'routes', 'history'],
        'system': ['imports', 'bulk', 'operations', 'delivery', 'audit', 'feedback'],
        'console': ['overview', 'organisations', 'jobs', 'incidents'],
    }


def test_feedback_page_label_keeps_unknown_words_and_known_labels(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    paths = cut(source, r'\n(const paths = withoutPrototype\(\{.*?\n\}\);)\n')
    reporter = cut(source, r'\n(installFeedback\(\{.*?\n\s*\} \}\);)\n')
    got = node(f"const {{parseRoute,PAGE_TABS,withoutPrototype}}=await import({json.dumps((client_modules / 'routes.js').as_uri())});"
               f"const {{CAPABILITY}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
               f"const {{TERMS}}=await import({json.dumps((client_modules / 'terms.js').as_uri())});" + r"""
const SECTION_PERMISSION={},navigate=()=>{};let host;
const installFeedback=h=>{host=h;};
""" + paths + reporter + r"""
console.log(JSON.stringify({
  nullPrototype:Object.getPrototypeOf(paths)===null,
  unknown:['constructor','__proto__','hasOwnProperty','toString'].flatMap(key=>
    ['#'+key,'/'+key,key].map(route=>host.pageLabel(route))),
  known:['','#overview','/directory','#planner','#system/audit','#insights/fairness'].map(route=>host.pageLabel(route))
}));""")
    assert got['nullPrototype'] is True
    assert got['unknown'] == [key for key in ['constructor', '__proto__', 'hasOwnProperty', 'toString'] for _ in range(3)]
    assert got['known'] == ['Home', 'Home', 'People', 'Schedule', 'System › Audit log', 'Insights › Fairness']


def test_route_refusal_is_consistent_for_restricted_tabs_and_unavailable_features(client_modules):
    got = node(f"const {{routeRefusal}}=await import({json.dumps((client_modules / 'routes.js').as_uri())});" + r"""
console.log(JSON.stringify({
  wholePage:routeRefusal({page:'configuration',part:'',pageAllowed:false,planningBlocked:false,allowedTabs:[]}),
  coordinatorSystemAudit:routeRefusal({page:'system',part:'audit',pageAllowed:true,planningBlocked:false,allowedTabs:['imports','bulk']}),
  approverSystemAudit:routeRefusal({page:'system',part:'audit',pageAllowed:true,planningBlocked:false,allowedTabs:['bulk']}),
  approverSystemBulk:routeRefusal({page:'system',part:'bulk',pageAllowed:true,planningBlocked:false,allowedTabs:['bulk']}),
  unknownSystemTab:routeRefusal({page:'system',part:'no-such-tab',pageAllowed:true,planningBlocked:false,allowedTabs:['imports','bulk']}),
  coordinatorConfigDept:routeRefusal({page:'configuration',part:'department',pageAllowed:true,planningBlocked:false,allowedTabs:[],
    configSection:{known:true,allowed:false}}),
  adminAiOff:routeRefusal({page:'configuration',part:'ai-provider',pageAllowed:true,planningBlocked:false,allowedTabs:[],
    configSection:{known:true,allowed:true,unavailableReason:'Score checking is off for this department.'}}),
  nonDevAiOff:routeRefusal({page:'configuration',part:'ai-provider',pageAllowed:true,planningBlocked:false,allowedTabs:[],
    configSection:{known:true,allowed:false,unavailableReason:'Score checking is off for this department.'}}),
  adminAiOn:routeRefusal({page:'configuration',part:'ai-provider',pageAllowed:true,planningBlocked:false,allowedTabs:[],
    configSection:{known:true,allowed:true}}),
  unknownConfigSection:routeRefusal({page:'configuration',part:'no-such-section',pageAllowed:true,planningBlocked:false,allowedTabs:[],
    configSection:{known:false,allowed:false}}),
}));""")
    assert got['wholePage'] == {'kind': 'restricted'}
    assert got['coordinatorSystemAudit'] == {'kind': 'restricted'}
    assert got['approverSystemAudit'] == {'kind': 'restricted'}
    assert got['approverSystemBulk'] is None
    assert got['unknownSystemTab'] is None
    assert got['coordinatorConfigDept'] == {'kind': 'restricted'}
    assert got['adminAiOff'] == {'kind': 'unavailable', 'reason': 'Score checking is off for this department.'}
    assert got['nonDevAiOff'] == {'kind': 'restricted'}
    assert got['adminAiOn'] is None
    assert got['unknownConfigSection'] is None


def test_configuration_phone_scope_opens_forms_and_lists_and_gates_desktop_builders(client_modules):
    """Every Configuration address (bare page, each section including Connected agents, unknown section) is
    desktop-only on a phone: the route has no `phone` test, so phone navigation, search and deep links never
    open it, while daily phone pages still do."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    paths = cut(source, r'\n(const paths = withoutPrototype\(\{.*?\n\}\);)\n')
    got = node(
        f"const {{withoutPrototype}}=await import({json.dumps((client_modules / 'routes.js').as_uri())});"
        f"const {{CAPABILITY}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        f"const {{TERMS}}=await import({json.dumps((client_modules / 'terms.js').as_uri())});"
        f"const ck=await import({json.dumps((client_modules / 'config_kinds.js').as_uri())});"
        r"""
const SECTION_PERMISSION={};
const configSections=()=>ck.CONFIG_GROUPS.flatMap(([,kinds])=>kinds);
""" + paths + r"""
const fits=(id,parts=[])=>!!paths[id]?.phone?.(parts,new URLSearchParams());
const allKinds=ck.CONFIG_GROUPS.flatMap(([,kinds])=>kinds);
const asked=['',...allKinds,...allKinds.map(ck.addressOf),'no-such-section'];
console.log(JSON.stringify({
  hasConfigPhone:'phone' in paths.configuration,
  kinds:allKinds.length,
  openOnPhone:asked.filter(part=>fits('configuration',part?[part]:[])),
  exports:['isPhoneConfigKind','configurationFitsPhone'].filter(name=>name in ck),
  desktopOnlyKinds:Object.keys(ck.CONFIG_KINDS).filter(k=>'desktopOnly' in ck.CONFIG_KINDS[k]),
  desktopPages:{rules:fits('rules'),programmes:fits('programmes'),system:fits('system')},
  phonePages:{home:fits('home'),requests:fits('requests')},
}));""")
    assert got['hasConfigPhone'] is False
    assert got['kinds'] > 20
    assert got['openOnPhone'] == []
    assert got['exports'] == []
    assert got['desktopOnlyKinds'] == []
    assert got['desktopPages'] == {'rules': False, 'programmes': False, 'system': False}
    assert got['phonePages'] == {'home': True, 'requests': True}


def test_console_belongs_to_the_operator_alone_and_has_no_phone_tab(client_modules):
    from packages.contracts.schemas import ROLE_NAMES
    got = node(f"const r=await import({json.dumps((client_modules / 'routes.js').as_uri())});"
               f"const {{CAPABILITIES}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});const roles={json.dumps(ROLE_NAMES)};" + r"""
const tabs=r.PAGE_TABS.console,shown=held=>tabs.filter(t=>t.roles.some(key=>CAPABILITIES[key].some(role=>held.includes(role)))).map(t=>t.key);
const refusal=(held,part)=>r.routeRefusal({page:'console',part,pageAllowed:shown(held).length>0,planningBlocked:false,allowedTabs:shown(held)});
console.log(JSON.stringify({phone:tabs.some(t=>t.phone),roles:[...new Set(tabs.flatMap(t=>t.roles))],
  open:roles.filter(role=>shown([role]).length),others:shown(roles.filter(role=>role!=='operator')),
  composite:shown(['staff','operator']).length,
  refused:['',...tabs.map(t=>t.key)].map(part=>refusal(roles.filter(role=>role!=='operator'),part)),
  admitted:['',...tabs.map(t=>t.key)].map(part=>refusal(['operator'],part))}));""")
    assert got == {'phone': False, 'roles': ['ui.operator'], 'open': ['operator'], 'others': [], 'composite': 4,
                   'refused': [{'kind': 'restricted'}] * 5, 'admitted': [None] * 5}


def test_system_delivery_tab_belongs_to_the_installation_operator_alone(client_modules):
    """System › Delivery: the operator capability only, never System operations (auditors hold it) or an admin role;
    a direct link for anyone else is the Restricted page, and the tab is desktop-only (no phone tab)."""
    got = node(f"const r=await import({json.dumps((client_modules / 'routes.js').as_uri())});"
               f"const {{CAPABILITIES}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});" + r"""
const tab=r.PAGE_TABS.system.find(t=>t.key==='delivery');
const shown=roles=>r.PAGE_TABS.system.filter(t=>t.roles.some(key=>CAPABILITIES[key].some(role=>roles.includes(role)))).map(t=>t.key);
const accounts={operator:['operator'],admin:['admin'],auditor:['auditor'],staff:['staff'],adminOperator:['admin','operator'],
  installationAdmin:['installation_admin']};
const refusal=roles=>r.routeRefusal({page:'system',part:'delivery',pageAllowed:true,planningBlocked:false,allowedTabs:shown(roles)});
console.log(JSON.stringify({tab,operations:CAPABILITIES['system.operations'],
  shows:Object.fromEntries(Object.entries(accounts).map(([k,roles])=>[k,shown(roles).includes('delivery')])),
  refused:Object.fromEntries(Object.entries(accounts).map(([k,roles])=>[k,refusal(roles)]))}));""")
    assert got['tab'] == {'key': 'delivery', 'label': 'Delivery', 'roles': ['ui.operator']}
    assert 'auditor' in got['operations'], 'System operations admits auditors, so it can never gate Delivery'
    assert got['shows'] == {'operator': True, 'admin': False, 'auditor': False, 'staff': False, 'adminOperator': True,
                            'installationAdmin': False}
    assert got['refused'] == {'operator': None, 'admin': {'kind': 'restricted'}, 'auditor': {'kind': 'restricted'},
                              'staff': {'kind': 'restricted'}, 'adminOperator': None, 'installationAdmin': {'kind': 'restricted'}}
