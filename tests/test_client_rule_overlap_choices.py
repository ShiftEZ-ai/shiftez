"""Compiled-client and CSS regression tests for early duplicate-rule checking (before numbers) and
side-by-side overlap choices (Make it an exception, Change the existing rule, Keep both with a required reason).
Covers both the rule line editor (`rule_catalogue.ts`) and Needs attention (`rules_tree.ts`), including
Hard Limit 1 clinical safety enforcement (no exceptions on mandatory safety rules)."""
import json
import re
import subprocess
from pathlib import Path

from .test_client_rules_checkbox_reason import PREAMBLE

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'


def _run_node(client_modules, body: str):
    script = (
        PREAMBLE
        + f"const ui = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + f"const cat = await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});\n"
        + f"const tree = await import({json.dumps((client_modules / 'rules_tree.js').as_uri())});\n"
        + f"const gen = await import({json.dumps((client_modules / 'generated.js').as_uri())});\n"
        + "ui.setWeekStart(0, 'UTC');\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_early_line_check_detects_duplicates_and_overlaps_before_numbers_without_mutating_inputs(client_modules):
    got = _run_node(
        client_modules,
        r"""
        const workload = gen.RULE_CATALOGUE_V2.find(e => e.id === 'workload_limit');
        const safety = gen.RULE_CATALOGUE_V2.find(e => e.safety && !e.mixed_safety);
        const whereA = { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1'] }] };
        const whereB = { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-2'] }] };
        const rankWho = { match: 'all', conditions: [{ field: 'category_ids', op: 'any', values: ['cat-1'] }] };
        const tagWho = { match: 'all', conditions: [{ field: 'tags', op: 'any', values: ['tag-1'] }] };
        const personWho = { match: 'all', conditions: [{ field: 'person_ids', op: 'any', values: ['p-1'] }] };

        const existing = [
          { id: 'l-1', who: null, where: whereA, numbers: { max: { value: 5, level: 'mandatory' } }, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} },
          { id: 'l-2', who: rankWho, where: whereB, numbers: { max: { value: 4, level: 'mandatory' } }, weekdays: [0,1,2,3,4], starts_on: '2026-10-01', ends_on: '2026-11-01', settings: {} },
          { id: 'l-ended', who: null, where: whereA, numbers: { max: { value: 3, level: 'mandatory' } }, weekdays: [0,1,2,3,4,5,6], starts_on: '2026-01-01', ends_on: '2026-02-01', settings: {} },
        ];
        const beforeExisting = JSON.stringify(existing);

        // 1. Kind + where chosen, NO numbers yet, exact duplicate of l-1.
        const candDup = { id: 'l-new', who: null, where: whereA, numbers: {}, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };
        const beforeCand = JSON.stringify(candDup);
        const dupRes = cat.earlyLineCheck(workload, candDup, existing, '2026-10-04');

        // 2. Kind + where chosen, NO numbers yet, equal-tier overlap (tag vs rank at Clinic B).
        const candOverlap = { id: 'l-new-2', who: tagWho, where: whereB, numbers: {}, weekdays: [0,1,2,3,4], starts_on: '2026-10-10', ends_on: null, settings: {} };
        const overlapRes = cat.earlyLineCheck(workload, candOverlap, existing, '2026-10-04');

        // 3. Disjoint where (Clinic C): no match.
        const candDisjointWhere = { id: 'l-new-3', who: null, where: { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-9'] }] }, numbers: {}, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };
        const disjointWhereRes = cat.earlyLineCheck(workload, candDisjointWhere, existing, '2026-10-04');

        // 4. Disjoint weekdays (Fri/Sat vs Mon-Fri on l-2): no match.
        const candDisjointDays = { id: 'l-new-4', who: tagWho, where: whereB, numbers: {}, weekdays: [5,6], starts_on: '2026-10-10', ends_on: null, settings: {} };
        const disjointDaysRes = cat.earlyLineCheck(workload, candDisjointDays, existing, '2026-10-04');

        // 5. Disjoint dates (starts when l-2 ends): no match.
        const candDisjointDates = { id: 'l-new-5', who: tagWho, where: whereB, numbers: {}, weekdays: [0,1,2,3,4], starts_on: '2026-11-01', ends_on: null, settings: {} };
        const disjointDatesRes = cat.earlyLineCheck(workload, candDisjointDates, existing, '2026-10-04');

        // 6. Strictly narrower person exception on Clinic A before numbers: no unprompted conflict.
        const candExc = { id: 'l-new-6', who: personWho, where: whereA, numbers: {}, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };
        const excRes = cat.earlyLineCheck(workload, candExc, existing, '2026-10-04');

        // 7. Pure safety rule marks safety=true.
        const safetyExisting = [{ id: 's-1', who: null, where: whereA, numbers: { min: { value: 11, level: 'mandatory' } }, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} }];
        const safetyDup = cat.earlyLineCheck(safety, candDup, safetyExisting, '2026-10-04');

        // 8. keepBothNote deduplicates earlier Keep both entries cleanly.
        const note1 = cat.keepBothNote('', 'Both teams need separate caps');
        const note2 = cat.keepBothNote('Existing note\nKeep both: old reason', 'Updated approved rationale');

        console.log(JSON.stringify({
          unmutated: JSON.stringify(existing) === beforeExisting && JSON.stringify(candDup) === beforeCand,
          dup: dupRes.map(m => ({ kind: m.kind, existingId: m.existing.id, sameWhere: m.sameWhere, sameWho: m.sameWho, safety: m.safety })),
          overlap: overlapRes.map(m => ({ kind: m.kind, existingId: m.existing.id, sameWhere: m.sameWhere, sameWho: m.sameWho })),
          disjointWhere: disjointWhereRes.length,
          disjointDays: disjointDaysRes.length,
          disjointDates: disjointDatesRes.length,
          narrowException: excRes.length,
          safetyDup: safetyDup.map(m => ({ kind: m.kind, safety: m.safety })),
          note1,
          note2,
        }));
        """,
    )
    assert got['unmutated'] is True
    assert got['dup'] == [{'kind': 'duplicate', 'existingId': 'l-1', 'sameWhere': True, 'sameWho': True, 'safety': False}]
    assert got['overlap'] == [{'kind': 'overlap', 'existingId': 'l-2', 'sameWhere': True, 'sameWho': False}]
    assert got['disjointWhere'] == 0
    assert got['disjointDays'] == 0
    assert got['disjointDates'] == 0
    assert got['narrowException'] == 0
    assert got['safetyDup'] == [{'kind': 'duplicate', 'safety': True}]
    assert got['note1'] == 'Keep both: Both teams need separate caps'
    assert got['note2'] == 'Existing note\nKeep both: Updated approved rationale'


def test_overlap_card_offers_early_duplicate_actions_and_side_by_side_three_choices_with_required_reason(client_modules):
    got = _run_node(
        client_modules,
        r"""
        const workload = gen.RULE_CATALOGUE_V2.find(e => e.id === 'workload_limit');
        const safety = gen.RULE_CATALOGUE_V2.find(e => e.safety && !e.mixed_safety);
        const ctx = {
          catalogues: {
            people: [{ id: 'p-1', display_name: 'Dr. Elena Parker' }],
            services: [{ id: 's-1', name: 'Clinic A' }],
            categories: [{ id: 'cat-1', name: 'Senior' }],
            tags: [{ id: 'tag-1', name: 'Tag Alpha' }],
            locations: [], assignment_types: [], memberships: [],
          },
        };
        const names = cat.namer(ctx);
        const whereA = { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1'] }] };
        const existing = { id: 'l-1', who: null, where: whereA, numbers: { max: { value: 5, level: 'mandatory' } }, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };
        const draftDup = { id: 'l-new', who: null, where: whereA, numbers: {}, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };

        const btnNames = root => root.querySelectorAll('button').map(b => b.textContent.trim());
        const described = (root, b) => (b.getAttribute('aria-describedby') || '').split(' ').filter(Boolean)
          .map(id => root.querySelector('#' + id)?.textContent || document.body.querySelector('#' + id)?.textContent || '').join(' ').trim();

        // Case 1: Early duplicate before numbers on non-safety rule.
        let opened = 0, addedExc = 0;
        const earlyCard = cat.renderOverlapCard({
          e: workload,
          match: { kind: 'duplicate', existing, existingIndex: 0, safety: false, sameWhere: true, sameWho: true },
          current: draftDup, names, settings: {}, beforeNumbers: true, editable: true,
          onOpenExisting: () => { opened++; },
          onAddException: () => { addedExc++; },
        });
        document.body.append(earlyCard);
        const earlyButtons = btnNames(earlyCard);
        earlyCard.querySelectorAll('button').find(b => b.textContent === 'Open the existing rule').click();
        earlyCard.querySelectorAll('button').find(b => b.textContent === 'Add an exception').click();
        const earlyCols = earlyCard.querySelectorAll('.rc-overlap-col').length;
        const earlyLayout = earlyCard.querySelector('.rc-overlap-grid')?.getAttribute('data-overlap-layout');
        const earlyHasNoNum = earlyCard.textContent.includes('No number yet');
        earlyCard.remove();

        // Case 2: Early duplicate on pure safety rule -> never offers Add an exception (Hard Limit 1).
        const safetyExisting = { ...existing, numbers: { min: { value: 11, level: 'mandatory' } } };
        const safetyEarly = cat.renderOverlapCard({
          e: safety,
          match: { kind: 'duplicate', existing: safetyExisting, existingIndex: 0, safety: true, sameWhere: true, sameWho: true },
          current: draftDup, names, settings: {}, beforeNumbers: true, editable: true,
          onOpenExisting: () => {},
          onAddException: () => {},
        });
        document.body.append(safetyEarly);
        const safetyEarlyButtons = btnNames(safetyEarly);
        const safetyEarlyHasNotice = safetyEarly.textContent.includes('Safety');
        safetyEarly.remove();

        // Case 3: Side-by-side overlap with 3 choices; Keep both requires a reason (>= 3 chars).
        const lineRank = { id: 'l-r', who: { match: 'all', conditions: [{ field: 'category_ids', op: 'any', values: ['cat-1'] }] }, where: whereA, numbers: { max: { value: 5, level: 'mandatory' } }, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };
        const lineTag = { id: 'l-t', who: { match: 'all', conditions: [{ field: 'tags', op: 'any', values: ['tag-1'] }] }, where: whereA, numbers: { max: { value: 4, level: 'mandatory' } }, weekdays: [0,1,2,3,4,5,6], starts_on: null, ends_on: null, settings: {} };
        let keptReason = '';
        const overlapCard = cat.renderOverlapCard({
          e: workload,
          match: { kind: 'overlap', existing: lineRank, existingIndex: 0, safety: false, sameWhere: true, sameWho: false },
          current: lineTag, names, settings: {}, beforeNumbers: false, editable: true,
          onOpenExisting: () => {},
          onAddException: () => {},
          onKeepBoth: r => { keptReason = r; },
        });
        document.body.append(overlapCard);
        const overlapButtons = btnNames(overlapCard);
        overlapCard.querySelectorAll('button').find(b => b.textContent === 'Keep both').click();
        await new Promise(r => queueMicrotask(r));
        const textarea = overlapCard.querySelector('textarea');
        const confirmBtn = overlapCard.querySelectorAll('button').find(b => b.textContent === 'Confirm keep both');
        const disabledEmpty = !!confirmBtn.disabled;
        const whyEmpty = described(overlapCard, confirmBtn);
        textarea.value = 'No';
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        const disabledShort = !!confirmBtn.disabled;
        textarea.value = 'Both cohorts need independent limits';
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        const enabledValid = !confirmBtn.disabled;
        confirmBtn.click();
        const keptStatus = overlapCard.querySelector('.rc-overlap-kept')?.textContent || '';
        overlapCard.remove();

        // Case 4: Safety rule overlap never offers Make it an exception.
        const safetyOverlap = cat.renderOverlapCard({
          e: safety,
          match: { kind: 'overlap', existing: safetyExisting, existingIndex: 0, safety: true, sameWhere: true, sameWho: false },
          current: lineTag, names, settings: {}, beforeNumbers: false, editable: true,
          onOpenExisting: () => {},
          onAddException: () => {},
          onKeepBoth: () => {},
        });
        const safetyOverlapButtons = btnNames(safetyOverlap);

        console.log(JSON.stringify({
          earlyButtons, opened, addedExc, earlyCols, earlyLayout, earlyHasNoNum,
          safetyEarlyButtons, safetyEarlyHasNotice,
          overlapButtons, disabledEmpty, whyEmpty, disabledShort, enabledValid, keptReason, keptStatus,
          safetyOverlapButtons,
        }));
        """,
    )
    assert got['earlyButtons'] == ['Open the existing rule', 'Add an exception']
    assert got['opened'] == 1 and got['addedExc'] == 1
    assert got['earlyCols'] == 2 and got['earlyLayout'] == 'side-by-side' and got['earlyHasNoNum'] is True
    assert got['safetyEarlyButtons'] == ['Open the existing rule']
    assert got['safetyEarlyHasNotice'] is True
    assert got['overlapButtons'] == ['Make it an exception', 'Change the existing rule', 'Keep both']
    assert got['disabledEmpty'] is True
    assert got['whyEmpty'] == 'Give a reason (3 characters or more).'
    assert got['disabledShort'] is True
    assert got['enabledValid'] is True
    assert got['keptReason'] == 'Both cohorts need independent limits'
    assert 'Keeping both · Both cohorts need independent limits' in got['keptStatus']
    assert 'Make it an exception' not in got['safetyOverlapButtons']
    assert 'Change the existing rule' in got['safetyOverlapButtons']
    assert 'Keep both' in got['safetyOverlapButtons']


def test_needs_attention_renders_overlaps_side_by_side_with_three_choices_and_required_keep_both_reason(client_modules):
    got = _run_node(
        client_modules,
        r"""
        const tpl = gen.RULE_CATALOGUE_V2.find(e => e.id === 'workload_limit');
        const lineA = {
          id: 'line-a',
          who: { match: 'all', conditions: [{ field: 'category_ids', op: 'any', values: ['cat-1'] }] },
          where: { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1'] }] },
          numbers: { max: { value: 5, level: 'mandatory' } },
          weekdays: [0, 1, 2, 3, 4, 5, 6],
          settings: {},
        };
        const lineB = {
          id: 'line-b',
          who: { match: 'all', conditions: [{ field: 'tags', op: 'any', values: ['tag-1'] }] },
          where: { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1'] }] },
          numbers: { max: { value: 4, level: 'mandatory' } },
          weekdays: [0, 1, 2, 3, 4, 5, 6],
          settings: {},
        };
        const entry = {
          ...tpl,
          catalogue_version: 2,
          rule: { id: 'pol-1', revision: 1, status: 'active', definition: { rule: { kind: 'catalogue', on: true, settings: {}, lines: [lineA, lineB] } } },
          proposed: null,
          reach: { 'line-a': 2, 'line-b': 2 },
          people: 2,
          overlaps: 1,
        };
        const overlapIssue = {
          id: 'both:pol-1:line-a:line-b',
          kind: 'both',
          rule_id: 'pol-1',
          catalogue_id: tpl.id,
          lines: [0, 1],
          line_ids: ['line-a', 'line-b'],
          people: 2,
          facts: {},
          fixes: [{ kind: 'acknowledge', recommended: true, ops: [] }],
          fingerprint: 'fp-both-1',
          acknowledged: null,
        };
        const ackedIssue = {
          ...overlapIssue,
          id: 'both:pol-1:acked',
          fingerprint: 'fp-both-acked',
          acknowledged: { by: 'Dr. Elena Parker', by_id: 'coord-1', at: '2026-10-04T09:00:00Z', note: 'Reviewed separate team limits' },
        };
        const renderTree = (id, role, mode, issuesList) => {
          localStorage.setItem(`rota.rules.tree.${id}.dept-1`, JSON.stringify({
            mode, q: '', filters: {}, conditions: null, group: 'kind',
            sort: null, then_sort: [], open: [], wrap: [], hidden: [], order: [], widths: {},
            question_default: true,
          }));
          const navs = [];
          const ctx = {
            me: { identity_id: id, roles: [role], catalogue_version: 2, organisation: { id: 'org-1', week_start: 0, timezone: 'UTC' }, department: { id: 'dept-1', display_settings: { rule_catalogue: true } } },
            permits: (...keys) => keys.some(k => ui.hasAccess([role], k)),
            catalogues: {
              people: [{ id: 'p-1', display_name: 'Staff 01' }, { id: 'p-2', display_name: 'Staff 02' }],
              services: [{ id: 's-1', name: 'Clinic A' }],
              categories: [{ id: 'cat-1', name: 'Senior' }],
              tags: [{ id: 'tag-1', name: 'Tag Alpha' }],
              locations: [], assignment_types: [], memberships: [],
            },
            navigate: p => navs.push(p),
          };
          const host = document.createElement('div');
          document.body.append(host);
          tree.rulesDatabase(ctx, host, {
            day: '2026-10-04', catalogue_version: 2, families: [{ id: tpl.family, name: 'Workload' }],
            entries: [entry], attention: issuesList, attention_counts: { rules: 1, lines: 2 },
          }, { navigate: p => navs.push(p) }, role === 'coordinator', async () => {});
          return { host, navs };
        };

        // Coordinator in Needs attention
        const coord = renderTree('coord-1', 'coordinator', 'attention', [overlapIssue]);
        const row = coord.host.querySelector('li.rt-issue');
        const sideBySide = !!row.querySelector('.rt-ilines.rt-ilines-side[data-overlap-layout="side-by-side"]');
        const cards = row.querySelectorAll('.rt-iline.rt-iline-card').length;
        const actionButtons = row.querySelector('.rt-rec').querySelectorAll('button').map(b => b.textContent.trim());
        row.querySelectorAll('button').find(b => b.textContent === 'Make it an exception').click();
        row.querySelectorAll('button').find(b => b.textContent === 'Change the existing rule').click();
        row.querySelectorAll('button').find(b => b.textContent === 'Keep both').click();
        const dialog = document.body.querySelector('dialog');
        const dialogTitleId = dialog?.getAttribute('aria-labelledby') || '';
        const dialogHeading = (dialogTitleId && dialog?.querySelector('#' + dialogTitleId)?.textContent) || dialog?.querySelector('h2')?.textContent || dialog?.querySelector('h3')?.textContent || '';
        const reasonInput = dialog?.querySelector('textarea');
        const keepDialog = {
          opened: !!dialog,
          heading: dialogHeading,
          required: !!reasonInput?.required,
          minLength: Number(reasonInput?.minLength || 0),
        };
        dialog?.remove();
        coord.host.remove();

        // Read-only auditor in Acknowledged view preserves 'Keep both' static text and zero buttons.
        const audit = renderTree('audit-1', 'auditor', 'acknowledged', [ackedIssue]);
        const aRow = audit.host.querySelector('li.rt-issue');
        const auditChoice = aRow.querySelector('.rt-choice')?.textContent || '';
        const auditButtons = aRow.querySelector('.rt-acked').querySelectorAll('button').length;
        audit.host.remove();

        console.log(JSON.stringify({
          sideBySide, cards, actionButtons, navs: coord.navs, keepDialog,
          auditChoice, auditButtons,
        }));
        """,
    )
    assert got['sideBySide'] is True
    assert got['cards'] == 2
    assert got['actionButtons'] == ['Keep both', 'Make it an exception', 'Change the existing rule']
    assert got['navs'] == ['rules/workload_limit/line-b', 'rules/workload_limit/line-a']
    assert got['keepDialog'] == {'opened': True, 'heading': 'Keep both lines', 'required': True, 'minLength': 3}
    assert got['auditChoice'] == 'Keep both'
    assert got['auditButtons'] == 0


def test_overlap_side_by_side_css_uses_tokens_and_responsive_stacking():
    css = re.sub(r'/\*.*?\*/', '', APP_CSS.read_text(encoding='utf-8'), flags=re.S)
    assert re.search(r'\.rc-overlap-grid\s*\{[^}]*grid-template-columns\s*:\s*repeat\(2,minmax\(0,1fr\)\)', css)
    assert re.search(r'\.rt-ilines-side\s*\{[^}]*grid-template-columns\s*:\s*repeat\(2,minmax\(0,1fr\)\)', css)
    assert re.search(r'@media\(max-width:720px\)\s*\{\s*\.rc-overlap-grid\s*\{\s*grid-template-columns\s*:\s*minmax\(0,1fr\)\s*\}\s*\}', css)
    narrow = css[css.index('.tf-row,.rt-issue{'):]
    assert re.match(r'[^@]*?\.rt-ilines-side\{grid-template-columns:minmax\(0,1fr\)\}', narrow), 'side by side lines stack where a group does'
    assert re.search(r'\.rc-overlap-box\s*\{[^}]*border\s*:\s*2px\s+dashed\s+Highlight', css)


def test_only_copies_are_removed_several_at_once_and_a_line_without_effect_says_when_it_counts_again(client_modules):
    """A line that applies to no one, or is covered, was judged beside the others: it is removed alone, never with them."""
    got = _run_node(client_modules, r"""
        const tpl = gen.RULE_CATALOGUE_V2.find(e => e.id === 'workload_limit');
        const lineA = {
          id: 'line-a',
          who: { match: 'all', conditions: [{ field: 'category_ids', op: 'any', values: ['cat-1'] }] },
          where: { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1'] }] },
          numbers: { max: { value: 5, level: 'mandatory' } },
          weekdays: [0, 1, 2, 3, 4, 5, 6],
          settings: {},
        };
        const lineB = {
          id: 'line-b',
          who: { match: 'all', conditions: [{ field: 'tags', op: 'any', values: ['tag-1'] }] },
          where: { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1'] }] },
          numbers: { max: { value: 4, level: 'mandatory' } },
          weekdays: [0, 1, 2, 3, 4, 5, 6],
          settings: {},
        };
        const entry = {
          ...tpl,
          catalogue_version: 2,
          rule: { id: 'pol-1', revision: 1, status: 'active', definition: { rule: { kind: 'catalogue', on: true, settings: {}, lines: [lineA, lineB] } } },
          proposed: null,
          reach: { 'line-a': 2, 'line-b': 2 },
          people: 2,
          overlaps: 1,
        };
        const overlapIssue = {
          id: 'both:pol-1:line-a:line-b',
          kind: 'both',
          rule_id: 'pol-1',
          catalogue_id: tpl.id,
          lines: [0, 1],
          line_ids: ['line-a', 'line-b'],
          people: 2,
          facts: {},
          fixes: [{ kind: 'acknowledge', recommended: true, ops: [] }],
          fingerprint: 'fp-both-1',
          acknowledged: null,
        };
        const ackedIssue = {
          ...overlapIssue,
          id: 'both:pol-1:acked',
          fingerprint: 'fp-both-acked',
          acknowledged: { by: 'Dr. Elena Parker', by_id: 'coord-1', at: '2026-10-04T09:00:00Z', note: 'Reviewed separate team limits' },
        };
        const renderTree = (id, role, mode, issuesList) => {
          localStorage.setItem(`rota.rules.tree.${id}.dept-1`, JSON.stringify({
            mode, q: '', filters: {}, conditions: null, group: 'kind',
            sort: null, then_sort: [], open: [], wrap: [], hidden: [], order: [], widths: {},
            question_default: true,
          }));
          const navs = [];
          const ctx = {
            me: { identity_id: id, roles: [role], catalogue_version: 2, organisation: { id: 'org-1', week_start: 0, timezone: 'UTC' }, department: { id: 'dept-1', display_settings: { rule_catalogue: true } } },
            permits: (...keys) => keys.some(k => ui.hasAccess([role], k)),
            catalogues: {
              people: [{ id: 'p-1', display_name: 'Staff 01' }, { id: 'p-2', display_name: 'Staff 02' }],
              services: [{ id: 's-1', name: 'Clinic A' }],
              categories: [{ id: 'cat-1', name: 'Senior' }],
              tags: [{ id: 'tag-1', name: 'Tag Alpha' }],
              locations: [], assignment_types: [], memberships: [],
            },
            navigate: p => navs.push(p),
          };
          const host = document.createElement('div');
          document.body.append(host);
          tree.rulesDatabase(ctx, host, {
            day: '2026-10-04', catalogue_version: 2, families: [{ id: tpl.family, name: 'Workload' }],
            entries: [entry], attention: issuesList, attention_counts: { rules: 1, lines: 2 },
          }, { navigate: p => navs.push(p) }, role === 'coordinator', async () => {});
          return { host, navs };
        };

        const several = kind => {
          const lines = ['a', 'b', 'c'].map((id, i) => ({ ...lineB, id, numbers: { max: { value: 4 + (i > 1 ? 0 : 1), level: 'mandatory' } } }));
          entry.rule.definition.rule.lines = lines;
          const issue = (id, other) => ({ ...overlapIssue, id: kind + id, kind, line_ids: kind === 'shadowed' ? [id] : [id, other], lines: [lines.findIndex(l => l.id === id)],
            facts: kind === 'shadowed' ? { winners: ['c'], numbers: ['max'] } : {}, fingerprint: id,
            fixes: [{ kind: 'acknowledge', recommended: true, ops: [] }, { kind: 'remove', line_id: id, ops: [{ line_id: id, remove: true }] }] });
          const { host } = renderTree('coord-1', 'coordinator', 'attention', [issue('a', 'c'), issue('b', 'c')]);
          const more = host.querySelectorAll('.tf-more').filter(b => b.getAttribute('aria-expanded') === 'false');
          more.forEach(b => b.click());
          const said = { group: host.querySelectorAll('.tf-acts').flatMap(n => n.querySelectorAll('button').map(b => b.textContent.trim())),
            again: host.querySelectorAll('.rt-what-text').flatMap(n => n.querySelectorAll('button').map(b => b.getAttribute('data-tip'))).filter(t => t.startsWith('It can count again')),
            atRest: host.querySelectorAll('.rt-what-text').some(n => n.textContent.includes('count again')) };
          host.remove();
          return said;
        };
        console.log(JSON.stringify(Object.fromEntries(['duplicate', 'shadowed', 'no_effect'].map(k => [k, several(k)]))));
        """)
    assert got['duplicate'] == {'group': ['Propose to remove 2…', 'Keep all 2'], 'again': [], 'atRest': False}
    for kind in ('shadowed', 'no_effect'):
        assert not [b for b in got[kind]['group'] if 'remove' in b.lower()], (kind, got[kind])
        assert got[kind]['again'] == ['It can count again if people change group or line 3 changes.'] * 2 and not got[kind]['atRest'], kind
