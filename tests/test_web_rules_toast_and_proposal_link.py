"""Toast placement above view keys/final rows and direct rule-proposal toast links (fast, no browser)."""
from datetime import date
import json
import re
import subprocess
from pathlib import Path

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one


ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')


def _cut(source: str, pattern: str) -> str:
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times'
    return found[0]


def _node(script: str):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_toast_tray_and_rules_scroll_clearance_css_rules():
    """CSS keeps #toast-tray clear of the footer and sticky key across desktop/phone, resets inside dialogs,
    and reserves --toast-clearance bottom scroll space so the final Rules row remains reachable."""
    assert (
        '#toast-tray{position:fixed;right:20px;'
        'bottom:max(20px,calc(var(--status-footer-height,0px) + var(--sticky-key-height,0px) + 8px));'
        'width:min(420px,calc(100% - 40px));z-index:2600;display:flex;flex-direction:column;gap:var(--space-2)}'
    ) in CSS
    assert 'dialog #toast-tray{bottom:20px}' in CSS
    assert (
        '@media(max-width:720px){#toast-tray{right:12px;'
        'bottom:max(calc(12px + env(safe-area-inset-bottom,0px)),'
        'calc(var(--status-footer-height,0px) + var(--sticky-key-height,0px) + 8px));'
        'width:calc(100% - 24px)}dialog #toast-tray{bottom:calc(12px + env(safe-area-inset-bottom,0px))}}'
    ) in CSS
    assert (
        '.page-contained .rt-body>.rt-scroll{'
        'min-height:0;max-height:none;overflow-anchor:none;'
        'padding-bottom:var(--toast-clearance,var(--space-0));'
        'scroll-padding-bottom:var(--toast-clearance,var(--space-0))}'
    ) in CSS
    assert (
        '#main.page-contained:not(:has(>div>div>:is(.rc-waiting,.rl-sec,.notice)))'
        '>div>div>[data-table=rule-line-db]>.dt-body>.table-scroll{'
        'min-height:0;max-height:none;'
        'padding-bottom:var(--toast-clearance,var(--space-0));'
        'scroll-padding-bottom:var(--toast-clearance,var(--space-0))}'
    ) in CSS
    assert (
        '.page.page-contained:where(:has(>div>div>:is(.rc-waiting,.rl-sec,.notice)))'
        ':where(:has(.rt,[data-table=rule-line-db])){'
        'padding-bottom:calc(var(--space-10) + var(--toast-clearance,var(--space-0)))}'
    ) in CSS
    assert 'var(--toast-clearance,0px)' in CSS


def test_stack_toasts_lifts_above_rules_legend_and_publishes_scroll_clearance(client_modules):
    """Compiled dom.js stackToasts clears the Rules legend (.view-legend), ignores non-overlapping or
    panel-owned legends, and publishes/clears --toast-clearance for bottom scroll reachability."""
    dom = (client_modules / 'dom.js').read_text(encoding='utf-8')
    stack = _cut(dom, r'\n(function stackToasts\(tray\) \{.*?\n\})\n')
    got = _node(r"""
const pressing = () => false, makeRoom = () => {};  // no button is held down; the room has its own browser test
function makeStyle() {
  const map = new Map();
  return {
    setProperty(k, v) { if (v === '' || v == null) map.delete(k); else map.set(k, String(v)); },
    removeProperty(k) { map.delete(k); },
    getPropertyValue(k) { return map.get(k) || ''; },
    dump() { return Object.fromEntries(map); },
  };
}
function makeBox({rect, closestMap = {}, rects = 1, parent = null, hidden = false, classes = [], children = []} = {}) {
  const style = makeStyle();
  return {
    style,
    hidden,
    parentElement: parent,
    children,
    dataset: {},
    classList: { contains: c => classes.includes(c) },
    contains: () => false,
    remove() {},
    closest(sel) {
      for (const [k, v] of Object.entries(closestMap)) if (sel.includes(k) && v) return v;
      return null;
    },
    getClientRects() { return Array.from({length: rects}); },
    getBoundingClientRect() { return rect; },
  };
}
""" + stack + r"""
function runCase({innerWidth, innerHeight, phone, inDialog, footer, legends, panels = [], toasts = 1, trayHeight = 56}) {
  globalThis.innerWidth = innerWidth;
  globalThis.innerHeight = innerHeight;
  globalThis.phoneQuery = { matches: phone };
  const rootStyle = makeStyle();
  const host = {
    querySelector: () => null,
    querySelectorAll(sel) {
      if (sel.includes('.view-legend')) return legends;
      if (sel.includes('.app-footer')) return footer ? [footer] : [];
      return [];
    },
  };
  const body = inDialog ? {} : host;
  globalThis.document = {
    body,
    activeElement: null,
    documentElement: { style: rootStyle },
    querySelectorAll(sel) {
      if (sel.includes('.side-panel')) return panels;
      return [];
    },
  };
  const children = Array.from({length: toasts}, () => makeBox({rect: {top: 0, bottom: 56, left: 0, right: 400, height: 56}}));
  const tray = makeBox({rect: {top: 0, bottom: trayHeight, left: 0, right: 400, height: trayHeight}, parent: host, children});
  stackToasts(tray);
  return { tray: tray.style.dump(), clearance: rootStyle.getPropertyValue('scroll-padding-bottom').replace(/^calc\(var\(--scroll-pad-bottom\) \+ (.*)\)$/, '$1') };
}

const desktopRules = runCase({
  innerWidth: 1440, innerHeight: 900, phone: false, inDialog: false,
  footer: makeBox({rect: {top: 864, bottom: 900, left: 0, right: 1440, height: 36}}),
  legends: [makeBox({rect: {top: 816, bottom: 848, left: 72, right: 1412, height: 32}})],
});
const phoneRules = runCase({
  innerWidth: 390, innerHeight: 844, phone: true, inDialog: false,
  footer: makeBox({rect: {top: 799, bottom: 844, left: 0, right: 390, height: 45}}),
  legends: [makeBox({rect: {top: 738, bottom: 783, left: 12, right: 378, height: 45}})],
});
const shortPageLegend = runCase({
  innerWidth: 1440, innerHeight: 900, phone: false, inDialog: false,
  footer: makeBox({rect: {top: 864, bottom: 900, left: 0, right: 1440, height: 36}}),
  legends: [makeBox({rect: {top: 500, bottom: 532, left: 72, right: 1412, height: 32}})],
});
const panelOwnedLegend = runCase({
  innerWidth: 1440, innerHeight: 900, phone: false, inDialog: false,
  footer: makeBox({rect: {top: 864, bottom: 900, left: 0, right: 1440, height: 36}}),
  panels: [makeBox({rect: {top: 56, bottom: 864, left: 960, right: 1440, height: 808}})],
  legends: [makeBox({rect: {top: 816, bottom: 848, left: 970, right: 1430, height: 32}})],
});
const popoverLegend = runCase({
  innerWidth: 1440, innerHeight: 900, phone: false, inDialog: false,
  footer: makeBox({rect: {top: 864, bottom: 900, left: 0, right: 1440, height: 36}}),
  legends: [makeBox({rect: {top: 816, bottom: 848, left: 72, right: 400, height: 32}, closestMap: {'.popover': true}})],
});
const dismissed = runCase({
  innerWidth: 1440, innerHeight: 900, phone: false, inDialog: false,
  footer: makeBox({rect: {top: 864, bottom: 900, left: 0, right: 1440, height: 36}}),
  legends: [makeBox({rect: {top: 816, bottom: 848, left: 72, right: 1412, height: 32}})],
  toasts: 0,
});
const modalDialog = runCase({
  innerWidth: 1440, innerHeight: 900, phone: false, inDialog: true,
  footer: makeBox({rect: {top: 760, bottom: 812, left: 400, right: 1040, height: 52}}),
  legends: [makeBox({rect: {top: 700, bottom: 732, left: 400, right: 1040, height: 32}})],
});
console.log(JSON.stringify({desktopRules, phoneRules, shortPageLegend, panelOwnedLegend, popoverLegend, dismissed, modalDialog}));
""")
    # Desktop Rules: legend top is 816 -> lift = 900 - 816 = 84 -> bottom = 92px (8px above legend)
    assert got['desktopRules'] == {'tray': {'bottom': '92px'}, 'clearance': '72px'}
    # Phone Rules: legend top is 738 -> lift = 844 - 738 = 106 -> bottom = 114px (8px above legend)
    assert got['phoneRules'] == {'tray': {'bottom': '114px'}, 'clearance': '72px'}
    # Short page: legend at y=500..532 does not intersect tray band -> stays just above footer (36 + 8 = 44px)
    assert got['shortPageLegend'] == {'tray': {'bottom': '44px'}, 'clearance': '72px'}
    # Legend inside a right-docked side panel is ignored; tray shifts left of panel (right = 1440 - 960 + 20 = 500px)
    assert got['panelOwnedLegend']['tray']['bottom'] == '44px'
    assert got['panelOwnedLegend']['tray']['right'] == '500px'
    # Legend inside a popover is ignored
    assert got['popoverLegend'] == {'tray': {'bottom': '44px'}, 'clearance': '72px'}
    # When all toasts are dismissed, --toast-clearance is cleared
    assert got['dismissed']['clearance'] == ''
    # Inside a modal dialog, page --toast-clearance is not set
    assert got['modalDialog']['clearance'] == ''


def test_inbox_pulse_names_rule_proposal_and_links_directly_to_proposal(client_modules):
    """Compiled app.js inboxPulse names the rule in rule-proposal toasts (a background tab's alert has the server's words), opens that specific
    proposal directly for permitted roles instead of generic Inbox, and preserves permissions and non-rule toasts."""
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    routes_uri = (client_modules / 'routes.js').as_uri()
    notifications_uri = (client_modules / 'notifications.js').as_uri()
    inbox_pulse = _cut(app, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    open_note_target = _cut(app, r'\n(function openNoteTarget\(n\) \{.*?\n\})\n')
    got = _node(
        f"const {{ruleNotice}} = await import({json.dumps(routes_uri)});"
        f"const {{DUTY_REMINDER_EVENT_ID}} = await import({json.dumps((client_modules / 'generated.js').as_uri())});"
        f"const n = await import({json.dumps(notifications_uri)});"
        r"""
const {freshInboxAlerts, setInboxBaseline, beginInboxRise, takeInboxArrivals, failInboxRise} = n;
const CAPABILITY = {ADMIN: 'admin', COORDINATOR: 'coordinator', APPROVER: 'approver'};
const policies = {'p-held': {id: 'p-held', name: 'Rest between duties'}};
const find = (kind, id) => kind === 'policies' ? policies[id] : undefined;
const ruleNoticeOf = item => ruleNotice(item.link?.policy_id, id => find('policies', id), item.link?.policy_name);
const noteTitle = item => item.kind === 'rule' ? ruleNoticeOf(item).text : String(item.title);
let permitted = true;
const permits = () => permitted;
let navigated = [], acked = [], toasts = [], desktop = [];
const navigate = target => navigated.push(target);
const loadNavBadges = () => {};
const openStaged = () => Promise.resolve();
const rotaMeta = () => Promise.resolve();
const openPaletteRota = () => {};
const routeHash = () => '#';
const ctx = () => ({setWorkspace() {}});
const COVER_ALERT_EVENT_ID = 'cover_alert';
const reportError = e => { throw e; };
const sessionChanged = () => false;
let publicationId = '';
""" + open_note_target + r"""
async function openNote(item) { acked.push(item.id); openNoteTarget(item); }
let inboxAlerts = freshInboxAlerts(), seenUnread = null, tabPushEnabled = false;
const sessionKey = () => 1;
let view = 'rules', hidden = false;
const document = { get hidden() { return hidden; } };
const showUnread = () => {};
const tabAlertsOn = () => true;
const runShown = () => false;
const notify = (title, tone, action) => toasts.push({title, tone, label: action?.label, run: action?.run});
const location = {origin:'https://example.org'};
const brand = () => ({short_name:'Schedule'});
const LEAST_ALERT = 'You have a rota update.';
const alertNotification = async url => ({'/n/n-6':{tab_alert:'Open the app.'},'/n/n-11':{tab_alert:'2099-01-05 · Open the app.',tab_alert_title:'Rota review'},'/n/n-8':{reminder_due:true},
  '/n/n-9':{reminder_due:false}})[url.pathname] ?? null;
const sent = [], worker = { showNotification: async (title,options) => { sent.push({title,...options}); desktop.push(options.data?[title,options.body,options.data.url]:title); } };
const navigator = { serviceWorker: { getRegistration: async () => worker } };
let nextBatch = [];
const freshBackground = async () => ({ notifications: nextBatch });
""" + inbox_pulse + r"""
setInboxBaseline(inboxAlerts, 0);
seenUnread = inboxAlerts.seen;

// 1. Permitted approver receives a rule proposal notification with policy_id + policy_name:
nextBatch = [
  {id: 'n-1', kind: 'rule', title: 'Rule proposal or decision', message: 'Open Rules', link: {policy_id: 'p-held'}},
  {id: 'n-2', kind: 'rule', title: 'Rule proposal or decision', message: 'Open Rules', link: {policy_id: 'p-sent', policy_name: 'Night cap'}},
  {id: 'n-3', kind: 'announcement', title: 'Department briefing', message: 'Read more', link: {}},
];
await inboxPulse(3, true);
const firstActions = toasts.map(t => ({title: t.title, label: t.label}));
toasts[0].run();
toasts[1].run();
toasts[2].run();
const firstNav = [...navigated];
const firstAck = [...acked];

// 2. Unpermitted staff role receives a rule notice without policy_id -> keeps Inbox fallback (no rule bypass):
toasts = []; navigated = []; acked = []; permitted = false;
nextBatch = [
  {id: 'n-4', kind: 'rule', title: 'Rule proposal or decision', message: 'Open Rules', link: {}},
];
await inboxPulse(4, true);
const staffActions = toasts.map(t => ({title: t.title, label: t.label}));
toasts[0].run();
const staffNav = [...navigated];

// 3. A background tab's alert has the server's words, or the generic ones when there are none.
hidden = true; permitted = true;
nextBatch = [
  {id: 'n-5', kind: 'rule', title: 'Rule proposal or decision', message: 'Open Rules', link: {policy_id: 'p-sent', policy_name: 'Night cap'}},
];
await inboxPulse(5, true);
nextBatch = [{id: 'n-11', kind: 'returned', title: 'June rota returned', message: 'Two shifts overlap', link: {}}];
await inboxPulse(6, true);

// Only a fresh, authorized reminder can surface on the lock screen. Never use its Inbox text.
nextBatch = ['n-6','n-7'].map(id=>({id,kind:DUTY_REMINDER_EVENT_ID,title:'Duty reminder',message:'Private time'}));
await inboxPulse(8, true);

// 4. A visible tab toasts only a reminder the server still finds due, and its action opens that reminder's duty.
hidden = false; toasts = []; acked = [];
nextBatch = ['n-8','n-9','n-10'].map(id=>({id,kind:DUTY_REMINDER_EVENT_ID,title:'Duty reminder',message:'Private time'}));
await inboxPulse(11, true);
const reminderToasts = toasts.map(t => ({title: t.title, label: t.label}));
toasts.forEach(t => t.run());
const reminderAck = [...acked];

console.log(JSON.stringify({firstActions, firstNav, firstAck, staffActions, staffNav, desktop, sent, reminderToasts, reminderAck}));
""")
    assert got['firstActions'] == [
        {'title': 'Department briefing', 'label': 'Open inbox'},
        {'title': 'A proposal or decision on Night cap', 'label': 'Open proposal'},
        {'title': 'A proposal or decision on Rest between duties', 'label': 'Open proposal'},
    ]
    assert got['firstNav'] == ['inbox', '#rules?source=p-sent', '#rules?source=p-held']
    assert got['firstAck'] == ['n-2', 'n-1']
    assert got['staffActions'] == [{'title': 'A proposal or decision on a rule', 'label': 'Open inbox'}]
    assert got['staffNav'] == ['inbox']
    assert got['desktop'] == [
        ['Schedule', 'You have a rota update.', 'https://example.org/n/n-5'],
        ['Rota review', '2099-01-05 · Open the app.', 'https://example.org/n/n-11'],
        ['Schedule', 'Open the app.', 'https://example.org/n/n-6']]
    # An alert is made of the server's words only, in every field: title, text, tag, link and the rest.
    assert len(got['sent']) == 3 and not [word for word in ('June rota', 'Two shifts overlap', 'Night cap', 'Rule proposal', 'Duty reminder', 'Private time')
                                         if word in json.dumps(got['sent'])]
    assert got['reminderToasts'] == [{'title': 'Duty reminder', 'label': 'Open duty'}]
    assert got['reminderAck'] == ['n-8']


def test_rule_proposal_submission_toasts_name_rule_and_link_to_proposal(client_modules):
    """Compiled rules_tree.js, rule_catalogue.js, and score_review.js name the rule in proposal toasts,
    and Rules-list / line-editor proposals offer an Open proposal action targeting that specific proposal."""
    tree = (client_modules / 'rules_tree.js').read_text(encoding='utf-8')
    cat = (client_modules / 'rule_catalogue.js').read_text(encoding='utf-8')
    score = (client_modules / 'score_review.js').read_text(encoding='utf-8')
    app = (client_modules / 'app.js').read_text(encoding='utf-8')

    assert 'Proposed 1 rule (${done[0].name}); it applies once another authorised person approves it.' in tree
    assert "label: 'Open proposal'" in tree
    assert 'ruleNotice(proposedId, () => done[0], done[0].name).hash' in tree

    assert 'Proposed; ${e.name} applies once another authorised person approves it.' in cat
    assert 'Proposed change to ${e.name}. It applies once another person approves it.' in cat
    assert "label: 'Open proposal'" in cat
    assert 'ruleNotice(proposedId, () => e, e.name).hash' in cat

    assert 'Proposed; ${r.name} applies once another authorised person approves it.' in score

    # Opening #rules?source=<fresh_proposal_id> refreshes stale catalogues before concluding it is missing.
    assert 'if (sourceId && !source && ruleCatalogueOn())' in app
    assert 'catalogueDirty++;' in app


def test_rule_notification_api_exposes_policy_link_with_permission_and_tenancy_guards(h):
    """GET /api/notifications attaches link.policy_id and link.policy_name for rule events to permitted
    same-department roles, omits them for staff, and never leaks cross-department policies."""
    created = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic rest rule',
        'owner': 'Coordinator',
        'source': 'Regression check',
        'starts_on': '2026-01-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': 11}},
    })['record']
    for _ in range(10):
        process_one(h.app.state.engine)

    # Permitted approver in the same department receives policy_id and policy_name in link.
    approver_notes = [n for n in h.get('approver', '/api/notifications')['notifications'] if n['kind'] == 'rule']
    matched = [n for n in approver_notes if n['link'].get('policy_id') == created['id']]
    assert len(matched) == 1, approver_notes
    assert matched[0]['link']['policy_name'] == 'Synthetic rest rule'

    # Staff without rule permissions must not see policy_id or policy_name even if a rule notice targets them,
    # and a cross-department policy_id must never resolve for any actor.
    with transaction(h.app.state.engine, write=True) as db:
        other_dept = m.Department(organisation_id=h.seed['organisation_id'], name='Other synthetic dept')
        db.add(other_dept)
        db.flush()
        foreign_policy = m.Policy(
            department_id=other_dept.id,
            kind='min_rest',
            name='Foreign secret rule',
            owner='Other',
            source='Other dept',
            status='proposed',
            created_by=h.seed['identities']['coordinator'],
            starts_on=date(2026, 1, 1),
            definition={'rule': {'kind': 'min_rest', 'hours': 11}},
        )
        db.add(foreign_policy)
        db.flush()
        staff_event = m.Outbox(department_id=h.seed['department_id'], event_key=m.uid(), kind='rule',
                               payload={'policy_id': created['id']}, state='available_in_app', next_attempt_at=m.now())
        foreign_event = m.Outbox(department_id=h.seed['department_id'], event_key=m.uid(), kind='rule',
                                 payload={'policy_id': foreign_policy.id}, state='available_in_app', next_attempt_at=m.now())
        db.add_all([staff_event, foreign_event])
        db.flush()
        db.add(m.Notification(outbox_id=staff_event.id, identity_id=h.seed['identities']['staff'],
                              title='Rule proposal or decision', message='Open Rules'))
        db.add(m.Notification(outbox_id=foreign_event.id, identity_id=h.seed['identities']['approver'],
                              title='Rule proposal or decision', message='Open Rules'))

    staff_rule_notes = [n for n in h.get('staff', '/api/notifications')['notifications'] if n['kind'] == 'rule']
    assert staff_rule_notes
    assert all(n['link'] == {} for n in staff_rule_notes), staff_rule_notes

    approver_after = [n for n in h.get('approver', '/api/notifications')['notifications'] if n['kind'] == 'rule']
    assert not any(n['link'].get('policy_id') == foreign_policy.id for n in approver_after)
    assert not any(n['link'].get('policy_name') == 'Foreign secret rule' for n in approver_after)
