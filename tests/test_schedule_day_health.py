"""Schedule day health: single backend open-place count with severity split, day marker tone ordering,
and assistive-tool day descriptions (Year and Month views)."""
import json
import subprocess

from .test_client_home_rota_strip import HOME_DOM


PY_NODE_PREAMBLE = (
    HOME_DOM
    + r"""
if (!globalThis.window) globalThis.window = globalThis;
globalThis.window.addEventListener = globalThis.window.addEventListener || (() => {});
globalThis.window.removeEventListener = globalThis.window.removeEventListener || (() => {});
globalThis.window.matchMedia = globalThis.window.matchMedia || (() => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
globalThis.window.innerWidth = 1280;
if (!globalThis.document.addEventListener) globalThis.document.addEventListener = () => {};
if (!globalThis.document.removeEventListener) globalThis.document.removeEventListener = () => {};
N.prototype.after = function(...ns) {
  if (!this.parentElement) return;
  const idx = this.parentElement.kids.indexOf(this);
  if (idx < 0) return;
  const inserted = [];
  for (const n of ns) {
    if (n === null || n === undefined || n === false || n === '') continue;
    const node = (typeof n === 'string' || typeof n === 'number') ? document.createTextNode(String(n)) : n;
    node.remove();
    node.parentElement = this.parentElement;
    inserted.push(node);
  }
  this.parentElement.kids.splice(idx + 1, 0, ...inserted);
};
"""
)


def _run_schedule_node(client_modules, body):
    script = (
        PY_NODE_PREAMBLE
        + f"const sched = await import({json.dumps((client_modules / 'schedule.js').as_uri())});\n"
        + "const out = {};\n"
        + body
        + "\nconsole.log(JSON.stringify(out));process.exit(0);\n"
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _extra_cover_type(h, unfilled='open', *, minimum=1, name='Optional extra cover'):
    return h.configure('assignment_types', {
        'name': name,
        'short_code': 'OEC',
        'starts_on': '2020-01-01',
        'definition': {
            'extra_cover': True,
            'extra_cover_unfilled': unfilled,
            'requirements': [{'minimum': minimum}],
        },
    })['record']


def _target_cover_type(h, *, minimum=1, target=2, name='Targeted cover'):
    return h.configure('assignment_types', {
        'name': name,
        'short_code': 'TGC',
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': minimum, 'target': target}],
        },
    })['record']


def _days(h, role='coordinator', start='2026-10-01', end='2026-11-01'):
    return h.get(role, f'/api/schedule/days?start={start}&end={end}')


def test_schedule_days_splits_open_places_by_severity_for_advisory_mandatory_and_mixed_days(h):
    advisory_type = _extra_cover_type(h, 'open', minimum=2, name='Advisory extra cover')
    target_type = _target_cover_type(h, minimum=1, target=2, name='Advisory target cover')
    a, b, _ = h.seed['people']

    w = h.workspace('Day health split', '2026-10-04', '2026-10-18')
    # 5 Oct: healthy checked day (1 needed, 1 filled).
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[a])['workspace']
    # 6 Oct: advisory open places only (extra cover with 2 needed, 1 filled -> 1 advisory open place, 0 errors).
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', typ=advisory_type['id'],
                people=[{'person_id': a, 'start': '2026-10-06T08:00:00+02:00',
                         'end': '2026-10-06T12:00:00+02:00', 'overtime': True}])['workspace']
    # 7 Oct: mandatory open place only (normal duty type, 1 needed, 0 filled -> 1 mandatory open place).
    w = h.shift(w, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[])['workspace']
    # 8 Oct: mixed day (one mandatory gap session with 1 open + one advisory extra-cover session with 2 open).
    w = h.shift(w, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[])['workspace']
    w = h.shift(w, '2026-10-08T13:00:00+02:00', '2026-10-08T17:00:00+02:00', typ=advisory_type['id'], people=[])['workspace']
    # 9 Oct: advisory target warning without open places (minimum 1 met, target 2 short).
    w = h.shift(w, '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00', typ=target_type['id'], people=[b])['workspace']
    # 12 Oct: more people than places.
    w = h.shift(w, '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00', people=[a, b])['workspace']
    h.lifecycle(h.detail(w)['workspace'], 'validate')

    found = _days(h)['days']

    [healthy] = found['2026-10-05']
    assert healthy['places_open'] == 0
    assert healthy['places_open_mandatory'] == 0
    assert healthy['places_open_advisory'] == 0
    assert healthy['errors'] == 0 and healthy['warnings'] == 0

    [advisory] = found['2026-10-06']
    assert advisory['places_open'] == 1
    assert advisory['places_open_mandatory'] == 0
    assert advisory['places_open_advisory'] == 1
    assert advisory['places_open'] == advisory['places_open_mandatory'] + advisory['places_open_advisory']
    assert advisory['errors'] == 0 and advisory['warnings'] >= 1
    assert advisory['open'] == 0  # legacy gap count misses advisory open places

    [mandatory] = found['2026-10-07']
    assert mandatory['places_open'] == 1
    assert mandatory['places_open_mandatory'] == 1
    assert mandatory['places_open_advisory'] == 0
    assert mandatory['places_open'] == mandatory['places_open_mandatory'] + mandatory['places_open_advisory']
    assert mandatory['errors'] >= 1

    [mixed] = found['2026-10-08']
    assert mixed['places_open'] == 3
    assert mixed['places_open_mandatory'] == 1
    assert mixed['places_open_advisory'] == 2
    assert mixed['places_open'] == mixed['places_open_mandatory'] + mixed['places_open_advisory']
    assert mixed['errors'] >= 1 and mixed['warnings'] >= 1

    [target_only] = found['2026-10-09']
    assert target_only['places_open'] == 0
    assert target_only['places_open_mandatory'] == 0
    assert target_only['places_open_advisory'] == 0
    assert target_only['errors'] == 0 and target_only['warnings'] >= 1

    [over] = found['2026-10-12']
    assert (over['places_needed'], over['places_filled'], over['people_on']) == (1, 1, 2)  # 2/1, as Week counts it
    assert mixed['people_on'] == mixed['places_filled'] == 0

    # Sessions to fix, not findings: an advisory open place is not one, and a day with none says 0.
    assert [d['sessions_to_fix'] for d in (healthy, advisory, mandatory, mixed, target_only)] == [0, 0, 1, 1, 0]


def test_schedule_days_splits_mixed_mandatory_and_advisory_open_places_on_one_session(h):
    advisory_type = _extra_cover_type(h, 'open', minimum=2, name='Scoped extra cover')
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': advisory_type['id']})

    w = h.workspace('Single session split', '2026-10-04', '2026-10-11')
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', typ=advisory_type['id'], people=[])['workspace']
    h.lifecycle(h.detail(w)['workspace'], 'validate')

    [entry] = _days(h)['days']['2026-10-06']
    assert entry['places_open'] == 2
    assert entry['places_open_mandatory'] == 1
    assert entry['places_open_advisory'] == 1
    assert entry['errors'] >= 1 and entry['warnings'] >= 1


def test_schedule_days_ignores_info_findings_and_withholds_open_place_split_from_staff(h):
    from apps.api.services.schedule_view import _day_summary
    from types import SimpleNamespace
    from datetime import datetime, timezone

    row = SimpleNamespace(
        id='s1',
        start=datetime(2026, 10, 5, 6, 0, tzinfo=timezone.utc),
        end=datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc),
        name='Session',
        short_code='S1',
        colour='',
        assignment_type_id='t1',
    )
    source = {
        'rows': [row],
        'day_of': {'s1': '2026-10-05'},
        'people': {'p1': {'s1'}},
        'sessions': [{
            'shift_id': 's1', 'places_needed': 1, 'places_filled': 1, 'places_open': 0,
            'places_open_mandatory': 0, 'places_open_advisory': 0, 'has_gap': False,
        }],
        'findings': [{'shift_id': 's1', 'start': None, 'severity': 'info', 'message': 'Informational notice'}],
    }
    planner_days = _day_summary(source, 'UTC', staff=False)
    assert planner_days['2026-10-05']['sessions_to_fix'] == 0
    assert planner_days['2026-10-05']['errors'] == 0
    assert planner_days['2026-10-05']['warnings'] == 0

    staff_days = _day_summary(source, 'UTC', person_id='p1', staff=True)
    staff_entry = staff_days['2026-10-05']
    for key in ('places_needed', 'places_filled', 'places_open', 'places_open_mandatory', 'places_open_advisory'):
        assert key not in staff_entry


def test_day_tone_ordering_and_assistive_descriptions_cover_all_day_health_states(client_modules):
    out = _run_schedule_node(client_modules, r"""
const sources = new Map([
  ['pub', { id: 'pub', kind: 'published', name: 'October rota', checked: true }],
  ['draft-checked', { id: 'draft-checked', kind: 'draft', name: 'Checked draft', checked: true }],
  ['draft-unchecked', { id: 'draft-unchecked', kind: 'draft', name: 'Fresh draft', checked: false }],
]);

const entry = (overrides = {}) => ({
  source: 'draft-checked',
  sessions: 1,
  open: 0,
  places_needed: 1,
  places_filled: 1,
  places_open: 0,
  places_open_mandatory: 0,
  places_open_advisory: 0,
  errors: 0,
  warnings: 0,
  issue: null,
  ...overrides,
});

out.tones = {
  mandatoryError: sched.dayTone([entry({ errors: 1, warnings: 2, places_open: 2, places_open_advisory: 2 })], sources),
  mandatoryOpenPlace: sched.dayTone([entry({ errors: 0, places_open: 1, places_open_mandatory: 1 })], sources),
  advisoryOpenPlaceWithWarning: sched.dayTone([entry({ open: 0, places_open: 2, places_open_advisory: 2, warnings: 1 })], sources),
  advisoryOpenPlaceWithoutWarning: sched.dayTone([entry({ open: 0, places_open: 1, places_open_advisory: 1, warnings: 0 })], sources),
  warningOnly: sched.dayTone([entry({ open: 0, places_open: 0, warnings: 2 })], sources),
  warningBeatsUnchecked: sched.dayTone([
    entry({ source: 'draft-unchecked', warnings: 0, places_open: 0 }),
    entry({ source: 'pub', warnings: 1, places_open: 0 }),
  ], sources),
  openPlaceBeatsUnchecked: sched.dayTone([
    entry({ source: 'draft-unchecked', warnings: 0, places_open: 0 }),
    entry({ source: 'pub', places_open: 1, places_open_advisory: 1 }),
  ], sources),
  uncheckedDraft: sched.dayTone([entry({ source: 'draft-unchecked' })], sources),
  healthyDraft: sched.dayTone([entry({ source: 'draft-checked' })], sources),
  healthyPublished: sched.dayTone([entry({ source: 'pub' })], sources),
  awayPublished: sched.dayTone([entry({ source: 'pub', away: { people: 1, sessions: 1, to_fix: 1, places_filled: 0, people_on: 0 } })], sources),
};

out.labels = {
  healthyPublished: sched.describeDayEntry(entry({ source: 'pub' }), sources.get('pub')),
  advisoryOpen: sched.describeDayEntry(entry({ open: 0, places_open: 2, places_open_advisory: 2, warnings: 1 }), sources.get('draft-checked')),
  advisoryOpenSingle: sched.describeDayEntry(entry({ open: 0, places_open: 1, places_open_advisory: 1, warnings: 0 }), sources.get('draft-checked')),
  warningOnly: sched.describeDayEntry(entry({ open: 0, places_open: 0, warnings: 2 }), sources.get('draft-checked')),
  mandatoryOpenAndError: sched.describeDayEntry(entry({ open: 1, places_open: 1, places_open_mandatory: 1, errors: 1 }), sources.get('draft-checked')),
  mixedAll: sched.describeDayEntry(entry({ sessions: 2, open: 1, places_open: 3, places_open_mandatory: 1, places_open_advisory: 2, errors: 1, warnings: 2 }), sources.get('draft-checked')),
  uncheckedDraft: sched.describeDayEntry(entry({ source: 'draft-unchecked' }), sources.get('draft-unchecked')),
};
""")

    assert out['tones'] == {
        'mandatoryError': 'err',
        'mandatoryOpenPlace': 'err',
        'advisoryOpenPlaceWithWarning': 'warn',
        'advisoryOpenPlaceWithoutWarning': 'warn',
        'warningOnly': 'warn',
        'warningBeatsUnchecked': 'warn',
        'openPlaceBeatsUnchecked': 'warn',
        'uncheckedDraft': 'unchecked',
        'healthyDraft': '',
        'healthyPublished': 'issued',  # its numbers are those of the day it was published: no verdict
        'awayPublished': 'err',
    }
    assert out['labels'] == {
        'healthyPublished': 'October rota, published, 1 session',
        'advisoryOpen': 'Checked draft, draft, 1 session, 2 open places, 1 could improve',
        'advisoryOpenSingle': 'Checked draft, draft, 1 session, 1 open place',
        'warningOnly': 'Checked draft, draft, 1 session, 2 could improve',
        'mandatoryOpenAndError': 'Checked draft, draft, 1 session, 1 open place, 1 must fix',
        'mixedAll': 'Checked draft, draft, 2 sessions, 3 open places, 1 must fix, 2 could improve',
        'uncheckedDraft': 'Fresh draft, draft, 1 session, not checked yet',
    }


def test_calendar_days_renders_advisory_open_places_warnings_legend_and_attention(client_modules):
    out = _run_schedule_node(client_modules, r"""
const ctx = {
  me: {
    organisation: { timezone: 'UTC', week_start: 0 },
    department: { id: 'dept-1' },
    roles: ['coordinator'],
  },
  catalogues: { people: [], locations: [], services: [] },
};
const payload = {
  starts_on: '2026-01-01',
  ends_on: '2027-01-01',
  timezone: 'UTC',
  sources: [
    { id: 'pub', kind: 'published', workspace_id: 'w-pub', name: 'October rota', status: 'published', starts_on: '2026-10-01', ends_on: '2026-10-15', in_force_until: '2026-10-15', sequence: 1, checked: true },
    { id: 'd1', kind: 'draft', workspace_id: 'd1', name: 'Next draft', status: 'draft', starts_on: '2026-10-15', ends_on: '2026-10-31', in_force_until: null, sequence: null, checked: true },
    { id: 'd2', kind: 'draft', workspace_id: 'd2', name: 'Fresh draft', status: 'draft', starts_on: '2026-10-20', ends_on: '2026-10-25', in_force_until: null, sequence: null, checked: false },
  ],
  days: {
    '2026-10-04': [{ source: 'pub', sessions: 1, open: 0, places_open: 0, places_open_mandatory: 0, places_open_advisory: 0, errors: 0, warnings: 0, issue: null }],
    '2026-10-05': [{ source: 'pub', sessions: 1, open: 0, places_open: 2, places_open_mandatory: 0, places_open_advisory: 2, errors: 0, warnings: 1, issue: null }],
    '2026-10-06': [{ source: 'pub', sessions: 1, open: 0, places_open: 0, places_open_mandatory: 0, places_open_advisory: 0, errors: 0, warnings: 2, issue: null }],
    '2026-10-07': [{ source: 'pub', sessions: 1, open: 0, places_needed: 1, places_filled: 1, places_open: 0, places_open_mandatory: 0, places_open_advisory: 0, errors: 0, warnings: 0, issue: null, away: { people: 1, sessions: 1, to_fix: 1, places_filled: 0, people_on: 0 } }],
    '2026-10-16': [{ source: 'd1', sessions: 1, open: 1, places_open: 1, places_open_mandatory: 1, places_open_advisory: 0, errors: 1, warnings: 0, issue: 'Cover below minimum' }],
    '2026-10-21': [{ source: 'd2', sessions: 1, open: 0, errors: 0, warnings: 0, issue: null }],
  },
  date_set_markers: {},
};

const inspect = async (view, selected, extraOpts = {}) => {
  const host = document.createElement('div');
  document.body.append(host);
  let path;
  const res = await sched.calendarDays(ctx, host, {
    view,
    anchor: '2026-10-05',
    today: '2026-10-01',
    selected,
    drafts: ['d1', 'd2'],
    editId: 'd1',
    read: async url => { path = url; return payload; },
    pick: () => {},
    open: () => {},
    ...extraOpts,
  });
  await Promise.resolve();
  const btn = prefix => host.querySelectorAll('button').find(b => (b.attrs['aria-label'] || '').startsWith(prefix));
  const dotCls = prefix => btn(prefix)?.querySelector('.sd-dot')?.attrs?.class || '';
  const issueText = prefix => btn(prefix)?.querySelector('.sd-issue')?.textContent || '';
  const legendItems = host.querySelectorAll('.view-legend .lg-words').map(n => n.textContent.trim());
  const panelDot = host.querySelector('.sd-panel .sd-dot')?.attrs?.class || '';
  const panelText = host.querySelector('.sd-panel')?.textContent || '';
  return {
    path, attention: res.attention,
    legendItems,
    panelDot,
    panelText,
    days: {
      healthy: { label: btn('4 Oct 2026:')?.attrs['aria-label'], dot: dotCls('4 Oct 2026:'), issue: issueText('4 Oct 2026:') },
      advisoryOpen: { label: btn('5 Oct 2026:')?.attrs['aria-label'], dot: dotCls('5 Oct 2026:'), issue: issueText('5 Oct 2026:') },
      warningOnly: { label: btn('6 Oct 2026:')?.attrs['aria-label'], dot: dotCls('6 Oct 2026:'), issue: issueText('6 Oct 2026:') },
      awayDay: { label: btn('7 Oct 2026:')?.attrs['aria-label'], dot: dotCls('7 Oct 2026:'), issue: issueText('7 Oct 2026:') },
      errorDay: { label: btn('16 Oct 2026:')?.attrs['aria-label'], dot: dotCls('16 Oct 2026:'), issue: issueText('16 Oct 2026:') },
      uncheckedDay: { label: btn('21 Oct 2026:')?.attrs['aria-label'], dot: dotCls('21 Oct 2026:'), issue: issueText('21 Oct 2026:') },
    },
  };
};

out.year = await inspect('year', '2026-10-05');
out.month = await inspect('month', '2026-10-21');
out.staffYear = await inspect('year', '2026-10-04', { checks: false, drafts: [], editId: '' });
""")

    year = out['year']
    month = out['month']

    assert year['path'] == out['staffYear']['path'] == '/api/schedule/days?start=2026-01-01&end=2027-01-01&include_warnings=false'
    assert month['path'] == '/api/schedule/days?start=2026-09-28&end=2026-11-09'

    # 4 attention days: advisory open place (5 Oct), warning-only (6 Oct), somebody away (7 Oct), error (16 Oct);
    # NOT the quiet published day (4 Oct) or the unchecked one (21 Oct).
    assert year['attention'] == 4
    assert month['attention'] == 4

    # Year & Month dots follow err -> warn -> unchecked -> published without a verdict -> healthy.
    for view in (year, month):
        assert view['days']['healthy']['dot'] == 'sd-dot issued'
        assert view['days']['awayDay']['dot'] == 'sd-dot err'
        assert view['days']['awayDay']['label'] == '7 Oct 2026: October rota, published, 1 session, 1 away, 1 open place'
        assert 'warn' in view['days']['advisoryOpen']['dot'].split()
        assert 'warn' in view['days']['warningOnly']['dot'].split()
        assert 'err' in view['days']['errorDay']['dot'].split()
        assert 'unchecked' in view['days']['uncheckedDay']['dot'].split()

        assert view['days']['healthy']['label'] == '4 Oct 2026: October rota, published, 1 session'
        assert '2 open places' in view['days']['advisoryOpen']['label']
        assert '1 could improve' in view['days']['advisoryOpen']['label']
        assert '2 could improve' in view['days']['warningOnly']['label']
        assert '1 open place' in view['days']['errorDay']['label']
        assert '1 must fix' in view['days']['errorDay']['label']

    # Month cells show open-place count for advisory open places and warning count for warning-only days.
    assert month['days']['healthy']['issue'] == ''
    assert month['days']['awayDay']['issue'] == '1 away'
    assert month['days']['advisoryOpen']['issue'] == '2 open'
    assert month['days']['warningOnly']['issue'] == '2 could improve'
    assert month['days']['errorDay']['issue'] == 'Cover below minimum'

    # Side panel mirrors day tone and open-place count (Year selected 5 Oct; Month selected 21 Oct).
    assert 'warn' in year['panelDot'].split()
    assert '2 open places' in year['panelText']
    assert '1 could improve' in year['panelText']
    assert 'unchecked' in month['panelDot'].split()

    # Legend accurately describes the warning marker for both warnings and open places.
    assert 'Could improve or open places' in year['legendItems']
    assert 'No issues' not in year['legendItems']  # nobody checked the published days again
    assert 'Published' in year['legendItems']
    assert 'Must fix' in year['legendItems']
    assert 'Not checked yet' in year['legendItems']

    # Staff view (checks=False) withholds health legend entries.
    assert 'Published' in out['staffYear']['legendItems']
    for health_label in ('No issues', 'Must fix', 'Could improve or open places', 'Not checked yet'):
        assert health_label not in out['staffYear']['legendItems']


def test_a_gap_shared_by_sessions_is_one_to_fix_on_each_of_them():
    from apps.api.services.schedule_view import _day_summary
    from types import SimpleNamespace
    from datetime import datetime, timezone

    rows = [SimpleNamespace(id=x, start=datetime(2026, 10, day, 6, 0, tzinfo=timezone.utc),
                            end=datetime(2026, 10, day, 10, 0, tzinfo=timezone.utc),
                            name='Session', short_code='S', colour='', assignment_type_id='t1')
            for x, day in (('s1', 5), ('s2', 5), ('s3', 6))]
    source = {
        'rows': rows, 'day_of': {'s1': '2026-10-05', 's2': '2026-10-05', 's3': '2026-10-06'},
        'people': {}, 'sessions': [],
        # The third session named is outside the days read.
        'findings': [{'shift_id': 's1', 'start': None, 'severity': 'error', 'message': 'One place open', 'shared': ['s1', 's2', 'gone']}],
    }
    days = _day_summary(source, 'UTC', staff=False)
    assert [days[d]['sessions_to_fix'] for d in ('2026-10-05', '2026-10-06')] == [2, 0]
    assert days['2026-10-05']['errors'] == 1


def test_a_day_changed_since_its_check_waits_for_the_new_one(h):
    """What the last check found on a session says nothing once the session changed: its day waits, never "nothing to fix"."""
    from apps.worker.main import process_one
    from .test_be18_command_latency import edit, optional_type, worker_up

    made = h.shift(h.refresh_draft_baseline(h.workspace()), people=[h.seed['people'][0]], typ=optional_type(h))
    workspace = made['workspace']
    path = '/api/schedule/days?start=2026-10-04&end=2026-10-11'

    def day():
        entries = [e for es in h.get('coordinator', path)['days'].values() for e in es if e['source'] == workspace['id']]
        assert len(entries) == 1
        return entries[0]
    assert 'sessions_waiting' not in day()
    worker_up(h)
    shift = next(s for s in h.detail(workspace)['shifts'] if s['id'] == made['shift_id'])
    edit(h, workspace, shift, [])
    waiting = day()
    assert (waiting['sessions_waiting'], waiting['errors'], waiting['warnings'], waiting['issue']) == (1, 0, 0, None)
    assert process_one(h.app.state.engine)
    assert 'sessions_waiting' not in day()


def test_the_year_counts_a_waiting_sessions_open_places_only_as_counted_after_its_change(h):
    """Filled, then emptied: the old check's full place is gone, the places counted at the save are said, nothing is full."""
    from .test_be18_command_latency import edit, worker_up

    person = h.seed['people'][0]
    made = h.shift(h.refresh_draft_baseline(h.workspace()), people=[person])
    workspace, path = made['workspace'], '/api/schedule/days?start=2026-10-04&end=2026-10-11'

    def places():
        [entry] = [e for es in h.get('coordinator', path)['days'].values() for e in es if e['source'] == workspace['id']]
        return [entry.get(key, 0) for key in ('sessions_waiting', 'places_needed', 'places_filled', 'places_open')]
    assert places() == [0, 1, 1, 0]
    worker_up(h)
    shift = next(s for s in h.detail(workspace)['shifts'] if s['id'] == made['shift_id'])
    workspace = edit(h, workspace, shift, [])['workspace']
    assert places() == [1, 1, 0, 1]
    # Full again: the clock alone until the check answers.
    workspace = edit(h, workspace, shift, [{'person_id': person, 'start': shift['start'], 'end': shift['end']}])['workspace']
    assert places() == [1, 0, 0, 0]
    # What was counted no longer holds once the rules or the catalogue changed.
    workspace = edit(h, workspace, shift, [])['workspace']
    h.configure('assignment_types', {'name': 'Added later', 'starts_on': '2020-01-01', 'definition': {'requirements': []}})
    assert places() == [1, 0, 0, 0]
