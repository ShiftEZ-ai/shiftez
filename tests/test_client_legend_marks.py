"""Single effective legend mark registry (apps/web/src/dom.ts): immutable shipped defaults, configurable session
overrides (short, label, colour, order, visibility) consumed uniformly by marks and legends, and clean session reset."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from .test_client_autoschedule_live import FAKE_DOM, GLOBALS

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
DOM_FILE = SRC / 'dom.ts'


def run_node(script: str):
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_default_effective_marks_preserve_shipped_abbreviations_and_immutability(client_modules):
    dom_uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const d = await import({json.dumps(dom_uri)});"
        + """
        const defaults = d.LEGEND_MARK_DEFAULTS;
        const effective = d.legendMarks();
        let frozeList = false, frozeItem = false;
        try { defaults.push({}); } catch { frozeList = true; }
        try { defaults[0].short = 'X'; } catch { frozeItem = true; }
        effective[0].short = 'MUTATED';
        const copy = d.legendMark('tr');
        copy.label = 'Mutated';
        const tags = ['tr', 'sup', 'lead', 'ot'].map(k => {
          const n = d.markTag(k);
          return {
            key: k,
            tag: n.tag,
            cls: n.className,
            text: n.textContent,
            tip: n.dataset.tip,
          };
        });
        console.log(JSON.stringify({
          defaults,
          afterMutation: d.legendMarks(),
          trAfterCopyMutation: d.legendMark('tr'),
          frozeList,
          frozeItem,
          tags,
        }));
        """
    )
    expected_meta = [
        {'kind': 'mark', 'key': 'tr', 'short': 'TR', 'label': 'Trainee', 'on': True, 'order': 0},
        {'kind': 'mark', 'key': 'sup', 'short': 'SUP', 'label': 'Supervisor', 'on': True, 'order': 1},
        {'kind': 'mark', 'key': 'lead', 'short': 'TL', 'label': 'Team lead', 'on': True, 'order': 2},
        {'kind': 'mark', 'key': 'ot', 'short': 'OT', 'label': 'Overtime', 'on': True, 'order': 3},
    ]
    assert [{k: m[k] for k in m if k != 'colour'} for m in out['defaults']] == expected_meta
    assert all(isinstance(m['colour'], str) and m['colour'] for m in out['defaults'])
    assert len({m['colour'] for m in out['defaults']}) == 4
    assert out['afterMutation'] == out['defaults']
    assert out['trAfterCopyMutation'] == out['defaults'][0]
    assert out['frozeList'] is True and out['frozeItem'] is True
    assert out['tags'] == [
        {'key': 'tr', 'tag': 'abbr', 'cls': 'wk-tag tr', 'text': 'TR', 'tip': 'Trainee'},
        {'key': 'sup', 'tag': 'abbr', 'cls': 'wk-tag sup', 'text': 'SUP', 'tip': 'Supervisor'},
        {'key': 'lead', 'tag': 'abbr', 'cls': 'wk-tag lead', 'text': 'TL', 'tip': 'Team lead'},
        {'key': 'ot', 'tag': 'abbr', 'cls': 'wk-tag ot', 'text': 'OT', 'tip': 'Overtime'},
    ]


def test_configured_overrides_drive_marks_and_legends_uniformly(client_modules):
    dom_uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const d = await import({json.dumps(dom_uri)});"
        + """
        d.configureLegendMarks([
          {key: 'ot', short: 'EXT', label: 'Extra session', colour: 'coral', order: 0},
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 1},
          {key: 'sup', on: false},
          {key: 'tr', order: 2},
          {key: 'vis', short: 'VIS', label: 'Visiting clinician', colour: 'pink', order: 3},
        ]);

        const visible = d.legendMarks();
        const all = d.legendMarks({includeHidden: true});

        const tagLead = d.markTag('lead');
        const tagOt = d.markTag('ot');
        const tagSup = d.markTag('sup');
        const tagVis = d.markTag('vis');

        const symLead = d.legendSymbol(d.LEGEND_MARK_DEFAULTS[2], 'icons');
        const symOtLetters = d.legendSymbol(d.LEGEND_MARK_DEFAULTS[3], 'letters');

        const reg = d.registryKey([...d.LEGEND_MARK_DEFAULTS, d.legendMark('vis')]);
        const regItems = reg.querySelectorAll('.li').map(li => ({
          cls: li.kids[0].className,
          short: li.kids[0].textContent,
          aria: li.kids[0].attrs['aria-label'],
          label: li._t,
        }));

        const key = d.legend('Tags');
        // Add in reverse order to verify effective registry order governs painted legend order.
        const drawnLead = key.tag('lead');
        const drawnSup = key.tag('sup');
        const drawnOt = key.tag('ot');
        await Promise.resolve();
        const legendRows = key.root.kids.map(li => ({
          k: li.dataset.lgK,
          swCls: li.kids[0].className,
          swText: li.kids[0].textContent,
          words: li.kids[1].textContent,
        }));

        // legend().entry also resolves effective mark overrides and omits hidden marks.
        const entryKey = d.legend('Entries');
        const supHost = d.el('span', {}, 'sup');
        const leadHost = d.el('span', {}, 'lead');
        const otHost = d.el('span', {}, 'ot');
        entryKey.entry(supHost, d.LEGEND_MARK_DEFAULTS[1]);
        entryKey.entry(leadHost, d.LEGEND_MARK_DEFAULTS[2]);
        entryKey.entry(otHost, d.LEGEND_MARK_DEFAULTS[3]);
        await Promise.resolve();
        const entryRows = entryKey.root.kids.map(li => ({
          k: li.dataset.lgK,
          swCls: li.kids[0].className,
          swText: li.kids[0].textContent,
          words: li.kids[1].textContent,
        }));

        console.log(JSON.stringify({
          visibleKeys: visible.map(m => m.key),
          allHidden: all.filter(m => !m.on).map(m => m.key),
          tagLead: {cls: tagLead.className, text: tagLead.textContent, tip: tagLead.dataset.tip},
          tagOt: {cls: tagOt.className, text: tagOt.textContent, tip: tagOt.dataset.tip},
          tagSup,
          tagVis: {cls: tagVis.className, text: tagVis.textContent, tip: tagVis.dataset.tip},
          symLead: {cls: symLead.className, text: symLead.textContent, aria: symLead.attrs['aria-label']},
          symOtLetters: {cls: symOtLetters.className, text: symOtLetters.textContent, aria: symOtLetters.attrs['aria-label']},
          regItems,
          drawnLead: {cls: drawnLead.className, text: drawnLead.textContent, lg: drawnLead.dataset.lg},
          drawnSup,
          drawnOt: {cls: drawnOt.className, text: drawnOt.textContent, lg: drawnOt.dataset.lg},
          legendRows,
          supStamped: supHost.dataset.lg ?? null,
          leadStamped: leadHost.dataset.lg ?? null,
          entryRows,
          trColour: d.legendMark('tr').colour,
        }));
        """
    )
    assert out['visibleKeys'] == ['ot', 'lead', 'tr', 'vis']
    assert out['allHidden'] == ['sup']
    assert out['tagLead'] == {'cls': 'wk-tag lead duty-teal', 'text': 'LD', 'tip': 'Lead clinician'}
    assert out['tagOt'] == {'cls': 'wk-tag ot duty-coral', 'text': 'EXT', 'tip': 'Extra session'}
    assert out['tagSup'] is None
    assert out['tagVis'] == {'cls': 'wk-tag vis duty-pink', 'text': 'VIS', 'tip': 'Visiting clinician'}
    assert out['symLead'] == {'cls': 'mi duty-teal', 'text': 'LD', 'aria': 'Lead clinician'}
    assert out['symOtLetters'] == {'cls': 'ml duty-coral', 'text': 'EXT', 'aria': 'Extra session'}
    assert out['regItems'] == [
        {'cls': 'mi duty-coral', 'short': 'EXT', 'aria': 'Extra session', 'label': 'Extra session'},
        {'cls': 'mi duty-teal', 'short': 'LD', 'aria': 'Lead clinician', 'label': 'Lead clinician'},
        {'cls': f"mi duty-{out['trColour']}", 'short': 'TR', 'aria': 'Trainee', 'label': 'Trainee'},
        {'cls': 'mi duty-pink', 'short': 'VIS', 'aria': 'Visiting clinician', 'label': 'Visiting clinician'},
    ]
    assert out['drawnSup'] is None
    assert out['drawnLead']['text'] == 'LD' and out['drawnLead']['lg'].endswith(':tag:lead')
    assert out['drawnOt']['text'] == 'EXT' and out['drawnOt']['lg'].endswith(':tag:ot')
    assert out['legendRows'] == [
        {'k': 'tag:ot', 'swCls': 'wk-tag ot duty-coral', 'swText': 'EXT', 'words': 'Extra session'},
        {'k': 'tag:lead', 'swCls': 'wk-tag lead duty-teal', 'swText': 'LD', 'words': 'Lead clinician'},
    ]
    assert out['supStamped'] is None
    assert out['leadStamped'] and out['leadStamped'].endswith(':mark:lead')
    assert out['entryRows'] == [
        {'k': 'mark:ot', 'swCls': 'mi duty-coral', 'swText': 'EXT', 'words': 'Extra session'},
        {'k': 'mark:lead', 'swCls': 'mi duty-teal', 'swText': 'LD', 'words': 'Lead clinician'},
    ]


@pytest.mark.parametrize('import_order', ['api_first', 'dom_first'])
def test_session_reset_restores_defaults_without_circular_tdz(client_modules, import_order):
    api_uri = (client_modules / 'api.js').as_uri()
    dom_uri = (client_modules / 'dom.js').as_uri()
    imports = (
        f"const a = await import({json.dumps(api_uri)}); const d = await import({json.dumps(dom_uri)});"
        if import_order == 'api_first'
        else f"const d = await import({json.dumps(dom_uri)}); const a = await import({json.dumps(api_uri)});"
    )
    out = run_node(
        GLOBALS + FAKE_DOM + imports
        + """
        d.configureLegendMarks([
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 0},
          {key: 'ot', on: false},
        ]);
        const overridden = {
          lead: d.legendMark('lead'),
          otTag: d.markTag('ot'),
          keys: d.legendMarks().map(m => m.key),
        };
        a.clearSessionState();
        const restored = {
          lead: d.legendMark('lead'),
          otTag: d.markTag('ot')?.textContent ?? null,
          keys: d.legendMarks().map(m => m.key),
        };
        // Re-configuring after a session reset still resets cleanly on the next sign-out.
        d.configureLegendMarks([{key: 'tr', short: 'FEL', label: 'Fellow'}]);
        const secondOverride = d.legendMark('tr').short;
        a.clearSessionState();
        const secondRestored = d.legendMark('tr').short;
        console.log(JSON.stringify({overridden, restored, secondOverride, secondRestored}));
        """
    )
    assert out['overridden']['lead'] == {
        'kind': 'mark', 'key': 'lead', 'short': 'LD', 'label': 'Lead clinician', 'colour': 'teal', 'on': True, 'order': 0,
    }
    assert out['overridden']['otTag'] is None
    assert out['overridden']['keys'] == ['tr', 'lead', 'sup']
    assert out['restored'] == {
        'lead': {'kind': 'mark', 'key': 'lead', 'short': 'TL', 'label': 'Team lead', 'colour': 'indigo', 'on': True, 'order': 2},
        'otTag': 'OT',
        'keys': ['tr', 'sup', 'lead', 'ot'],
    }
    assert out['secondOverride'] == 'FEL'
    assert out['secondRestored'] == 'TR'


def test_schedule_item_consumer_reads_effective_registry_overrides(client_modules):
    api_uri = (client_modules / 'api.js').as_uri()
    dom_uri = (client_modules / 'dom.js').as_uri()
    item_uri = (client_modules / 'schedule_item.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const a = await import({json.dumps(api_uri)});"
        + f"const d = await import({json.dumps(dom_uri)});"
        + f"const si = await import({json.dumps(item_uri)});"
        + """
        const ctx = {catalogues: {locations: [], services: [], assignment_types: []}};
        const shift = {
          id: 's1',
          start: '2026-10-20T08:00:00Z',
          end: '2026-10-20T12:00:00Z',
          assignment_type_id: 't1',
          type_snapshot: {name: 'Clinic'},
          participants: [{person_id: 'p1', team_lead: true, overtime: true}],
        };
        const props = [{key: 'lead', on: true, form: 'chip'}, {key: 'overtime', on: true, form: 'text'}];

        d.configureLegendMarks([
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 1},
          {key: 'ot', short: 'OVR', label: 'Extra hours', on: false},
        ]);
        const hiddenOtParts = si.itemParts(ctx, shift, 'p1', 'UTC', props);
        const hiddenOtWords = si.itemWords(hiddenOtParts);
        const key1 = d.legend('Item key');
        const hiddenOtNodes = si.itemNodes(hiddenOtParts, key1, () => 'it');
        await Promise.resolve();

        d.configureLegendMarks([
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 1},
          {key: 'ot', short: 'OVR', label: 'Extra hours', order: 0, on: true},
        ]);
        const bothParts = si.itemParts(ctx, shift, 'p1', 'UTC', props);
        const bothWords = si.itemWords(bothParts);
        const key2 = d.legend('Item key 2');
        const bothNodes = si.itemNodes(bothParts, key2, () => 'it');
        await Promise.resolve();

        a.clearSessionState();
        const resetParts = si.itemParts(ctx, shift, 'p1', 'UTC', props);
        const resetWords = si.itemWords(resetParts);
        console.log(JSON.stringify({
          hiddenOtParts: hiddenOtParts.map(p => [p.key, p.text]),
          hiddenOtWords,
          hiddenOtNodes: hiddenOtNodes.map(n => [n.dataset.part, n.className, n.textContent]),
          key1Rows: key1.root.kids.map(li => [li.dataset.lgK, li.kids[1].textContent]),
          bothParts: bothParts.map(p => [p.key, p.text]),
          bothWords,
          bothNodes: bothNodes.map(n => [n.dataset.part, n.className, n.textContent]),
          key2Rows: key2.root.kids.map(li => [li.dataset.lgK, li.kids[1].textContent]),
          resetParts: resetParts.map(p => [p.key, p.text]),
          resetWords,
        }));
        """
    )
    assert out['hiddenOtParts'] == [['lead', 'LD']]
    assert out['hiddenOtWords'] == ['Lead clinician']
    assert out['hiddenOtNodes'] == [['lead', 'wk-tag lead duty-teal', 'LD']]
    assert out['key1Rows'] == [['tag:lead', 'Lead clinician']]
    assert out['bothParts'] == [['lead', 'LD'], ['overtime', 'OVR']]
    assert out['bothWords'] == ['Lead clinician', 'Extra hours']
    assert out['bothNodes'] == [['lead', 'wk-tag lead duty-teal', 'LD'], ['overtime', 'it', 'OVR']]
    assert out['key2Rows'] == [['x:ot', 'Extra hours'], ['tag:lead', 'Lead clinician']]
    assert out['resetParts'] == [['lead', 'TL'], ['overtime', 'OT']]
    assert out['resetWords'] == ['Team lead', 'Overtime']


def test_dom_ts_legend_mark_shortcut_marker_and_stale_placeholder_are_removed():
    text = DOM_FILE.read_text(encoding='utf-8')
    assert not re.search(r'\bMARK_DEFAULTS\b', text)
    assert not re.search(r'shortcut:.*(?:LEGEND_KINDS|mark defaults|/api/legend)', text, re.I)
    assert 'export const LEGEND_MARK_DEFAULTS' in text
    assert 'export const LEGEND_ORDER' in text
    assert 'export function configureLegendMarks(' in text
    assert 'export function resetLegendMarks(' in text
    assert 'export function legendMarks(' in text
    assert 'export function legendMark(' in text


def test_shared_legend_groups_duty_entries_before_marks_states_layers_and_days(client_modules):
    dom_uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const d = await import({json.dumps(dom_uri)});"
        + """
        const key = d.legend('Key');
        // Deliberately contribute state/layer/day swatches BEFORE and BETWEEN duty swatches.
        key.mark(d.el('span'), 'weekend', 'lg-weekend', 'Weekend', d.LEGEND_ORDER.day);
        key.mark(d.el('span'), 'l:draft', 'duty-teal', 'Draft', d.LEGEND_ORDER.layer);
        key.mark(d.el('span'), 'c:t:m', 'duty-teal', 'Morning', d.LEGEND_ORDER.colour);
        key.mark(d.el('span'), 'open', 'duty-coral', 'Open places', d.LEGEND_ORDER.state);
        key.mark(d.el('span'), 'l:published', 'duty-sky', 'Published', d.LEGEND_ORDER.layer);
        key.mark(d.el('span'), 'c:t:a', 'duty-coral', 'Afternoon', d.LEGEND_ORDER.colour);
        key.tag('lead');
        key.mark(d.el('span'), 'closed', 'duty-slate', 'Session closed', d.LEGEND_ORDER.state);
        key.mark(d.el('span'), 'c:t:n', 'duty-pink', 'Night', d.LEGEND_ORDER.colour);
        key.mark(d.el('span'), 'diff', 'duty-sky', 'Differs from published', d.LEGEND_ORDER.state);
        await Promise.resolve();
        console.log(JSON.stringify({
          order: d.LEGEND_ORDER,
          rows: key.root.kids.map(li => [li.dataset.lgK, li.kids[1].textContent]),
        }));
        """
    )
    assert out['order'] == {'colour': 0, 'mark': 1, 'code': 2, 'state': 3, 'layer': 4, 'day': 5}
    assert out['rows'] == [
        ['c:t:m', 'Morning'],
        ['c:t:a', 'Afternoon'],
        ['c:t:n', 'Night'],
        ['tag:lead', 'Team lead'],
        ['closed', 'Session closed'],
        ['diff', 'Differs from published'],
        ['open', 'Open places'],
        ['l:draft', 'Draft'],
        ['l:published', 'Published'],
        ['weekend', 'Weekend'],
    ]


def test_day_and_month_schedule_legends_keep_duty_entries_together_before_states(client_modules):
    from .test_schedule_day_health import PY_NODE_PREAMBLE

    dom_uri = (client_modules / 'dom.js').as_uri()
    sched_uri = (client_modules / 'schedule.js').as_uri()
    week_uri = (client_modules / 'planner_week.js').as_uri()
    out = run_node(
        PY_NODE_PREAMBLE
        + f"const d = await import({json.dumps(dom_uri)});"
        + f"const sched = await import({json.dumps(sched_uri)});"
        + f"const wk = await import({json.dumps(week_uri)});"
        + """
        const ctx = {
          me: {
            person_id: 'p1',
            organisation: { timezone: 'UTC', week_start: 0 },
            department: { id: 'dept-1', display_settings: {} },
            roles: ['coordinator'],
          },
          catalogues: {
            people: [
              { id: 'p1', display_name: 'Clinician One', active: true },
              { id: 'p2', display_name: 'Clinician Two', active: true },
            ],
            locations: [
              { id: 'loc-a', name: 'Unit A' },
              { id: 'loc-b', name: 'Unit B' },
            ],
            services: [{ id: 'svc-1', name: 'General service' }],
            assignment_types: [
              { id: 't-m', name: 'Morning', short_code: 'M', colour: 'teal' },
              { id: 't-a', name: 'Afternoon', short_code: 'A', colour: 'coral' },
              { id: 't-o', name: 'On-call', short_code: 'OC', colour: 'pink' },
            ],
            categories: [],
            memberships: [],
            tags: [],
            tag_memberships: [],
          },
        };
        const hooks = {
          name: p => p?.display_name || 'Clinician',
          code: p => p?.id || '',
          details: () => {},
          selected: new Set(),
        };
        const period = { unit: 'day', anchor: '2026-10-20', days: ['2026-10-20'] };
        const makeShift = (id, typId, typName, locId, start, end, extra = {}) => ({
          id,
          assignment_type_id: typId,
          type_snapshot: { name: typName, short_code: typName[0], colour: typId === 't-m' ? 'teal' : typId === 't-a' ? 'coral' : 'pink', definition: {} },
          location_id: locId,
          service_ids: ['svc-1'],
          start,
          end,
          participants: [{ id: 'a-' + id, person_id: 'p1', start, end }],
          ...extra,
        });

        // 1. Draft day with Morning, Afternoon, On-call (default colourBy='type'): Draft never sits between Morning and Afternoon.
        wk.weekView.colourBy = 'type';
        wk.weekView.groupBy = 'location';
        const draftShifts = [
          makeShift('s1', 't-m', 'Morning', 'loc-a', '2026-10-20T08:00:00Z', '2026-10-20T12:00:00Z'),
          makeShift('s2', 't-a', 'Afternoon', 'loc-a', '2026-10-20T14:00:00Z', '2026-10-20T18:00:00Z'),
          makeShift('s3', 't-o', 'On-call', 'loc-b', '2026-10-20T20:00:00Z', '2026-10-20T23:00:00Z'),
        ];
        const draftView = sched.dayTimeline(ctx, { workspace: { id: 'w1', status: 'draft' }, shifts: draftShifts }, draftShifts, period, () => {}, hooks, () => {}, d.el('div'));
        await Promise.resolve();
        const draftLabels = draftView.root.querySelectorAll('.view-legend li[data-lg-entry]').map(li => [li.dataset.lgK, li.querySelector('.lg-words').textContent]);
        const draftSaid = draftView.root.querySelector('.view-legend').dataset.lgSaid.split(' ').filter(Boolean).map(k => k.slice(k.indexOf(':') + 1)).sort();

        // 2. Overlay day (Published + Draft) with Morning, Afternoon, On-call + Must fix + Team lead + Open + Changed + Closed.
        const overlayShifts = [
          makeShift('pub-1', 't-m', 'Morning', 'loc-a', '2026-10-20T08:00:00Z', '2026-10-20T12:00:00Z', { context: true }),
          makeShift('drf-1', 't-m', 'Morning', 'loc-a', '2026-10-20T08:00:00Z', '2026-10-20T12:00:00Z', {
            participants: [{ id: 'a-d1', person_id: 'p2', start: '2026-10-20T08:00:00Z', end: '2026-10-20T12:00:00Z', team_lead: true }],
          }),
          makeShift('drf-2', 't-a', 'Afternoon', 'loc-a', '2026-10-20T14:00:00Z', '2026-10-20T18:00:00Z', { participants: [] }),
          makeShift('drf-3', 't-o', 'On-call', 'loc-b', '2026-10-20T20:00:00Z', '2026-10-20T23:00:00Z', { cancelled: true }),
        ];
        const overlayData = {
          context: true,
          workspace: {
            id: 'w2',
            status: 'draft',
            validation: {
              findings: [{ shift_id: 'drf-1', severity: 'error', code: 'rule', message: 'Broken rule' }],
              coverage: [{ shift_id: 'drf-2', status: 'gap', required: 1, available_eligible: 0 }],
            },
          },
          shifts: overlayShifts,
        };
        const overlayView = sched.dayTimeline(ctx, overlayData, overlayShifts, period, () => {}, hooks, () => {}, d.el('div'));
        await Promise.resolve();
        const overlayLabels = overlayView.root.querySelectorAll('.view-legend li[data-lg-entry]').map(li => [li.dataset.lgK, li.querySelector('.lg-words').textContent]);
        const overlaySaid = overlayView.root.querySelector('.view-legend').dataset.lgSaid.split(' ').filter(Boolean).map(k => k.slice(k.indexOf(':') + 1)).sort();

        // 3. Time-of-day colouring where Unit A renders Afternoon before Unit B renders Morning: chronological time-of-day first, then Draft.
        wk.weekView.colourBy = 'time_of_day';
        const todShifts = [
          makeShift('tod-1', 't-a', 'Afternoon', 'loc-a', '2026-10-20T14:00:00Z', '2026-10-20T18:00:00Z'),
          makeShift('tod-2', 't-m', 'Morning', 'loc-b', '2026-10-20T08:00:00Z', '2026-10-20T12:00:00Z'),
          makeShift('tod-3', 't-o', 'On-call', 'loc-b', '2026-10-20T22:30:00Z', '2026-10-20T23:30:00Z'),
        ];
        const todView = sched.dayTimeline(ctx, { workspace: { id: 'w3', status: 'draft' }, shifts: todShifts }, todShifts, period, () => {}, hooks, () => {}, d.el('div'));
        await Promise.resolve();
        const todLabels = todView.root.querySelectorAll('.view-legend li[data-lg-entry]').map(li => [li.dataset.lgK, li.querySelector('.lg-words').textContent]);
        const todSaid = todView.root.querySelector('.view-legend').dataset.lgSaid.split(' ').filter(Boolean).map(k => k.slice(k.indexOf(':') + 1)).sort();
        wk.weekView.colourBy = 'type';

        // 4. Month calendar with duty chips and published/draft state dots: duty types first, then states and day cues.
        const monthHost = d.el('div');
        document.body.append(monthHost);
        await sched.calendarDays(ctx, monthHost, {
          view: 'month',
          anchor: '2026-10-20',
          today: '2026-10-20',
          selected: '2026-10-20',
          drafts: ['d1'],
          editId: 'd1',
          read: async () => ({
            starts_on: '2026-10-01',
            ends_on: '2026-11-01',
            timezone: 'UTC',
            sources: [
              { id: 'pub', kind: 'published', workspace_id: 'w-pub', name: 'Published rota', status: 'published', starts_on: '2026-10-01', ends_on: '2026-10-15', checked: true },
              { id: 'd1', kind: 'draft', workspace_id: 'd1', name: 'Next draft', status: 'draft', starts_on: '2026-10-15', ends_on: '2026-10-31', checked: true },
            ],
            days: {
              '2026-10-14': [{ source: 'pub', sessions: 1, open: 0, errors: 0, warnings: 0 }],
              '2026-10-15': [{ source: 'd1', sessions: 2, open: 0, errors: 0, warnings: 0, duties: [
                { assignment_type_id: 't-m', name: 'Morning', short_code: 'M', colour: 'teal', start: '2026-10-15T08:00:00Z', end: '2026-10-15T12:00:00Z' },
                { assignment_type_id: 't-a', name: 'Afternoon', short_code: 'A', colour: 'coral', start: '2026-10-15T14:00:00Z', end: '2026-10-15T18:00:00Z' },
              ] }],
              '2026-10-20': [{ source: 'd1', sessions: 1, open: 0, errors: 0, warnings: 0 }],
            },
            date_set_markers: {},
          }),
          pick: () => {},
          open: () => {},
        });
        await Promise.resolve();
        const monthLabels = monthHost.querySelectorAll('.view-legend li[data-lg-entry]').map(li => [li.dataset.lgK, li.querySelector('.lg-words').textContent]);
        const monthSaid = monthHost.querySelector('.view-legend').dataset.lgSaid.split(' ').filter(Boolean).map(k => k.slice(k.indexOf(':') + 1)).sort();

        console.log(JSON.stringify({ draftLabels, overlayLabels, todLabels, monthLabels, draftSaid, overlaySaid, todSaid, monthSaid }));
        """
    )
    assert out['draftLabels'] == [
        ['l:draft', 'Draft'],
    ]
    assert out['overlayLabels'] == [
        ['issue', 'Must fix'],
        ['tag:lead', 'Team lead'],
        ['closed', 'Session closed'],
        ['diff', 'Differs from published'],
        ['open', 'Open places'],
        ['l:draft', 'Draft'],
    ]
    assert out['todLabels'] == [
        ['c:d:M', 'Morning from 06:00'],
        ['c:d:A', 'Afternoon from 12:00'],
        ['c:d:N', 'Night from 21:00'],
        ['l:draft', 'Draft'],
    ]
    assert out['monthLabels'] == [
        ['d:t-m', 'Morning'],
        ['d:t-a', 'Afternoon'],
        ['s:', 'Published'],
        ['s:draft', 'Draft'],
        ['t:', 'No issues'],
        ['today', 'Today'],
    ]
    # What a drawn mark says in its own words (a duty beside its bar, "Draft starts 4") takes no room in the key, and is accounted for.
    duties = ['c:t:t-a', 'c:t:t-m', 'c:t:t-o']
    assert out['draftSaid'] == duties and out['overlaySaid'] == [*duties, 'l:published']
    assert out['todSaid'] == [] and out['monthSaid'] == ['start', 'weekend']


def test_people_grid_legend_keeps_time_of_day_and_duty_codes_grouped_without_interleaving(client_modules):
    from .test_schedule_day_health import PY_NODE_PREAMBLE

    dom_uri = (client_modules / 'dom.js').as_uri()
    week_uri = (client_modules / 'planner_week.js').as_uri()
    people_uri = (client_modules / 'planner_people.js').as_uri()
    out = run_node(
        PY_NODE_PREAMBLE
        + r"""
        globalThis.MutationObserver = globalThis.MutationObserver || class { observe(){} disconnect(){} };
        const _origCreate = document.createElement;
        document.createElement = t => {
          const n = _origCreate(t);
          if (n.style && !n.style.removeProperty) n.style.removeProperty = k => { delete n.style._props[k]; };
          return n;
        };
        const _clDesc = Object.getOwnPropertyDescriptor(N.prototype, 'classList');
        if (_clDesc?.get) Object.defineProperty(N.prototype, 'classList', {
          get() {
            const cl = _clDesc.get.call(this);
            if (!cl.toggle) cl.toggle = (c, f) => { const on = f === undefined ? !cl.contains(c) : !!f; on ? cl.add(c) : cl.remove(c); return on; };
            return cl;
          },
        });
        if (!N.prototype.before) N.prototype.before = function(...ns) {
          if (!this.parentElement) return;
          const idx = this.parentElement.kids.indexOf(this);
          if (idx < 0) return;
          const inserted = [];
          for (const n of ns) {
            if (n === null || n === undefined || n === false || n === '') continue;
            const node = (typeof n === 'string' || typeof n === 'number') ? document.createTextNode(String(n)) : n;
            node.remove(); node.parentElement = this.parentElement; inserted.push(node);
          }
          this.parentElement.kids.splice(idx, 0, ...inserted);
        };
        if (!N.prototype.prepend) N.prototype.prepend = function(...ns) {
          const inserted = [];
          for (const n of ns) {
            if (n === null || n === undefined || n === false || n === '') continue;
            const node = (typeof n === 'string' || typeof n === 'number') ? document.createTextNode(String(n)) : n;
            node.remove(); node.parentElement = this; inserted.push(node);
          }
          this.kids.unshift(...inserted);
        };
        """
        + f"const d = await import({json.dumps(dom_uri)});"
        + f"const wk = await import({json.dumps(week_uri)});"
        + f"const pp = await import({json.dumps(people_uri)});"
        + """
        const ctx = {
          permits: () => false,
          me: {
            person_id: 'p1',
            organisation: { timezone: 'UTC', week_start: 0 },
            department: { id: 'dept-1', display_settings: {} },
            roles: ['coordinator'],
          },
          catalogues: {
            people: [
              { id: 'p1', display_name: 'Clinician One', active: true },
              { id: 'p2', display_name: 'Clinician Two', active: true },
            ],
            locations: [{ id: 'loc-a', name: 'Unit A' }],
            services: [{ id: 'svc-1', name: 'General service' }],
            assignment_types: [
              { id: 't-m', name: 'Morning', short_code: 'M', colour: 'teal' },
              { id: 't-a', name: 'Afternoon', short_code: 'A', colour: 'coral' },
            ],
            categories: [
              { id: 'r1', name: 'Rank Alpha' },
              { id: 'r2', name: 'Rank Beta' },
            ],
            memberships: [
              { person_id: 'p1', category_id: 'r1' },
              { person_id: 'p2', category_id: 'r2' },
            ],
            tags: [],
            tag_memberships: [],
          },
        };
        d.setRankColours(ctx.catalogues.categories);
        const shifts = [
          {
            id: 's1',
            assignment_type_id: 't-a',
            type_snapshot: { name: 'Afternoon', short_code: 'A', colour: 'coral', definition: {} },
            location_id: 'loc-a',
            service_ids: ['svc-1'],
            start: '2026-10-20T14:00:00Z',
            end: '2026-10-20T18:00:00Z',
            cancelled: true,
            participants: [{ id: 'a1', person_id: 'p1', start: '2026-10-20T14:00:00Z', end: '2026-10-20T18:00:00Z' }],
          },
          {
            id: 's2',
            assignment_type_id: 't-m',
            type_snapshot: { name: 'Morning', short_code: 'M', colour: 'teal', definition: {} },
            location_id: 'loc-a',
            service_ids: ['svc-1'],
            start: '2026-10-20T08:00:00Z',
            end: '2026-10-20T12:00:00Z',
            context: true,
            participants: [{ id: 'a2', person_id: 'p2', start: '2026-10-20T08:00:00Z', end: '2026-10-20T12:00:00Z' }],
          },
        ];
        const data = { context: true, workspace: { id: 'w1', status: 'draft', starts_on: '2026-10-18', ends_on: '2026-10-25' }, shifts };
        const hooks = { name: p => p?.display_name || 'Clinician', code: p => p?.id || '', details: () => {}, selected: new Set() };

        wk.weekView.colourBy = 'time_of_day';
        const todRoot = pp.peopleTimeline(ctx, data, shifts, hooks, false, ['2026-10-20', '2026-10-24']);
        await Promise.resolve();
        const todLabels = todRoot.querySelectorAll('.view-legend li[data-lg-entry]').map(li => [li.dataset.lgK, li.querySelector('.lg-words').textContent]);
        const todSaid = todRoot.querySelector('.view-legend').dataset.lgSaid.split(' ').filter(Boolean).map(k => k.slice(k.indexOf(':') + 1)).sort();

        wk.weekView.colourBy = 'type';
        const typeRoot = pp.peopleTimeline(ctx, data, shifts, hooks, false, ['2026-10-20', '2026-10-24']);
        await Promise.resolve();
        const typeLabels = typeRoot.querySelectorAll('.view-legend li[data-lg-entry]').map(li => [li.dataset.lgK, li.querySelector('.lg-words').textContent]);
        const typeSaid = typeRoot.querySelector('.view-legend').dataset.lgSaid.split(' ').filter(Boolean).map(k => k.slice(k.indexOf(':') + 1)).sort();

        console.log(JSON.stringify({ todLabels, typeLabels, todSaid, typeSaid }));
        """
    )
    assert out['todLabels'] == [
        ['c:d:M', 'Morning from 06:00'],
        ['c:d:A', 'Afternoon from 12:00'],
        ['t:t-a', 'Afternoon'],
        ['t:t-m', 'Morning'],
        ['closed', 'Session closed'],
        ['ctx', 'Published, read-only'],
    ]
    assert out['typeLabels'] == [
        ['t:t-a', 'Afternoon'],
        ['t:t-m', 'Morning'],
        ['closed', 'Session closed'],
        ['ctx', 'Published, read-only'],
    ]
    assert out['todSaid'] == out['typeSaid'] == ['c:r:r1', 'c:r:r2', 'weekend']  # each rank is named on its group's heading
