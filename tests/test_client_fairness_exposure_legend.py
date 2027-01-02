"""Fairness exposure heat map legend and cap disclosure: keep one shared legend line beneath the heat map, place
explanatory wording in contextual help, and preserve visible omitted-people disclosure plus the Rows/Columns pickers
when the matrix is capped (compiled fairness.js in Node)."""
import json
from pathlib import Path
import subprocess

from tests.test_client_empty_picker_next_steps import PICKER_DOM

ROOT = Path(__file__).resolve().parents[1]


def _run_fairness(client_modules, *, planner: bool, row_count: int, col_count: int, hidden_peak: bool = False):
    script = (
        PICKER_DOM
        + r"""
globalThis.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
globalThis.window.matchMedia=globalThis.matchMedia;
globalThis.requestAnimationFrame=fn=>setTimeout(fn,0);
globalThis.location={hash:'#insights/fairness',search:'',pathname:'/'};
globalThis.Element=N;
Object.defineProperty(N.prototype,'firstElementChild',{get(){return this.children[0]||null;}});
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
const cells=rowPeople.map((r,i)=>colPeople.map((c,j)=>{
  if(r.person_id===c.person_id)return 0;
  if(HIDDEN_PEAK)return i<30&&j<30?1:0;
  return ((i+j)%5)+1;
}));
if(HIDDEN_PEAK){
  // A busy block outranks the isolated pair on both axes. The first row also counts two hidden sessions.
  cells[2][3]=4;
  cells[2][30]=2;
  cells[478][479]=9;
}
const expPayload={rows:rowPeople,cols:colPeople,cells};
let drill;
const emptyDist={metric:'duties',unit:'duties',basis:'reference',share_by:'available_days',people:[]};
const goalsPayload={workspace:{id:'w-1',name:'October',starts_on:'2026-10-01',ends_on:'2026-11-01',status:'published'},schedule:null,score_trend:[],goals:[]};
globalThis.fetch=async path=>{
  const u=String(path);
  if(u.startsWith('/api/table-views'))return json({views:[]});
  if(u.startsWith('/api/home/rotas'))return json({workspaces:[goalsPayload.workspace]});
  if(u.startsWith('/api/fairness/goals'))return json(goalsPayload);
  if(u.startsWith('/api/fairness/distribution'))return json(emptyDist);
  if(u.startsWith('/api/fairness/exposure'))return json(expPayload);
  if(u.startsWith('/api/fairness/sessions?')){
    drill=Object.fromEntries(new URL(u,'https://example.org').searchParams);
    return json({starts_on:drill.starts_on,ends_on:drill.ends_on,publications:[]});
  }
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
const fold=head?.querySelector('.fx-fold');
const folded=sec?.classList.contains('folded')&&fold?.attrs['aria-expanded']==='false';
const firstRow=heat?.querySelector('tbody')?.querySelector('tr');
const firstCell=firstRow?.querySelector('td');
if(firstCell&&HIDDEN_PEAK){
  fold.click();
  // The fake DOM keeps data attributes separate from dataset.
  Object.assign(firstCell.dataset,{i:firstCell.attrs['data-i'],j:firstCell.attrs['data-j']});
  firstCell.dispatchEvent(new Event('click',{bubbles:true}));
  await settle();
}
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
  folded,expanded:fold?.attrs['aria-expanded'],drill,
  answer:head?.querySelector('.fx-answer')?.textContent,
  empty:sec?.querySelector('.empty-state')?.querySelector('h2')?.textContent,
  firstTotal:firstRow?.querySelector('.fx-total')?.textContent,
  firstLabel:firstCell?.attrs['aria-label'],firstHeat:firstCell?.className,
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
        .replace('HIDDEN_PEAK', 'true' if hidden_peak else 'false')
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
    assert got['capText'] == 'Most together: 30 × 30 of 35 × 35'
    assert got['helpLabel'] == 'About Exposure'
    assert got['rowsPopoverOpened'] is True and got['colsPopoverOpened'] is True


def test_capped_staff_exposure_heatmap_offers_only_the_columns_picker(client_modules):
    got = _run_fairness(client_modules, planner=False, row_count=1, col_count=35)
    assert got['answer'] == 'Most together: 5 sessions'
    assert got['firstLabel'] == 'Person R1 with Person C5: 5'
    assert got['firstTotal'] == '105'
    assert got['heatRows'] == 1 and got['heatCols'] == 30
    assert got['legendCount'] == 1
    assert got['fxLegendCount'] == 0
    assert got['afterKey'] == []
    assert got['capText'] == 'Most together: 1 × 30 of 1 × 35'
    assert got['pickerLabels'] == ['Columns: everyone']
    assert got['rowsPopoverOpened'] is False and got['colsPopoverOpened'] is True


def test_large_exposure_uses_all_pairs_for_summary_and_only_visible_pairs_for_heat(client_modules):
    got = _run_fairness(client_modules, planner=True, row_count=480, col_count=480, hidden_peak=True)
    assert (got['heatRows'], got['heatCols']) == (30, 30)
    assert got['capText'] == 'Most together: 30 × 30 of 480 × 480'
    assert got['folded'] and got['answer'] == 'Most together: 9 sessions'
    assert got['firstLabel'] == 'Person R3 with Person R4: 4'
    assert got['firstHeat'] == 'heat-5' and got['firstTotal'] == '34'
    assert got['expanded'] == 'true'
    assert got['drill']['metric'] == 'pair_exposure'
    assert (got['drill']['person_id'], got['drill']['other_person_id']) == ('r-3', 'r-4')


def test_exposure_with_only_rows_capped_keeps_tie_order(client_modules):
    got = _run_fairness(client_modules, planner=True, row_count=35, col_count=2)
    assert (got['heatRows'], got['heatCols']) == (30, 2)
    assert got['firstLabel'] == 'Person R4 with Person C1: 4'
    assert got['firstTotal'] == '9'


def test_exposure_distinguishes_empty_axes_from_zero_counts(client_modules):
    for cols, message in [(0, 'Nobody to compare'), (1, 'No sessions together')]:
        got = _run_fairness(client_modules, planner=True, row_count=1, col_count=cols)
        assert got['empty'] == message and got['heatRows'] == 0
        assert got['folded'] and got['capText'] == ''


def test_dead_fx_legend_css_rule_is_removed():
    css = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
    assert '.fx-legend' not in css
    assert '.fx-title{' in css
