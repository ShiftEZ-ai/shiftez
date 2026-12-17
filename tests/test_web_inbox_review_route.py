"""Inbox and alert taps on a rota review notice open the review (?approve=), which a phone keeps (fast, no browser)."""
import json
import re
import subprocess


def _cut(source: str, pattern: str) -> str:
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times'
    return found[0]


def test_review_notice_opens_the_rota_review_for_reviewers_only(client_modules):
    """Compiled openNoteTarget sends an approver or programme lead from a `review` notice to Schedule ?approve=<rota>
    (as Home's Review does), and paths.schedule.phone keeps that route on a phone. Coordinators, staff and other
    rota notices (returned, generation) keep their own destinations."""
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    dom_uri = (client_modules / 'dom.js').as_uri()
    open_note_target = _cut(app, r'\n(function openNoteTarget\(n\) \{.*?\n\})\n')
    permits = _cut(app, r'\n(const permits = \(\.\.\.keys\) => .*?;)\n')
    can_read_phone_review = _cut(app, r'\n(const canReadPhoneReview = \(\) => .*?;)\n')
    can_read_phone_rota = _cut(app, r'\n(const canReadPhoneRota = \(\) => .*?;)\n')
    sched_sub_page = _cut(app, r'\n(const schedSubPage = \(parts = routeParts\) => .*?;)\n')
    schedule_phone = _cut(app, r"\n\s*(phone: \(parts, q\) => parts\[0\] === 'issues' \?.*?) \},\n\s*requests: \{")
    script = (
        f"globalThis.document = {{cookie: ''}};"
        f"const {{CAPABILITY, hasAccess}} = await import({json.dumps(dom_uri)});"
        + r"""
let me = null, routeParts = [], phoneReview = '', phoneRota = '', publicationId = '', navigated = [], opened = [];
const navigate = target => navigated.push(target);
const ctx = () => ({setWorkspace: id => opened.push(id)});
const loadNavBadges = () => {};
const openStaged = () => Promise.resolve();
const rotaMeta = () => new Promise(() => {});
const openPaletteRota = () => {};
const routeHash = () => '#';
const COVER_ALERT_EVENT_ID = 'cover_alert';
const reportError = e => { throw e; };
const sessionChanged = () => false;
const notify = () => {};
const ruleNoticeOf = () => ({hash: 'rules'});
const may = () => false;
"""
        + '\n'.join([permits, can_read_phone_review, can_read_phone_rota, sched_sub_page, open_note_target])
        + '\nconst schedulePhone = {' + schedule_phone + '}.phone;\n'
        + r"""
const fits = target => {
  const [path, query = ''] = target.split('?');
  const [page, ...parts] = path.split('/');
  return page === 'schedule' && schedulePhone(parts, new URLSearchParams(query));
};
const tap = (roles, n) => {
  me = {roles}; navigated = []; opened = [];
  openNoteTarget(n);
  return {to: navigated, rota: opened, phone: navigated.map(fits)};
};
const review = {id: 'n-1', kind: 'review', link: {workspace_id: 'rota 1/a'}};
const returned = {id: 'n-2', kind: 'returned', link: {workspace_id: 'rota 1/a'}};
const generated = {id: 'n-3', kind: 'generation_finished', link: {workspace_id: 'rota 1/a'}};
console.log(JSON.stringify({
  approver: tap(['approver'], review),
  programmeLead: tap(['programme_lead'], review),
  coordinatorApprover: tap(['coordinator', 'approver'], review),
  coordinator: tap(['coordinator'], review),
  staff: tap(['staff'], review),
  returnedApprover: tap(['approver'], returned),
  returnedCoordinator: tap(['coordinator'], returned),
  generatedApprover: tap(['approver'], generated)
}));
""")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stdout + out.stderr
    got = json.loads(out.stdout)
    to_review = {'to': ['schedule?approve=rota%201%2Fa'], 'rota': ['rota 1/a'], 'phone': [True]}
    assert got['approver'] == to_review
    assert got['programmeLead'] == to_review
    assert got['coordinatorApprover'] == to_review
    # No review role, or not a review notice: the bare rota route as before.
    to_schedule = {'to': ['schedule'], 'rota': ['rota 1/a'], 'phone': [True]}
    assert got['coordinator'] == to_schedule
    assert got['staff'] == to_schedule
    assert got['returnedApprover'] == to_schedule
    assert got['returnedCoordinator'] == to_schedule
    # An auto-schedule result opens its rota from the palette, never the review route.
    assert got['generatedApprover'] == {'to': [], 'rota': [], 'phone': []}
