"""The compiled picker never applies an answer for a session day the form has left."""
from .test_client_autoschedule_live import CLICKS, FAKE_DOM, node

# A failed read is dom.ts readFailed(): its Retry goes in after the message's first node. The skeleton's own timers would
# keep Node running past the read, so each script exits once it has printed.
NOTE_DOM = (r"Object.defineProperty(N.prototype,'firstChild',{get(){return this.kids[0]||null;}});"
            r"document.body=new N('body');"
            r"Object.defineProperty(N.prototype,'isConnected',{get(){let n=this;while(n.parentElement)n=n.parentElement;return n===document.body;}});"
            r"N.prototype.after=function(...ns){const p=this.parentElement;"
            r"for(const n of ns.reverse()){if(typeof n==='string')continue;n.remove();n.parentElement=p;p.kids.splice(p.kids.indexOf(this)+1,0,n);}};"
            r"globalThis.MutationObserver=class{observe(){}disconnect(){}};")


def test_people_picker_discards_a_late_answer_for_the_previous_day(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + (
        "const reads=[];globalThis.fetch=(url,{signal})=>new Promise(resolve=>{"
        "reads.push({day:new URLSearchParams(url.split('?')[1]).get('day'),signal,resolve});});"
        "const scope=m.peoplePickerScope('workspace');"
        "const first=scope.load('2026-10-05'),second=scope.load('2026-10-06');"
        "const saveReady=day=>{try{scope.requireReady(day);return true;}catch{return false;}};"
        "const pending=[scope.ready('2026-10-06'),saveReady('2026-10-06')];"
        "const respond=read=>read.resolve(new Response(JSON.stringify({people:[],sharing:false,has_more:false})));"
        "respond(reads[1]);await second;"
        "respond(reads[0]);await first;"
        "console.log(JSON.stringify({days:reads.map(read=>read.day),aborted:reads[0].signal.aborted,"
        "pending,current:[scope.ready('2026-10-06'),saveReady('2026-10-06')],"
        "stale:[scope.ready('2026-10-05'),saveReady('2026-10-05')]}));process.exit(0);"))
    assert result == {'days': ['2026-10-05', '2026-10-06'], 'aborted': True,
                      'pending': [False, False], 'current': [True, True], 'stale': [False, False]}


def test_retrying_a_failed_people_list_lets_the_form_check_its_draft_again(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + (
        "let fail=true;const reads=[];globalThis.fetch=url=>{reads.push(url);return fail?Promise.reject(new TypeError('offline'))"
        ":Promise.resolve(new Response(JSON.stringify({people:[],sharing:false,has_more:false})));};"
        "let settled=0;const scope=m.peoplePickerScope('workspace',undefined,undefined,()=>settled++);"
        "await scope.load('2026-10-06');const failed=[settled,scope.ready('2026-10-06')];"
        "document.body.append(scope.status);"
        "const retry=scope.status.querySelector('.read-failed').kids.find(k=>k.tag==='button');fail=false;retry.click();"
        "await scope.pending();"
        "console.log(JSON.stringify({failed,retried:[settled,scope.ready('2026-10-06')],reads:reads.length}));process.exit(0);"))
    assert result == {'failed': [1, False], 'retried': [2, True], 'reads': 2}


def test_a_saved_person_found_by_search_stays_choosable_after_picking_someone_else(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + (
        "const people=[{id:'saved',name:'Synthetic Saved',ambiguous:false},{id:'twin',name:'Synthetic Twin',ambiguous:true},"
        "{id:'saved-twin',name:'Synthetic Twin',ambiguous:true}];"
        "const pick=saved=>m.searchChoices(people,saved).map(c=>[c.value,c.disabled]);"
        "console.log(JSON.stringify({saved:pick('saved'),savedTwin:pick('saved-twin'),none:pick(undefined)}));"))
    assert result == {'saved': [['saved', False], ['twin', True], ['saved-twin', True]],
                      'savedTwin': [['saved', False], ['twin', True], ['saved-twin', False]],
                      'none': [['saved', False], ['twin', True], ['saved-twin', True]]}


def test_the_people_list_retry_is_named_for_the_people_list(client_modules):
    """Several reads can fail on one form, so the picker's Retry names its read the way other read-failure notes do."""
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + (
        "globalThis.fetch=()=>Promise.reject(new TypeError('offline'));"
        "const scope=m.peoplePickerScope('workspace');await scope.load('2026-10-06');"
        "const retry=scope.status.querySelector('.read-failed').kids.find(k=>k.tag==='button');"
        "console.log(JSON.stringify({text:retry.textContent,name:retry.getAttribute('aria-label')}));process.exit(0);"))
    assert result == {'text': 'Retry', 'name': 'Retry loading the people list'}


SELECT_DOM = (
    r"globalThis.HTMLSelectElement=class extends N{};"
    r"globalThis.HTMLOptionElement=class extends N{constructor(text='',value=''){super('option');this.textContent=text;this.label=text;this.value=String(value);}};"
    r"globalThis.HTMLOptGroupElement=class extends N{};"
    r"globalThis.Option=globalThis.HTMLOptionElement;"
    r"const origCreate=document.createElement;"
    r"document.createElement=t=>{if(t==='select')return new HTMLSelectElement('select');"
    r"if(t==='option')return new HTMLOptionElement();if(t==='optgroup')return new HTMLOptGroupElement('optgroup');return origCreate(t);};"
    r"Object.defineProperty(HTMLSelectElement.prototype,'options',{get(){return this.kids.filter(k=>k.tag==='option');}});"
    r"Object.defineProperty(HTMLSelectElement.prototype,'selectedOptions',{get(){return this.options.filter(o=>o.value===this.value).slice(0,1);}});"
    r"HTMLSelectElement.prototype.add=function(o){this.append(o);};"
    r"HTMLSelectElement.prototype.prepend=function(o){o.remove();o.parentElement=this;this.kids.unshift(o);};"
    r"N.prototype.dispatchEvent=function(e){for(const f of this.on?.[e.type]||[])f({target:this});};"
)


def test_client_search_minimum_agrees_with_server_and_skips_short_fetches(client_modules):
    import json
    from apps.api.services.search import picker_search_ready, picker_search_terms

    samples = [
        '', ' ', '\u00a0', 'a', 'A', 'a a', 'a A', 'd\u00a0D d', 'e\u0301 \u00e9', '\u0130',
        'q\u0308 q\u0308', 'a.', 'a .', 'a. a', 'a, A', 'a-a', '(a) A!', '--', '%%',
        'Di', 'a b', 'A. B.', 'Dr.', 'Caf\u00e9', 'Cafe\u0301', 'Same  same',
    ]
    picker_js = json.dumps((client_modules / 'picker.js').as_uri())
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + (
        f"const samples={json.dumps(samples)};"
        "const clientReady=Object.fromEntries(samples.map(q=>[q,m.meetsSearchMinimum(q)]));"
        "const fetched=[];"
        "globalThis.fetch=url=>{fetched.push(url);const q=new URLSearchParams(url.split('?')[1]).get('q')||'';"
        "return Promise.resolve(new Response(JSON.stringify({people:q?[{id:'r1',name:'Synthetic Discovery',ambiguous:false}]:"
        "[{id:'l1',name:'Synthetic Local'}],sharing:true,has_more:false})));};"
        "const scope=m.peoplePickerScope('workspace');const field=scope.picker('Participant');"
        "await scope.load('2026-10-06');"
        "const picker=await import(" + picker_js + ");"
        "const lookup=picker.lookupFor(field.input);"
        "const shortResults={};for(const q of ['a','a a','a A','a, A','\\u0130','a .']){shortResults[q]=await lookup(q);}"
        "const valid=await lookup('Di');"
        "console.log(JSON.stringify({clientReady,fetched,shortResults,valid}));process.exit(0);"))
    expected_ready = {q: picker_search_ready(picker_search_terms(q)) for q in samples}
    assert result['clientReady'] == expected_ready
    assert all(r == {'choices': [], 'more': False} for r in result['shortResults'].values())
    assert [u for u in result['fetched'] if 'q=' in u] == ['/api/people-picker?offset=0&workspace_id=workspace&day=2026-10-06&q=Di']
    assert [c['value'] for c in result['valid']['choices']] == ['r1']


def test_open_session_form_can_search_and_restore_saved_nonmember(client_modules):
    import json

    picker_js = json.dumps((client_modules / 'picker.js').as_uri())
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + (
        f"const picker=await import({picker_js});"
        "async function scenario(sharing,remote){"
        "  const calls=[];"
        "  globalThis.fetch=url=>{calls.push(url);const p=new URLSearchParams(url.split('?')[1]);const q=p.get('q')||'';"
        "    if(!q)return Promise.resolve(new Response(JSON.stringify({people:[{id:'l1',name:'Synthetic Local'}],"
        "      sharing,has_more:false,saved_people:{'saved-former':'Synthetic Former Member','saved-twin':'Synthetic Twin'}})));"
        "    return Promise.resolve(new Response(JSON.stringify({people:remote(q),sharing,has_more:false})));};"
        "  let slotActive=true;"
        "  const scope=m.peoplePickerScope('ws',undefined,'shift-1');"
        "  const former=scope.picker('Participant',{value:'saved-former',saved:{value:'saved-former',label:'Unavailable record'}});"
        "  const sup=scope.picker('Named supervisor',{value:'saved-twin',saved:{value:'saved-twin',label:'Unavailable record'},"
        "    required:false,savedActive:()=>slotActive});"
        "  const outsider=scope.picker('Other',{value:'foreign',saved:{value:'foreign',label:'Foreign Person'}});"
        "  await scope.load('2026-10-06');"
        # Temporarily pick local member in both fields (removing saved search-only option as picker.ts does).
        "  for(const f of [former,sup]){for(const o of [...f.input.options])if(o.dataset.searchOnly!==undefined)o.remove();"
        "    f.input.value='l1';f.input.dispatchEvent({type:'change'});}"
        "  const formerLookup=picker.lookupFor(former.input);"
        "  const formerShort=await formerLookup('a A');"
        "  const formerMiss=await formerLookup('Nobody');"
        "  const formerHit=await formerLookup('Former');"
        "  const supHitWhileActive=await picker.lookupFor(sup.input)('Twin');"
        "  slotActive=false;"
        "  const supLookupWhenChanged=picker.lookupFor(sup.input);"
        "  const supHitWhenChanged=supLookupWhenChanged?await supLookupWhenChanged('Twin'):null;"
        "  const outsiderLookup=picker.lookupFor(outsider.input);"
        "  const outsiderHit=outsiderLookup?await outsiderLookup('Foreign'):null;"
        # Restore former nonmember into the <select> and verify the membership warning returns.
        "  const opt=new Option(formerHit.choices[0].label,formerHit.choices[0].value);opt.dataset.searchOnly='';"
        "  former.input.add(opt);former.input.value=opt.value;former.input.dispatchEvent({type:'change'});"
        "  const warning=former.wrap.kids.find(k=>k.tag==='small').textContent;"
        "  return {searchCalls:calls.filter(u=>u.includes('q=')),formerShort,formerMiss,formerHit,"
        "    supHitWhileActive,supHitWhenChanged,outsiderHit,warning};"
        "}"
        "const sharingOn=await scenario(true,q=>q==='Twin'?[{id:'saved-twin',name:'Synthetic Twin',ambiguous:true},"
        "{id:'other-twin',name:'Synthetic Twin',ambiguous:true}]:[]);"
        "const sharingOff=await scenario(false,()=>[{id:'leak',name:'Should Not Fetch',ambiguous:false}]);"
        "console.log(JSON.stringify({sharingOn,sharingOff}));process.exit(0);"))

    on = result['sharingOn']
    assert on['formerShort'] == {'choices': [], 'more': False}
    assert on['formerMiss'] == {'choices': [], 'more': False}
    assert [(c['value'], c['label'], c['disabled']) for c in on['formerHit']['choices']] == [
        ('saved-former', 'Synthetic Former Member', False)]
    assert [(c['value'], c['disabled']) for c in on['supHitWhileActive']['choices']] == [
        ('saved-twin', False), ('other-twin', True)]
    # Once the row's participant changed (slotActive=False), saved-twin is no longer exempted from ambiguity.
    assert [(c['value'], c['disabled']) for c in on['supHitWhenChanged']['choices']] == [
        ('saved-twin', True), ('other-twin', True)]
    # A person absent from server saved_people (e.g., outside org) is never offered.
    assert on['outsiderHit'] == {'choices': [], 'more': False}
    assert 'Not a current department member on Tue 6 Oct 2026.' in on['warning']

    off = result['sharingOff']
    assert off['searchCalls'] == []  # Sharing off: never fires remote search requests.
    assert off['formerShort'] == {'choices': [], 'more': False}
    assert off['formerMiss'] == {'choices': [], 'more': False}
    assert [(c['value'], c['label'], c['disabled']) for c in off['formerHit']['choices']] == [
        ('saved-former', 'Synthetic Former Member', False)]
    assert [(c['value'], c['disabled']) for c in off['supHitWhileActive']['choices']] == [('saved-twin', False)]
    # Once the row's participant changed with sharing off, no lookup is offered at all.
    assert off['supHitWhenChanged'] is None
    assert off['outsiderHit'] is None
    assert 'Not a current department member on Tue 6 Oct 2026.' in off['warning']
