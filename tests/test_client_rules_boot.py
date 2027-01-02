"""Rules startup with the account, lazy module and first catalogue reply independently controlled."""
import json

from .test_client_app_fragments import cut, node
from .test_client_rules_catalogue_dedup import PREAMBLE
from .test_client_rules_reads_at_once import CLIENT_DAY, RULES


def startup(client_modules, cases):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    gate = cut(source, r'\n(let rulesAhead = null;\nconst rulesListFirst = .*?)\nasync function readWindow\(')
    policy = '\n'.join(cut(source, rf'\n(const {name} = [^\n]*;)\n')
                       for name in ('permits', 'allowed', 'fitsPhone', 'ruleCatalogueOn'))
    rules = cut(source, r"\n +(rules: \{ title: 'Rules', [^\n]+\},)\n")
    burst = cut(source, r'\n +(rulesAhead = rulesListFirst\(\).*?)\n +readTableViewsAhead\(\);')
    take = cut(source, r'impact: previewImpact, ahead: (rulesRead[^,]*),')
    return node(PREAMBLE + f"""
const mod=name=>import(new URL(name+'.js',{json.dumps(client_modules.as_uri() + '/')}));
const api=await mod('api'),dom=await mod('dom'),pages=await mod('page_code');
const {{sessionKey}}=api,{{rulesCode}}=pages,load=rulesCode.load;
const {{CAPABILITY,hasAccess}}=dom,{{PAGE_TABS}}=await mod('routes'),paths={{{rules}}};
const {{readRulesDisplay}}=await mod('rule_catalogue_reads');
const turn=()=>new Promise(setImmediate);
async function run(mode){{
  api.clearSessionState();dom.setWeekStart(0,'UTC');
  let bootAttempt=1,view=mode==='other'?'home':'rules',routeParts=mode==='detail'?['workload_limit']:[],
    routeQuery=new URLSearchParams(mode==='source'?'source=a':'');
  location.hash='#'+view;
  let me={{identity_id:'i',roles:[['approver','auditor','staff'].includes(mode)?mode:'coordinator'],catalogue_version:2,
    organisation:{{id:'org',week_start:0,timezone:'UTC'}},department:{{id:'dept',display_settings:{{rule_catalogue:mode!=='disabled'}}}}}};
  const billingOnly=()=>false,phoneLite=()=>mode==='phone';
  {policy}
  const ctx=()=>({{get me(){{return me;}},catalogues:{{people:[],policies:[],exceptions:[]}},
    permits,refresh:async()=>{{}},navigate(){{}},ready:async()=>{{}}}});
  {gate}
  const sent=[],catalogue={json.dumps(RULES[2])},day={json.dumps(CLIENT_DAY)};
  let release,reply,refuse=mode==='refused',requests=0;
  const code=new Promise(r=>release=r),data=new Promise(r=>reply=r);
  // Hold the real lazy module at its load boundary, independently of the transport.
  rulesCode.load=()=>code.then(load);
  const imported=view==='rules'?rulesCode.load():null;
  globalThis.fetch=async path=>{{
    sent.push(path);
    const n=path===catalogue?++requests:0;
    if(n===1&&['inflight','pending'].includes(mode))await data;
    const denied=n&&refuse;
    const answer=denied?{{error:{{code:'FORBIDDEN',message:'Not allowed'}}}}
      :n?{{entries:[],families:[],day:n===1?day:'2026-11-21',catalogue_version:2,attention:[]}}
      :path.startsWith('/api/rules-explained')?{{questions:[],conflicts:[],people:null}}
      :path.startsWith('/api/table-views')?{{views:[]}}
      :path.startsWith('/api/catalogues?')?{{services:[],locations:[],assignment_types:[]}}:{{records:[]}};
    return new Response(JSON.stringify(answer),{{status:denied?403:200,headers:{{'Content-Type':'application/json'}}}});
  }};
  if(mode==='module-first'){{release();await imported;}}
  {burst}
  await turn();
  const before=sent.slice();
  if(mode==='session')api.clearSessionState();
  if(mode==='account')me={{...me}};
  if(mode==='retry')bootAttempt++;
  if(mode==='address')location.hash='#home';
  if(mode==='navigation')view='home';
  if(mode==='permission')me.roles=['staff'];
  if(mode==='answered'||mode==='inflight')api.forgetReads(new Set(['rules']));
  const rulesRead=rulesAhead;rulesAhead=null;api.leavePage();
  release();const rc=await imported;await turn();
  const ahead={take};
  if(!ahead)return {{before,sent}};
  if(mode==='late')api.forgetReads(new Set(['rules']));
  if(mode==='late-session')api.clearSessionState();
  const target=document.createElement('div');body.replaceChildren(target);
  const draw=started=>rc.ruleCataloguePage(ctx(),target,{{parts:[],openTag(){{}},navigate(){{}},ahead:started}});
  const drawn=draw(ahead).then(()=>'ok',e=>e.code);
  await turn();reply();
  const result=await drawn;await turn();
  const attempts=requests;
  if(mode==='refused'){{refuse=false;await draw(null);}}
  return {{before,sent,result,attempts}};
}}
const results={{}};
for(const mode of {json.dumps(cases)})results[mode]=await run(mode);
console.log(JSON.stringify(results));process.exit(0);
""")


QUESTIONS = f'/api/rules-explained?group_by=question&at={CLIENT_DAY}'
DISPLAY = [RULES[2], RULES[3], QUESTIONS]


def test_only_display_reads_overtake_the_rules_module(client_modules):
    got = startup(client_modules, ['account-first', 'module-first', 'pending', 'approver'])
    for mode, result in got.items():
        expected = [*RULES, QUESTIONS]
        if mode == 'approver':
            expected.remove(RULES[1])
        assert sorted(result['before']) == sorted(expected if mode == 'module-first' else DISPLAY), got
        assert result['result'] == 'ok'
        assert sorted(result['sent']) == sorted(expected), got


def test_adoption_rejoins_the_current_catalogue_and_preserves_a_refusal(client_modules):
    got = startup(client_modules, ['answered', 'inflight', 'late', 'refused'])
    for mode, result in got.items():
        refused = mode == 'refused'
        assert result['result'] == ('FORBIDDEN' if refused else 'ok'), got
        assert result['attempts'] == (1 if refused else 2), got
        assert result['sent'].count(RULES[2]) == 2, got
        # Only the replacement catalogue asks for this day's questions.
        assert result['sent'].count('/api/rules-explained?group_by=question&at=2026-11-21') == 1, got


def test_ineligible_and_superseded_boots_never_start_late_rules_reads(client_modules):
    denied = ['staff', 'auditor', 'disabled', 'detail', 'source', 'phone', 'other']
    stale = ['account', 'session', 'retry', 'address', 'navigation', 'permission']
    got = startup(client_modules, denied + stale)
    for mode, result in got.items():
        assert sorted(result['sent']) == ([] if mode in denied else sorted(DISPLAY)), got
        assert 'result' not in result


def test_session_reset_while_the_workbench_waits_discards_the_handoff(client_modules):
    result = startup(client_modules, ['late-session'])['late-session']
    assert result['result'] == 'PAGE_LEFT'
    assert sorted(result['sent']) == sorted([*RULES, QUESTIONS])
