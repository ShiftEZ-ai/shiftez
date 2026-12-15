"""Fairness exposure heat map legend and cap disclosure: keep one shared legend line beneath the heat map, place
explanatory wording in contextual help, and preserve visible omitted-people disclosure plus the Rows/Columns pickers
when the matrix is capped (compiled fairness.js in Node)."""
import json
from pathlib import Path
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM

ROOT = Path(__file__).resolve().parents[1]


def _run_fairness(client_modules, *, planner: bool, row_count: int, col_count: int):
    script = (
        PICKER_DOM
        + r"""
globalThis.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
globalThis.window.matchMedia=globalThis.matchMedia;
globalThis.requestAnimationFrame=fn=>setTimeout(fn,0);
globalThis.location={hash:'#insights/fairness',search:'',pathname:'/'};
Object.defineProperty(N.prototype,'placeholder',{
  get(){return this.attrs.placeholder??'';},
  set(v){this.attrs.placeholder=String(v);},
  configurable:true,
});
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){
  return s.split(',').some(p=>{
    p=p.trim();
    if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();
    if(p==='[data-section=exposure]')return this.attrs['data-section']==='exposure';
    if(p==='.fx-legend')return this.classList.contains('fx-legend');
    if(p==='.fx-cap')return this.classList.contains('fx-cap');
    if(p==='.fx-title')return this.classList.contains('fx-title');
    if(p==='.fx-heat-wrap')return this.classList.contains('fx-heat-wrap');
    if(p==='.view-legend')return this.classList.contains('view-legend');
    if(p==='button[data-help]')return this.tagName==='BUTTON'&&'data-help' in this.attrs;
    return baseMatches.call(this,p);
  });
};
const people=(n,prefix)=>Array.from({length:n},(_,i)=>({
  person_id:`${prefix}-${i+1}`,
  name:`Person ${prefix.toUpperCase()}${i+1}`,
}));
const rowPeople=people(ROW_COUNT,'r');
const colPeople=ROW_COUNT===COL_COUNT?rowPeople:people(COL_COUNT,'c');
const cells=rowPeople.map((r,i)=>colPeople.map((c,j)=>r.person_id===c.person_id?0:((i+j)%5)+1));
const expPayload={rows:rowPeople,cols:colPeople,cells};
const emptyDist={metric:'duties',unit:'duties',basis:'reference',share_by:'available_days',people:[]};
const goalsPayload={workspace:{id:'w-1',name:'October',starts_on:'2026-10-01',ends_on:'2026-11-01',status:'published'},schedule:null,score_trend:[],goals:[]};
globalThis.fetch=async path=>{
  const u=String(path);
  if(u.startsWith('/api/table-views'))return json({views:[]});
  if(u.startsWith('/api/home/rotas'))return json({workspaces:[goalsPayload.workspace]});
  if(u.startsWith('/api/fairness/goals'))return json(goalsPayload);
  if(u.startsWith('/api/fairness/distribution'))return json(emptyDist);
  if(u.startsWith('/api/fairness/exposure'))return json(expPayload);
  return json({});
};

const apiMod=await import(API_URL);
const fairnessMod=await import(FAIRNESS_URL);
apiMod.clearSessionState();
fairnessMod.resetFairness();

const target=document.createElement('div');
document.body.append(target);
const pageCtx={
  me:{organisation:{timezone:'UTC',week_start:6},department:{name:'Dept'},role:IS_PLANNER?'coordinator':'staff'},
  catalogues:{people:rowPeople.map(p=>({id:p.person_id,display_name:p.name})),assignment_types:[],services:[],locations:[],categories:[],capabilities:[],programmes:[],rotation_types:[],cohorts:[]},
  ready:async()=>{},refresh:async()=>{},navigate(){},setWorkspace(){},
  permits:()=>IS_PLANNER,
};
await fairnessMod.fairnessPage(pageCtx,target,{});
await settle();

const sec=target.querySelector('[data-section=exposure]');
const head=sec?.querySelector('.fx-head');
const titleBox=head?.querySelector('.fx-title');
const helpBtn=head?.querySelector('button[data-help]');
const capEl=head?.querySelector('.fx-cap');
const legends=sec?.querySelectorAll('.view-legend')||[];
const fxLegends=sec?.querySelectorAll('.fx-legend')||[];
const headSmalls=(head?.querySelectorAll('small')||[]).map(n=>n.textContent.trim());
const children=(sec?.children||[]).map(c=>c.className||c.tagName.toLowerCase());
const heat=sec?.querySelector('.fx-heat');
const heatRows=heat?.querySelector('tbody')?.querySelectorAll('tr').length||0;
const heatCols=(heat?.querySelector('thead')?.querySelectorAll('th')||[]).filter(th=>th.classList.contains('fx-col')&&!th.classList.contains('fx-total')).length;
const keyIndex=sec&&legends[0]?sec.children.indexOf(legends[0]):-1;
const afterKey=sec&&keyIndex>=0?sec.children.slice(keyIndex+1).map(c=>c.tagName.toLowerCase()+'.'+c.className):[];

const tools=head?.querySelector('.fx-head-tools');
const pickerButtons=(tools?.querySelectorAll('button')||[]).map(b=>({text:b.textContent.trim(),btn:b}));
let rowsPopoverOpened=false,colsPopoverOpened=false;
const rowsBtn=pickerButtons.find(x=>x.text.startsWith('Rows:'))?.btn;
if(rowsBtn){
  rowsBtn.click();
  await settle();
  const pop=document.querySelector('.popover');
  rowsPopoverOpened=!!pop&&pop.attrs['aria-label']==='Rows'&&pop.textContent.includes('Apply')&&pop.textContent.includes('Everyone');
  pop?.remove();
}
const colsBtn=pickerButtons.find(x=>x.text.startsWith('Columns:'))?.btn;
if(colsBtn){
  colsBtn.click();
  await settle();
  const pop=document.querySelector('.popover');
  colsPopoverOpened=!!pop&&pop.attrs['aria-label']==='Columns'&&pop.textContent.includes('Apply')&&pop.textContent.includes('Everyone');
  pop?.remove();
}

console.log(JSON.stringify({
  hasSection:!!sec,
  hasTitleBox:!!titleBox,
  heading:titleBox?.querySelector('h2')?.textContent?.trim()||'',
  helpLabel:helpBtn?.attrs['aria-label']||'',
  helpTip:helpBtn?.attrs['data-tip']||'',
  capText:capEl?.textContent?.trim()||'',
  headSmalls,
  legendCount:legends.length,
  fxLegendCount:fxLegends.length,
  afterKey,
  children,
  heatRows,
  heatCols,
  pickerLabels:pickerButtons.map(x=>x.text),
  rowsPopoverOpened,
  colsPopoverOpened,
  failures,
}));
process.exit(0);
"""
        .replace('API_URL', json.dumps((client_modules / 'api.js').as_uri()))
        .replace('FAIRNESS_URL', json.dumps((client_modules / 'fairness.js').as_uri()))
        .replace('IS_PLANNER', 'true' if planner else 'false')
        .replace('ROW_COUNT', str(row_count))
        .replace('COL_COUNT', str(col_count))
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got['failures'] == [], got
    return got


def test_uncapped_exposure_heatmap_keeps_single_legend_and_contextual_help(client_modules):
    got = _run_fairness(client_modules, planner=True, row_count=3, col_count=3)
    assert got['hasSection'] is True and got['hasTitleBox'] is True
    assert got['heading'] == 'Exposure'
    assert got['helpLabel'] == 'About Exposure'
    assert got['helpTip'] == 'Sessions together, rows with columns. Choose a number to see the sessions.'
    assert got['capText'] == ''
    assert got['headSmalls'] == []
    assert got['heatRows'] == 3 and got['heatCols'] == 3
    assert got['legendCount'] == 1
    assert got['fxLegendCount'] == 0
    assert got['afterKey'] == []
    assert got['pickerLabels'] == ['Rows: everyone', 'Columns: everyone']
    assert got['rowsPopoverOpened'] is True and got['colsPopoverOpened'] is True


def test_capped_exposure_heatmap_discloses_omitted_people_without_second_legend(client_modules):
    got = _run_fairness(client_modules, planner=True, row_count=35, col_count=35)
    assert got['heatRows'] == 30 and got['heatCols'] == 30
    assert got['legendCount'] == 1
    assert got['fxLegendCount'] == 0
    assert got['afterKey'] == []
    assert got['capText'] == (
        'The 30 × 30 people with the most sessions together (of 35 × 35); '
        'choose Rows or Columns to see others.'
    )
    assert got['helpLabel'] == 'About Exposure'
    assert got['rowsPopoverOpened'] is True and got['colsPopoverOpened'] is True


def test_capped_staff_exposure_heatmap_points_only_to_columns_picker(client_modules):
    got = _run_fairness(client_modules, planner=False, row_count=1, col_count=35)
    assert got['heatRows'] == 1 and got['heatCols'] == 30
    assert got['legendCount'] == 1
    assert got['fxLegendCount'] == 0
    assert got['afterKey'] == []
    assert got['capText'] == (
        'The 1 × 30 people with the most sessions together (of 1 × 35); '
        'choose Columns to see others.'
    )
    assert got['pickerLabels'] == ['Columns: everyone']
    assert got['rowsPopoverOpened'] is False and got['colsPopoverOpened'] is True


def test_dead_fx_legend_css_rule_is_removed():
    css = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    assert '.fx-legend' not in css
    assert '.fx-title{' in css
