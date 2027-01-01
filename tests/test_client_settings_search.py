"""Finding a setting, and every address that ever opened one:
1. The search index is read from the definitions the pages draw from, and answers plain words, not only names.
2. The areas hold every section once, few of them, with no catch-all and no section of one control.
3. Department settings' old tabs, as a path or a query, open where their settings are now.
"""
import json
import subprocess

import pytest


def node(client_modules, body):
    url = lambda name: json.dumps((client_modules / name).as_uri())
    script = f"""
import {{SETTINGS, settingsOf}} from {url('settings_defs.js')};
import {{CONFIG_KINDS, CONFIG_GROUPS, AREA_ICONS}} from {url('config_kinds.js')};
import {{searchSettings, settingsIndex}} from {url('settings_search.js')};
import {{parseRoute, routeHash}} from {url('routes.js')};
const kinds = CONFIG_GROUPS.flatMap(([, list]) => list), index = settingsIndex(kinds);
const out = {{}};
{body}
console.log(JSON.stringify(out));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


ANSWERS = {
    'how long can people stay signed in': 'max_hours', 'log out after inactivity': 'idle_minutes', 'time zone': 'timezone',
    'hide leave reasons': 'leave_reason_display', 'phone without internet': 'offline_duties_ttl_hours', 'smallest print size': 'print_min_scale',
    'who approves swaps': 'swap_review_route_id', 'trade duties': 'swap_kinds_allowed', 'short staffed warning': 'cover_alert_lead_hours',
    'unread announcement reminder': 'announcement_auto_reminder_days', 'second person to delete a rule': 'policy_retire_approvals_required',
    'ai assistant': 'agent_access_enabled', 'sso': 'institutional_enabled', 'logo': 'emblem', 'event horizon': 'event_horizon_days',
    'Swap offer open for': 'swap_offer_window_days', 'push notifications': 'push_enabled', 'weekend': 'weekend_days',
    'surname prefix': 'name_particles', 'hours between reminders': 'announcement_reminder_interval_hours',
}


def test_plain_words_find_the_setting(client_modules):
    out = node(client_modules, f"""
for (const q of {json.dumps(list(ANSWERS))}) out[q] = searchSettings(index, q).slice(0, 3).map(f => f.key || f.kind);
""")
    missed = {q: out[q] for q, key in ANSWERS.items() if key not in out[q]}
    assert not missed


def test_the_best_answer_comes_first(client_modules):
    out = node(client_modules, """
for (const q of ['who approves', 'how long can people stay signed in', 'push notifications', 'swap', 'print']) out[q] = searchSettings(index, q)[0]?.key || searchSettings(index, q)[0]?.kind;
""")
    assert out == {'who approves': 'swap_review_route_id', 'how long can people stay signed in': 'max_hours', 'push notifications': out['push notifications'],
                   'swap': 'swaps', 'print': 'print_min_scale'}
    assert out['push notifications'] in ('notifications', 'push_enabled')


def test_sections_are_found_by_what_they_hold(client_modules):
    out = node(client_modules, """
for (const q of ['bank holiday', 'clinic opening', 'scoring weights', 'grade', 'pager', 'api key']) out[q] = searchSettings(index, q)[0]?.kind;
out.nothing = searchSettings(index, 'zzzz').length;
out.filler = searchSettings(index, 'how do I change the').length;
""")
    assert out == {'bank holiday': 'date_sets', 'clinic opening': 'operating_calendars', 'scoring weights': 'auto_schedule', 'grade': 'categories',
                   'pager': 'contact_types', 'api key': 'ai_provider', 'nothing': 0, 'filler': out['filler']}


def test_every_defined_setting_is_in_the_index_and_found_by_its_name(client_modules):
    out = node(client_modules, """
out.unknown = Object.keys(SETTINGS).filter(k => !kinds.includes(k));
out.lost = Object.keys(SETTINGS).flatMap(kind => settingsOf(kind).filter(([key, d]) =>
  !searchSettings(index, d.label).slice(0, 3).some(f => f.kind === kind && f.key === key)).map(([key]) => key));
""")
    assert out == {'unknown': [], 'lost': []}


def test_few_areas_hold_every_section_once(client_modules):
    out = node(client_modules, """
out.areas = CONFIG_GROUPS.map(([name, list]) => [name, list.length]);
out.twice = kinds.length - new Set(kinds).size;
out.ungrouped = Object.entries(CONFIG_KINDS).filter(([, k]) => k.settings && !k.group).map(([k]) => k);
out.iconless = CONFIG_GROUPS.map(([name]) => name).filter(name => name !== 'Start' && !AREA_ICONS[name]);
out.words = Object.values(CONFIG_KINDS).map(k => k.label);
out.single = ['department', 'swaps', 'changes', 'reminders', 'ai', 'display', 'sign_in_sessions'].filter(k => settingsOf(k).length < 2);
out.addresses = kinds.map(k => CONFIG_KINDS[k].address || k);
""")
    assert out['areas'][0] == ['Start', 1] and len(out['areas']) <= 8
    assert (out['twice'], out['ungrouped'], out['iconless'], out['single']) == (0, [], [], [])
    assert not {'Advanced', 'Other', 'Miscellaneous'} & set(out['words'])
    assert len(out['addresses']) == len(set(out['addresses']))


# Every Configuration address before the regrouping, by section and by list name.
OLD = ['setup', 'assignment_types', 'recurring_series', 'operating_calendars', 'opening-hours', 'scheduling_groups', 'scheduling-groups', 'times_of_day',
       'times-of-day', 'resource_pools', 'locations', 'location_types', 'services', 'categories', 'capabilities', 'leave_types', 'contact_types',
       'names', 'tags', 'date_sets', 'holidays', 'department', 'notifications', 'auto_schedule', 'integrations', 'sign_in', 'sign-in',
       'connected_agents', 'connected-agents', 'ai_provider', 'ai-provider', 'branding', 'name-and-logo', 'department_content', 'announcements',
       'event_types', 'event-types']


def test_every_old_section_address_still_opens_a_section(client_modules):
    out = node(client_modules, f"""
const {{kindAt}} = await import({json.dumps((client_modules / 'config_kinds.js').as_uri())});
out.lost = {json.dumps(OLD)}.filter(a => {{ const r = parseRoute('#configuration/' + a); return r.page !== 'configuration' || !kinds.includes(kindAt(r.parts[0])); }});
out.kept = routeHash('configuration', parseRoute('#configuration/auto_schedule?tab=score&draft=x').parts, parseRoute('#configuration/auto_schedule?tab=score&draft=x').query);
""")
    assert out == {'lost': [], 'kept': '#configuration/auto_schedule?tab=score&draft=x'}


@pytest.mark.parametrize('tab,section', [('general', 'department'), ('swaps', 'swaps'), ('announcements', 'reminders'),
                                         ('governance', 'approvals-and-bulk-changes'), ('agents', 'ai-and-agents'), ('advanced', 'reminders')])
def test_old_department_tabs_open_where_their_settings_went(client_modules, tab, section):
    out = node(client_modules, f"""
const say = r => routeHash(r.page, r.parts, r.query);
out.path = say(parseRoute('#configuration/department/{tab}'));
out.query = say(parseRoute('#configuration/department?tab={tab}&setting=x'));
""")
    assert out == {'path': f'#configuration/{section}', 'query': f'#configuration/{section}?setting=x'}


def test_a_record_link_and_an_unknown_tab_are_left_alone(client_modules):
    out = node(client_modules, """
const say = r => routeHash(r.page, r.parts, r.query);
out.record = say(parseRoute('#configuration/locations?open=abc'));
out.unknown = say(parseRoute('#configuration/department?tab=nowhere'));
out.setup = say(parseRoute('#setup'));
""")
    assert out == {'record': '#configuration/locations?open=abc', 'unknown': '#configuration/department?tab=nowhere', 'setup': '#configuration/setup'}


def test_admin_search_indexes_the_rendered_controls_without_building_them(client_modules):
    from .test_client_app_fragments import cut, node as run
    from .test_client_form_answers import FORM_DOM

    lookup = cut((client_modules / 'app.js').read_text(), r'\n(let autoFound = null;\nfunction foundSettings\(\).*?\n\})\n')
    got = run(FORM_DOM + f"const base={json.dumps(client_modules.as_uri() + '/')};" + lookup + """
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
for (const name of ['settings_search', 'wishes', 'generation_options']) Object.assign(globalThis, await import(base + name + '.js'));
let admin = true, elements = 0, observers = 0;
const configSections = () => ['auto_schedule'], CAPABILITY = {ADMIN:'admin'}, permits = () => admin;
globalThis.IntersectionObserver = class { constructor(){ observers++; } observe(){} };
const create = document.createElement;
document.createElement = tag => { elements++; return create(tag); };
const index = foundSettings(), custom = index.filter(f => f.key.startsWith(f.tab + ':'));
const again = foundSettings();
admin = false;
const restricted = foundSettings().map(f => f.key);
const counts = {elements, observers};
const wishes = wishTypeSettingsFields().panel, animation = animationFields(animationSettings(), () => {}).root;
const rendered = Object.entries({preferences:wishes, animation}).flatMap(([tab, panel]) =>
  panel.querySelectorAll('input,select').map(control => {
    const label = control.getAttribute('aria-label') || (control.closest('label') || control.closest('.field').querySelector('label')).textContent;
    const legend = control.closest('fieldset').querySelector('legend');
    return {kind:'auto_schedule', key:tab + ':' + label, label, tab, group:legend.textContent, words:legend.querySelector('[data-help]')?.dataset.tip || ''};
  }));
console.log(JSON.stringify({counts, restricted, custom, rendered, cached:custom.every(f => again.includes(f)),
  style:searchSettings(index, 'style').map(f => f.key), repeats:searchSettings(index, 'weekly repeat').map(f => f.key)}));
process.exit(0);
""")
    assert got['counts'] == {'elements': 0, 'observers': 0}
    assert got['restricted'] == [''] and got['cached']
    assert len(got['custom']) == 31
    assert got['custom'] == got['rendered']
    assert got['style'] == ['animation:Style', 'animation:Big move style', 'animation:Small change style']
    assert len(got['repeats']) == 4 and got['repeats'][0] == 'preferences:Day off may repeat weekly'
