"""Bulk change form copy: the Change step shows the change list, reason and Preview button without the redundant
'Everything else keeps its current value.' helper sentence (Preview already lists each change one by one)."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def test_bulk_change_form_omits_redundant_helper_sentence(client_modules):
    script = (
        FORM_DOM
        + r"""
globalThis.window=Object.assign(new EventTarget(),{
  setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0,
  matchMedia:()=>({matches:false,addEventListener(){}}),
});
globalThis.matchMedia=globalThis.window.matchMedia;
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();
  return baseMatches.call(this,p);});};
N.prototype.replaceWith=function(...ns){if(!this.parentElement)return;this.before(...ns);this.remove();};
globalThis.fetch=path=>String(path).includes('/api/bulk/settings')
  ?Promise.resolve(json({settings:{bulk_direct_max:0}}))
  :Promise.resolve(json({}));

const {setBulkContext}=await import(BULK_URL);
const {openChange}=await import(BULK_CHANGE_URL);
setBulkContext({
  conditionFields:()=>[],
  choices:()=>undefined,
  permits:()=>true,
  labelOf:(_,id)=>id,
});

openChange({
  collection:'people',
  noun:['person','people'],
  ids:['p-1','p-2'],
});
await settle();

const panel=document.querySelector('.dock-panel');
const form=panel?.querySelector('form.bulk-form');
const foot=form?.querySelector('.bulk-foot');
const buttons=(form?.querySelectorAll('button')||[]).map(b=>b.textContent.trim());
const labels=(form?.querySelectorAll('label')||[]).map(l=>l.textContent.trim());
const keepNodes=form?.querySelectorAll('.bulk-keep')||[];
const out={
  hasForm:!!form,
  heading:form?.querySelector('h3')?.textContent?.trim()||'',
  hasChangeList:!!form?.querySelector('.bulk-changes'),
  hasAddButton:buttons.includes('+ Add another change'),
  hasReasonLabel:labels.some(t=>t==='Reason'),
  hasReasonInput:!!form?.querySelector('textarea'),
  primaryButton:foot?.querySelector('button.primary')?.textContent?.trim()||'',
  keepCount:keepNodes.length,
  panelText:panel?.textContent||'',
  failures,
};
console.log(JSON.stringify(out));
process.exit(0);
""".replace('BULK_URL', json.dumps((client_modules / 'bulk.js').as_uri())).replace(
            'BULK_CHANGE_URL', json.dumps((client_modules / 'bulk_change.js').as_uri())
        )
    )
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got['failures'] == [], got
    assert got['hasForm'] is True, got
    assert got['heading'] == 'Change', got
    assert got['hasChangeList'] is True, got
    assert got['hasAddButton'] is True, got
    assert got['hasReasonLabel'] is True and got['hasReasonInput'] is True, got
    assert got['primaryButton'] == 'Preview →', got
    assert got['keepCount'] == 0, got
    assert 'Everything else keeps its current value.' not in got['panelText'], got
