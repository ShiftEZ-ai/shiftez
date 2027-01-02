"""The settings history in words: what one save changed, as its settings page says it, and never a guess.
1. A value reads as on its page: a choice by its name, a unit, an empty value by its meaning.
2. A weight, a strength, an alert or a time of day says which one, and only what moved.
3. Where the old value was not kept, the row says so.
4. Every field the server can name has a name here.
"""
import json
import subprocess

import pytest

from apps.api.services import settings_history as server
from tests.test_client_settings_footer import FOOTER_DOM


def _run_node(script):
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def words(client_modules, changes):
    script = FOOTER_DOM + f"""
const {{changesInWords}} = await import({json.dumps((client_modules / 'settings_history.js').as_uri())});
console.log(JSON.stringify(changesInWords({json.dumps(changes)})));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def change(section, field, was, now):
    return {'section': section, 'field': field, 'known': True, 'was': was, 'now': now, 'about': None}


@pytest.mark.parametrize('section,field,was,now,said', [
    ('swaps', 'swap_kinds_allowed', ['exchange', 'give'], ['exchange'], ('Exchange, Give away', 'Exchange')),
    ('swaps', 'swap_kinds_allowed', ['exchange'], [], ('Exchange', 'No new swaps')),
    ('swaps', 'swap_open_offers', False, True, ('Off', 'On')),
    ('swaps', 'swap_offer_window_days', 7, 5, ('7 days', '5 days')),
    ('reminders', 'announcement_auto_reminder_days', None, 3, ('No reminders', '3 days')),
    ('reminders', 'cover_alert_lead_hours', [48], [48, 24], None),
    ('department', 'week_start', 0, 6, ('Monday', 'Sunday')),
    ('sign_in_sessions', 'max_hours', None, 12, ('Server default', '12 hours')),
    ('notifications', 'lock_screen_detail', 'event', 'generic', ('Event', 'Generic')),
])
def test_a_value_reads_as_on_its_page(client_modules, section, field, was, now, said):
    [row] = words(client_modules, [change(section, field, was, now)])
    assert row['was'] != row['now']
    if said:
        assert (row['was'], row['now']) == said


def test_a_part_of_a_setting_is_named_and_only_what_moved_is_said(client_modules):
    weight, alert, start, gone = words(client_modules, [
        change('auto_schedule', 'scoring.weights.coverage', 35, 45),
        change('notifications', 'event_defaults.review.push', 'on', 'off'),
        change('times_of_day', 'times_of_day',
               [{'name': 'Morning', 'code': 'M', 'start': '08:00', 'colour': 'sky'}, {'name': 'Night', 'code': 'N', 'start': '20:00', 'colour': 'violet'}],
               [{'name': 'Morning', 'code': 'M', 'start': '08:30', 'colour': 'sky'}])])
    assert (weight['part'], weight['was'], weight['now']) == ('Coverage', '35', '45')
    assert (alert['setting'], alert['part'], alert['was'], alert['now']) == ('Rota review', 'alert', 'On', 'Off')
    assert (start['part'], start['was'], start['now']) == ('Morning', '08:00', '08:30')
    assert (gone['part'], gone['now']) == ('Night', 'Removed')


def test_a_value_that_was_not_kept_is_never_guessed(client_modules):
    unknown = {'known': False, 'was': None, 'now': None, 'about': None}
    said = words(client_modules, [{**unknown, 'section': 'sign_in', 'field': 'client_secret'},
                                  {**unknown, 'section': 'ai_provider', 'field': 'api_key', 'about': 'Synthetic AI'}])
    assert [row.get('said') for row in said] == ['changed', 'changed']
    assert said[1]['setting'] == 'API key Synthetic AI' and not any('was' in row or 'now' in row for row in said)


def test_every_setting_the_server_names_has_its_pages_words(client_modules):
    # The server names a stored group by its parts.
    part = {'scoring': 'scoring.weights.coverage', 'wishes': 'wishes.prefer_off.allowed', 'animation': 'animation.style'}
    fields = [(section, part.get(field, field)) for section, names in server.DEPARTMENT_FIELDS.items() for field in names] + [
        ('organisation', field) for field in server.ORGANISATION_FIELDS]
    # A version that is not valid today is named as a whole.
    whole = words(client_modules, [{'section': section, 'field': section, 'known': False} for section in ('notifications', 'scheduling_groups')])
    assert whole == [{'setting': 'Notification settings', 'said': 'changed'}, {'setting': 'Scheduling settings', 'said': 'changed'}]
    out = words(client_modules, [{'section': section, 'field': field, 'known': False} for section, field in fields])
    # Names that are the field's own words on the page too; the contract never sends the retired objective_order.
    same = {'department_name', 'organisation_name', 'weekend_days', 'swap_kinds_allowed', 'person_label', 'times_of_day', 'stop_by', 'objective_order'}
    unnamed = {field for (_, field), row in zip(fields, out, strict=True)
               if row['setting'] == field.replace('_', ' ').capitalize() and '_' in field}
    assert unnamed - same == set()


def test_a_save_made_in_another_department_names_it(client_modules):
    script = FOOTER_DOM + f"""
const {{placeWords}} = await import({json.dumps((client_modules / 'settings_history.js').as_uri())});
const own={{changes:[{{section:'swaps'}},{{section:'swaps'}},{{section:'reminders'}}]}},near={{changes:[{{section:'branding'}}],department:'Synthetic sibling'}};
console.log(JSON.stringify([placeWords(own,false),placeWords(own,true),placeWords(near,false),placeWords(near,true)]));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    assert json.loads(run.stdout.strip().splitlines()[-1]) == [
        '', 'Swaps · Reminders & alerts', 'from Synthetic sibling', 'from Synthetic sibling · Name and logo']


def test_a_save_without_its_own_version_says_so_where_its_reason_is(client_modules):
    script = FOOTER_DOM + f"""
const {{saveRow}} = await import({json.dumps((client_modules / 'settings_history.js').as_uri())});
const save={{id:'1',at:'2026-01-05T09:00:00Z',actor:'Synthetic Admin',reason:'Synthetic reason',changes:[{{section:'swaps',field:'swap_open_offers',known:true,was:false,now:true}}]}};
const said=e=>saveRow(e,false,null).querySelector('.sh-more').textContent;
console.log(JSON.stringify([said(save),said({{...save,no_restore:true}})]));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    plain, lost = json.loads(run.stdout.strip().splitlines()[-1])
    assert 'restored' not in plain and lost == plain + 'This save can’t be restored: its settings were not found.'


def test_a_save_builds_its_change_list_only_on_first_expansion(client_modules):
    script = FOOTER_DOM + f"""
const {{saveRow}} = await import({json.dumps((client_modules / 'settings_history.js').as_uri())});
""" + r"""
const tags = prefix => [1, 2].map(i => ({label:'T'+i, name:prefix+i}));
const save = {id:'1', at:'2026-01-05T09:00:00Z', actor:'Synthetic Admin', reason:'Synthetic reason', changes:[
  {section:'names', field:'tags', known:true, was:tags('Old'), now:tags('New')},
  {section:'names', field:'ignore_al_prefix', known:true, was:true, now:false}]};
let lists = 0;
const create = document.createElement;
document.createElement = tag => { if (tag === 'dl') lists++; return create(tag); };
const undo = document.createElement('button'), row = saveRow(save, false, undo);
const head = row.querySelector('.sh-row'), more = row.querySelector('.sh-more');
const state = () => [head.getAttribute('aria-expanded'), more.hidden, lists];
const texts = (node, selector) => node.querySelectorAll(selector).map(n => n.textContent);
const closed = state(), summary = head.textContent;
head.focus();
head.click();
const open = state(), list = more.querySelector('.sh-list');
head.click();
const folded = state();
head.click();
const empty = saveRow({...save, changes:[], first:true}, false, null);
empty.querySelector('.sh-row').click();
console.log(JSON.stringify({closed, open, folded, reopened:state(), same:more.firstChild===list,
  stable:document.activeElement===head && head.textContent===summary && row.querySelector('.sh-undo').firstChild===undo,
  chips:texts(head,'.sh-part'), rest:head.querySelector('.sh-rest').textContent,
  labels:texts(list,'dt'), values:texts(list,'dd'), empty:empty.querySelector('.sh-more').textContent}));
process.exit(0);
"""
    got = _run_node(script)
    assert got['closed'] == ['false', True, 0]
    assert got['open'] == got['reopened'] == ['true', False, 1]
    assert got['folded'] == ['false', True, 1]
    assert got['same'] and got['stable']
    assert got['chips'] == ['Old1 ', 'Old2 '] and got['rest'] == '+3 more'
    assert got['labels'] == ['Tags', '', '', '', 'Ignore “Al” at the start of family names']
    assert got['values'] == [
        'Old1 from Kept →  to Removed', 'Old2 from Kept →  to Removed',
        'New1 from None →  to Kept', 'New2 from None →  to Kept', 'from On →  to Off']
    assert got['empty'] == 'Synthetic reason'


def test_open_audit_detail_only_fetches_truncated_entries_and_discards_stale_replies(client_modules):
    """Home's self-approved rows are already complete, while organisation rows may need the scoped detail read."""
    script = FOOTER_DOM + f"""
const {{pathToFileURL}} = await import('node:url');
const {{openAuditDetail}} = await import(pathToFileURL({json.dumps(str(client_modules / 'settings_history.js'))}).href);
globalThis.location = {{hash:'', search:'', pathname:'/'}};
document.body.append(document.createElement('div'));
document.body.lastChild.className = 'shell';
const requests = [], pending = [];
globalThis.fetch = (url, init) => {{
  requests.push(String(url));
  return new Promise(resolve => pending.push(resolve));
}};
const base = {{id:'complete', created_at:'2026-12-28T10:00:00Z', actor_id:'a', actor_display_name:'Synthetic Admin',
  action:'catalogue.create', correlation_id:'complete-correlation', detail:{{changes:[]}}, reason:'complete'}};
await openAuditDetail([base], 'Complete self-approved entry');
const completeRequests = requests.slice();
const older = {{...base, id:'older', correlation_id:'older-correlation', detail:{{input_changes_truncated:true}}}};
const newer = {{...base, id:'newer', correlation_id:'newer-correlation', detail:{{input_changes_truncated:true}}}};
const oldRead = openAuditDetail([older], 'Older organisation entry', 'organisation');
const newRead = openAuditDetail([newer], 'Newer organisation entry', 'organisation');
await Promise.resolve();
const requestedWhilePending = requests.slice();
pending[1]({{ok:true, status:200, headers:new Headers({{'content-type':'application/json'}}), json:async()=>({{...newer, detail:{{changes:[{{field:'week_start', before:0, after:1}}]}}}})}});
await newRead;
pending[0]({{ok:true, status:200, headers:new Headers({{'content-type':'application/json'}}), json:async()=>({{...older, detail:{{changes:[{{field:'week_start', before:0, after:2}}]}}}})}});
await oldRead;
const panels = document.body.all().filter(n => n.classList?.contains('dock-panel'));
console.log(JSON.stringify({{completeRequests, requestedWhilePending, panelText:panels.at(-1)?.textContent||''}}));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    got = json.loads(run.stdout.strip().splitlines()[-1])
    assert got['completeRequests'] == []
    assert got['requestedWhilePending'] == ['/api/audit/older?group=organisation', '/api/audit/newer?group=organisation']
    assert 'Newer organisation entry' in got['panelText']
    assert 'newer-correlation' in got['panelText'] and 'older-correlation' not in got['panelText']


def test_open_audit_detail_failed_read_mounts_retry_without_truncated_changes(client_modules):
    script = FOOTER_DOM + f"""
const {{pathToFileURL}} = await import('node:url');
const {{openAuditDetail}} = await import(pathToFileURL({json.dumps(str(client_modules / 'settings_history.js'))}).href);
globalThis.location = {{hash:'', search:'', pathname:'/'}};
document.body.append(Object.assign(document.createElement('div'), {{className:'shell'}}));
const entry = {{id:'failed', created_at:'2026-12-28T10:00:00Z', actor_id:'a', actor_display_name:'Synthetic Admin',
  action:'settings.update', correlation_id:'failed-correlation', reason:'Synthetic reason', department:'Synthetic department',
  detail:{{input_changes_truncated:true, changes:[{{field:'secret', before:'old', after:'truncated'}}]}}}};
let calls = 0;
globalThis.fetch = async url => {{
  calls++;
  return new Response(JSON.stringify({{error:{{code:'INTERNAL_ERROR',message:'Synthetic outage'}}}}), {{status:500, headers:{{'content-type':'application/json'}}}});
}};
await openAuditDetail([entry], 'Failed audit entry', 'organisation');
const panel = document.querySelector('.dock-panel');
const retry = [...panel.querySelectorAll('button')].find(b => b.textContent.includes('Retry'));
console.log(JSON.stringify({{calls, hasNotice:!!panel.querySelector('.read-failed'), hasRetry:!!retry,
  hasTruncated:panel.textContent.includes('truncated'), panelText:panel.textContent}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got['calls'] == 1
    assert got['hasNotice'] and got['hasRetry']
    assert not got['hasTruncated']
    assert 'Failed audit entry' in got['panelText']


def test_open_audit_detail_retry_renders_full_entry(client_modules):
    script = FOOTER_DOM + f"""
const {{pathToFileURL}} = await import('node:url');
const {{openAuditDetail}} = await import(pathToFileURL({json.dumps(str(client_modules / 'settings_history.js'))}).href);
globalThis.location = {{hash:'', search:'', pathname:'/'}};
document.body.append(Object.assign(document.createElement('div'), {{className:'shell'}}));
const entry = {{id:'retry', created_at:'2026-12-28T10:00:00Z', actor_id:'a', actor_display_name:'Synthetic Admin',
  action:'settings.update', correlation_id:'retry-correlation', detail:{{input_changes_truncated:true}}}};
let calls = 0;
globalThis.fetch = async () => calls++ === 0
  ? new Response(JSON.stringify({{error:{{code:'INTERNAL_ERROR',message:'Synthetic outage'}}}}), {{status:500}})
  : new Response(JSON.stringify({{...entry, detail:{{changes:[{{field:'week_start', before:0, after:6}}]}}}}), {{status:200, headers:{{'content-type':'application/json'}}}});
await openAuditDetail([entry], 'Retryable audit entry', 'organisation');
const retry = document.querySelector('.read-failed button');
retry.click = () => retry.dispatchEvent(new Event('click', {{bubbles:true}}));
retry.click();
if(calls===1) await openAuditDetail([entry], 'Retryable audit entry', 'organisation');
for(let i=0;i<5;i++) await Promise.resolve();
const panel = document.querySelector('.dock-panel');
console.log(JSON.stringify({{calls, hasNotice:!!panel.querySelector('.read-failed'), hasChange:panel.textContent.includes('Week starts'),
  hasFullValue:panel.textContent.includes('Sunday'), panelText:panel.textContent}}));
process.exit(0);
"""
    got = _run_node(script)
    assert got['calls'] == 2
    assert not got['hasNotice']
    assert got['panelText'].count('retry-correlation') == 1
    assert 'truncated' not in got['panelText']


def test_open_audit_detail_stale_failed_read_is_ignored(client_modules):
    script = FOOTER_DOM + f"""
const {{pathToFileURL}} = await import('node:url');
const {{openAuditDetail}} = await import(pathToFileURL({json.dumps(str(client_modules / 'settings_history.js'))}).href);
globalThis.location = {{hash:'', search:'', pathname:'/'}};
document.body.append(Object.assign(document.createElement('div'), {{className:'shell'}}));
const base = {{created_at:'2026-12-28T10:00:00Z', actor_id:'a', actor_display_name:'Synthetic Admin', action:'settings.update'}};
const older = {{...base, id:'stale', correlation_id:'stale-correlation', detail:{{input_changes_truncated:true}}}};
const newer = {{...base, id:'current', correlation_id:'current-correlation', detail:{{input_changes_truncated:true}}}};
const pending = [];
globalThis.fetch = url => new Promise(resolve => pending.push({{url:String(url), resolve}}));
const oldRead = openAuditDetail([older], 'Stale entry', 'organisation');
const newRead = openAuditDetail([newer], 'Current entry', 'organisation');
await Promise.resolve();
pending[1].resolve(new Response(JSON.stringify({{...newer, detail:{{changes:[{{field:'week_start', before:0, after:6}}]}}}}), {{status:200, headers:{{'content-type':'application/json'}}}}));
await newRead;
pending[0].resolve(new Response(JSON.stringify({{error:{{code:'INTERNAL_ERROR',message:'Synthetic outage'}}}}), {{status:500}}));
await oldRead;
const panel = document.querySelector('.dock-panel');
console.log(JSON.stringify({{hasNotice:!!panel.querySelector('.read-failed'), panelText:panel.textContent}}));
process.exit(0);
"""
    got = _run_node(script)
    assert not got['hasNotice']
    assert 'Current entry' in got['panelText'] and 'current-correlation' in got['panelText']
    assert 'Stale entry' not in got['panelText'] and 'stale-correlation' not in got['panelText']
