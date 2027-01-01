"""Schedule Export dialog unit tests (Issue #3003): request payload construction, PublishedScheduleSource
with sequence, xlsx omitting grouping, segmented CSV vs client-side list CSV, error mapping (403/404/409/422/429),
and RFC 5987 UTF-8 Content-Disposition filename* extraction."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def run(client_modules):
    node = shutil.which('node')
    folder = client_modules

    def call(body, payload=None):
        script = (
            f"const api = await import({json.dumps((folder / 'api.js').as_uri())});"
            f"const exp = await import({json.dumps((folder / 'schedule_export.js').as_uri())});"
            f"const input = JSON.parse(process.argv[1]);"
            f"const out = (() => {{{body}}})();"
            f"console.log(JSON.stringify(out));"
        )
        out = subprocess.run([node, '--input-type=module', '-e', script, json.dumps(payload)],
                             capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)
    return call


def test_published_export_source_preserves_sequence_and_in_force_until(run):
    pub = {
        'id': 'pub-1', 'kind': 'published', 'workspace_id': 'ws-1', 'name': 'October rota',
        'status': 'published', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
        'in_force_until': '2026-10-11', 'sequence': 3, 'checked': True,
        'archived': True,
    }
    current, superseded = run(
        'return [exp.publishedExportSource(input, true), exp.publishedExportSource(input, false)];',
        pub,
    )
    assert current == {
        'kind': 'published', 'id': 'pub-1', 'sequence': 3, 'current': True, 'in_force_until': '2026-10-11',
    }
    assert superseded == {
        'kind': 'published', 'id': 'pub-1', 'sequence': 3, 'current': False, 'in_force_until': '2026-10-11',
    }


def test_list_csv_stays_client_side_while_xlsx_and_grouped_csv_use_server(run):
    out = run('''return [
        exp.isServerScheduleExport('print', 'list'),
        exp.isServerScheduleExport('png', 'list'),
        exp.isServerScheduleExport('csv', 'list'),
        exp.isServerScheduleExport('csv', 'day'),
        exp.isServerScheduleExport('csv', 'person'),
        exp.isServerScheduleExport('csv', 'service'),
        exp.isServerScheduleExport('xlsx', 'list'),
        exp.isServerScheduleExport('xlsx', 'day'),
    ];''')
    assert out == [False, False, False, True, True, True, True, True]


def test_build_request_omits_grouping_for_xlsx_and_requires_it_for_csv(run):
    draft_rota = {
        'source': {'kind': 'draft', 'id': 'ws-1', 'revision': 5},
        'name': 'Draft rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'draft': True,
    }
    out = run('''
        const xlsx = exp.buildScheduleExportRequest({
            rota: input, format: 'xlsx', grouping: 'day', what: 'rota', rangeMode: 'rota', teamRead: true,
        });
        const csvDay = exp.buildScheduleExportRequest({
            rota: input, format: 'csv', grouping: 'day', what: 'rota', rangeMode: 'rota', teamRead: true,
        });
        const csvPerson = exp.buildScheduleExportRequest({
            rota: input, format: 'csv', grouping: 'person', what: 'rota', rangeMode: 'rota', teamRead: true,
        });
        const csvService = exp.buildScheduleExportRequest({
            rota: input, format: 'csv', grouping: 'service', what: 'rota', rangeMode: 'rota', teamRead: true,
        });
        let threw = false;
        try {
            exp.buildScheduleExportRequest({rota: input, format: 'csv', what: 'rota', rangeMode: 'rota', teamRead: true});
        } catch { threw = true; }
        return {
            xlsx, hasGroupingKey: 'grouping' in xlsx,
            csvDay, csvPerson, csvService, threw,
        };
    ''', draft_rota)
    assert out['hasGroupingKey'] is False
    assert out['xlsx'] == {'source': {'kind': 'draft', 'id': 'ws-1', 'revision': 5}, 'format': 'xlsx'}
    assert out['csvDay'] == {'source': {'kind': 'draft', 'id': 'ws-1', 'revision': 5}, 'format': 'csv', 'grouping': 'day'}
    assert out['csvPerson']['grouping'] == 'person'
    assert out['csvService']['grouping'] == 'service'
    assert out['threw'] is True


def test_build_request_maps_range_shift_ids_and_role_scoped_person_id(run):
    pub_rota = {
        'source': {'kind': 'published', 'id': 'pub-9', 'sequence': 2, 'current': True, 'in_force_until': '2026-10-11'},
        'name': 'Published week', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'draft': False,
    }
    shifts = [
        {'id': 's-1', 'day': '2026-10-04', 'endDay': '2026-10-04'},
        {'id': 's-2', 'day': '2026-10-05', 'endDay': '2026-10-06'},  # overnight into Oct 6
        {'id': 's-2', 'day': '2026-10-05', 'endDay': '2026-10-06'},  # duplicate ignored
        {'id': 's-3', 'day': '2026-10-09', 'endDay': '2026-10-09'},
    ]
    my_shifts = [shifts[0]]
    out = run('''
        const {rota, shifts, myShifts} = input;
        const whole = exp.buildScheduleExportRequest({
            rota, format: 'xlsx', what: 'rota', rangeMode: 'rota', teamRead: true, shownShifts: shifts,
        });
        const shownFull = exp.buildScheduleExportRequest({
            rota, format: 'csv', grouping: 'day', what: 'shown', rangeMode: 'rota', teamRead: true,
            shownShifts: shifts, filteredPersonId: 'p-colleague',
        });
        const shownEmpty = exp.buildScheduleExportRequest({
            rota, format: 'csv', grouping: 'day', what: 'shown', rangeMode: 'rota', teamRead: true,
            shownShifts: [],
        });
        const shownDates = exp.buildScheduleExportRequest({
            rota, format: 'xlsx', what: 'shown', rangeMode: 'dates', customDates: ['2026-10-06', '2026-10-08'],
            teamRead: true, shownShifts: shifts,
        });
        const viewClampedFull = exp.buildScheduleExportRequest({
            rota, format: 'xlsx', what: 'rota', rangeMode: 'view', screenDays: ['2026-10-01', '2026-10-31'],
            teamRead: true,
        });
        const viewClampedPartial = exp.buildScheduleExportRequest({
            rota, format: 'xlsx', what: 'rota', rangeMode: 'view', screenDays: ['2026-10-01', '2026-10-06'],
            teamRead: true,
        });
        const teamMine = exp.buildScheduleExportRequest({
            rota, format: 'csv', grouping: 'person', what: 'mine', rangeMode: 'rota', teamRead: true,
            myPersonId: 'p-me', filteredPersonId: 'p-colleague',
        });
        const staffMine = exp.buildScheduleExportRequest({
            rota, format: 'xlsx', what: 'mine', rangeMode: 'rota', teamRead: false,
            myPersonId: 'p-staff', filteredPersonId: 'p-colleague', shownShifts: shifts, myShownShifts: myShifts,
        });
        const staffShown = exp.buildScheduleExportRequest({
            rota, format: 'csv', grouping: 'service', what: 'shown', rangeMode: 'rota', teamRead: false,
            myPersonId: 'p-staff', filteredPersonId: 'p-colleague', shownShifts: shifts, myShownShifts: myShifts,
        });
        return {whole, shownFull, shownEmpty, shownDates, viewClampedFull, viewClampedPartial, teamMine, staffMine, staffShown};
    ''', {'rota': pub_rota, 'shifts': shifts, 'myShifts': my_shifts})

    assert 'shift_ids' not in out['whole'] and 'range' not in out['whole'] and 'person_id' not in out['whole']
    assert out['shownFull']['shift_ids'] == ['s-1', 's-2', 's-3']
    assert out['shownFull']['person_id'] == 'p-colleague'
    assert out['shownEmpty']['shift_ids'] == []
    # Overnight shift s-2 (Oct 5..6) overlaps [2026-10-06, 2026-10-09); s-1 and s-3 do not.
    assert out['shownDates']['range'] == {'start': '2026-10-06', 'end': '2026-10-09'}
    assert out['shownDates']['shift_ids'] == ['s-2']
    # Screen wider than rota clamps to whole rota -> range omitted.
    assert 'range' not in out['viewClampedFull']
    # Screen partially overlapping rota clamps start to rota.starts_on with exclusive end.
    assert out['viewClampedPartial']['range'] == {'start': '2026-10-04', 'end': '2026-10-07'}
    # Team My duties sends own person_id and omits shift_ids.
    assert out['teamMine']['person_id'] == 'p-me' and 'shift_ids' not in out['teamMine']
    # Staff exports strictly scope to own person_id and own visible shifts, ignoring colleague filter.
    assert out['staffMine']['person_id'] == 'p-staff' and 'shift_ids' not in out['staffMine']
    assert out['staffShown']['person_id'] == 'p-staff' and out['staffShown']['shift_ids'] == ['s-1']


def test_a_server_file_is_told_what_the_view_leaves_out(run):
    """Counted in the dates chosen, by the sessions the file will hold; a whole rota and an unfiltered view have no line."""
    rota = {'source': {'kind': 'draft', 'id': 'ws-1', 'revision': 5}, 'name': 'Draft rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'draft': True}
    everything = [{'id': f's-{n}', 'day': f'2026-10-0{n}'} for n in range(4, 9)]
    out = run('''
        const {rota, all} = input, few = [all[0], all[3]];
        const said = more => exp.buildScheduleExportRequest({rota, format: 'xlsx', what: 'shown', rangeMode: 'rota', teamRead: true, myPersonId: 'p-me',
            shownShifts: few, allShifts: all, filters: ['Clinic A'], ...more}).filtered ?? null;
        return [said({}), said({filters: ['Clinic A', 'Clinic B', 'Clinic C']}), said({filters: []}),
            said({rangeMode: 'dates', customDates: ['2026-10-07', '2026-10-08']}), said({rangeMode: 'dates', customDates: ['2026-10-07', '2026-10-07']}),
            said({shownShifts: all}), said({shownShifts: all, filteredPersonId: 'p-1', filters: ['by person']}), said({shownShifts: all, filteredPersonId: 'p-1', filters: []}),
            said({shownShifts: all, hiddenDays: ['2026-10-10', '2026-10-04']}), said({hiddenDays: ['2026-10-10']}),
            said({rangeMode: 'dates', customDates: ['2026-10-05', '2026-10-07'], shownShifts: all, hiddenDays: ['2026-10-10']}), said({what: 'rota', hiddenDays: ['2026-10-10']}),
            said({what: 'rota'}), said({what: 'mine'}), said({what: 'mine', teamRead: false}), said({filters: ['x'.repeat(90)]}).length < 70];
    ''', {'rota': rota, 'all': everything})
    assert out == ['Clinic A · 2 of 5 sessions', 'Clinic A · Clinic B · +1 · 2 of 5 sessions', '2 of 5 sessions', 'Clinic A · 1 of 2 sessions', None,
                   None, 'by person · 1 person', '1 person', 'Without Sat, Sun', 'Clinic A · 2 of 5 sessions · Without Sat', None, None,
                   None, 'Only my duties', None, True]


def test_a_file_of_what_is_shown_says_that_its_sessions_are_whole_only_where_somebody_is_not_shown(run):
    assert run('return [exp.shownHereWords(1), exp.shownHereWords(3), exp.shownHereWords(1, true), exp.shownHereWords(3, true)];', None) == [
        'Shown here (1 session)', 'Shown here (3 sessions)', 'Shown here (1 session, with everybody on it)', 'Shown here (3 sessions, with everybody on them)']


def test_a_file_of_what_is_shown_is_of_the_days_shown(run):
    """It holds sessions of the screen's days alone, so it names no other days, whatever range is chosen."""
    rota = {'source': {'kind': 'draft', 'id': 'ws-1', 'revision': 5}, 'name': 'Draft rota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'draft': True}
    out = run('''
        const shown = [{id: 's-1', day: '2026-10-04', endDay: '2026-10-05'}, {id: 's-2', day: '2026-10-07', endDay: '2026-10-07'}];
        const asked = more => {const x = exp.buildScheduleExportRequest({rota: input, format: 'xlsx', what: 'shown', rangeMode: 'rota', teamRead: true,
            screenDays: ['2026-10-05', '2026-10-11'], shownShifts: shown, ...more}); return [x.range ? [x.range.start, x.range.end] : null, x.shift_ids ?? null];};
        const dates = (a, b) => ({rangeMode: 'dates', customDates: [a, b]});
        return [asked({}), asked({rangeMode: 'view'}), asked(dates('2026-10-01', '2026-10-31')), asked(dates('2026-10-06', '2026-10-31')), asked({what: 'rota', ...dates('2026-10-01', '2026-10-31')}), asked({what: 'rota'})];
    ''', rota)
    week = ['2026-10-05', '2026-10-12']
    assert out == [[week, ['s-1', 's-2']], [week, ['s-1', 's-2']], [week, ['s-1', 's-2']], [['2026-10-06', '2026-10-12'], ['s-2']],
                   [['2026-10-01', '2026-11-01'], None], [None, None]]


def test_schedule_export_error_mapping_for_403_404_409_422_and_429(run):
    now_ms = 1_791_000_000_000  # fixed synthetic timestamp for deterministic HTTP-date delta
    out = run('''
        const mk = (code, msg, status, details) => new api.ApiError(code, msg, status, details);
        return {
            stale: exp.scheduleExportErrorMessage(mk('STALE_REVISION', 'old', 409)),
            limit: exp.scheduleExportErrorMessage(mk('EXPORT_LIMIT', 'too big', 422)),
            range: exp.scheduleExportErrorMessage(mk('EXPORT_RANGE', 'bad dates', 422)),
            rateSec: exp.scheduleExportErrorMessage(mk('RATE_LIMITED', 'slow down', 429, {retry_after: '45'})),
            rateOne: exp.scheduleExportErrorMessage(mk('RATE_LIMITED', 'slow down', 429, {retry_after: '1'})),
            rateDate: exp.scheduleExportErrorMessage(mk('RATE_LIMITED', 'slow down', 429, {
                retry_after: new Date(input.nowMs + 30_000).toUTCString(),
            }), input.nowMs),
            rateNone: exp.scheduleExportErrorMessage(mk('RATE_LIMITED', 'slow down', 429)),
            forbidden: exp.scheduleExportErrorMessage(mk('FORBIDDEN', 'Staff can download only their own published duties', 403)),
            notFound: exp.scheduleExportErrorMessage(mk('NOT_FOUND', 'Publication not found', 404)),
        };
    ''', {'nowMs': now_ms})

    assert out['stale'] == 'The rota changed. Reload the schedule and try again.'
    assert '2,000 sessions' in out['limit'] and '25,000 rows' in out['limit']
    assert out['range'] == 'Choose dates within the selected rota.'
    assert out['rateSec'] == 'Too many downloads right now. Try again in 45 seconds.'
    assert out['rateOne'] == 'Too many downloads right now. Try again in 1 second.'
    assert out['rateDate'] == 'Too many downloads right now. Try again in 30 seconds.'
    assert out['rateNone'] == 'Too many downloads right now. Try again in a moment.'
    assert out['forbidden'] == 'Staff can download only their own published duties'
    assert 'no longer available' in out['notFound']


def test_content_disposition_utf8_filename_star_extraction_and_fallbacks(run):
    out = run('''return [
        api.contentDispositionFilename('attachment; filename="rota-draft.xlsx"; filename*=UTF-8\\'\\'rota-draft-%D9%81%D8%B1%D9%8A%D9%82-2026-10-04-2026-10-11.xlsx'),
        api.contentDispositionFilename('attachment; filename="rota-published.csv"; filename*=utf-8\\'en\\'rota%20october.csv'),
        api.contentDispositionFilename('attachment; filename="rota-published.csv"'),
        api.contentDispositionFilename('attachment; filename="fallback.csv"; filename*=UTF-8\\'\\'%E0%A4%A'),
        api.contentDispositionFilename('attachment; filename="safe.xlsx"; filename*=UTF-8\\'\\'dir%2Fsub%5Cfile.xlsx'),
        api.contentDispositionFilename(null),
        exp.fallbackScheduleExportFilename({name: 'October / team', draft: false, starts_on: '2026-10-04', ends_on: '2026-10-11'}, 'xlsx'),
        exp.fallbackScheduleExportFilename({name: 'October rota', draft: true, starts_on: '2026-10-04', ends_on: '2026-10-11'}, 'csv', 'service'),
    ];''')
    assert out[0] == 'rota-draft-فريق-2026-10-04-2026-10-11.xlsx'
    assert out[1] == 'rota october.csv'
    assert out[2] == 'rota-published.csv'
    assert out[3] == 'fallback.csv'
    assert out[4] == 'dir-sub-file.xlsx'
    assert out[5] == ''
    assert out[6] == 'rota-published-October - team-2026-10-04-2026-10-11.xlsx'
    assert out[7] == 'rota-draft-October rota-service-2026-10-04-2026-10-11.csv'


def test_schedule_ts_uses_generated_published_schedule_source():
    text = (ROOT / 'apps/web/src/schedule.ts').read_text(encoding='utf-8')
    assert 'PublishedScheduleSource' in text
    assert 'type Source=PublishedScheduleSource|DraftScheduleSource;' in text


def test_png_page_choices_default_to_all_pages_zip_when_multipage(run):
    out = run('''
        const px = {width: 1123, height: 794};
        return {
            choices0: exp.pngPageChoices(0),
            choices1: exp.pngPageChoices(1),
            choices3: exp.pngPageChoices(3),
            savesZip: [
                exp.pngSavesZip(0, 'all'),
                exp.pngSavesZip(1, 'all'),
                exp.pngSavesZip(2, 'all'),
                exp.pngSavesZip(2, 1),
            ],
            onePage: exp.pngSaveCopy(1, 'all', px, false, ''),
            multiAllDesktop: exp.pngSaveCopy(3, 'all', px, false, ' · Leave may be incomplete'),
            multiAllPhone: exp.pngSaveCopy(3, 'all', px, true, ''),
            multiSingleDesktop: exp.pngSaveCopy(3, 2, px, false, ''),
            multiSinglePhone: exp.pngSaveCopy(3, 1, px, true, ''),
            emptyDraw: exp.pngSaveCopy(0, 'all', px, false, ''),
        };
    ''')
    assert out['choices0'] == []
    assert out['choices1'] == []
    assert out['choices3'] == [
        {'value': 'all', 'label': 'All pages (.zip)'},
        {'value': '1', 'label': 'Page 1 of 3'},
        {'value': '2', 'label': 'Page 2 of 3'},
        {'value': '3', 'label': 'Page 3 of 3'},
    ]
    assert out['savesZip'] == [False, False, True, False]
    assert out['onePage'] == {'button': 'Save PNG', 'summary': '1 page · 1123 × 794 px'}
    assert out['multiAllDesktop'] == {
        'button': 'Save images (.zip)',
        'summary': '3 pages (.zip) · 1123 × 794 px · Leave may be incomplete',
    }
    assert out['multiAllPhone'] == {
        'button': 'Save (.zip)',
        'summary': '3 pages (.zip) · 1123 × 794 px',
    }
    assert out['multiSingleDesktop'] == {'button': 'Save PNG', 'summary': 'Page 2 of 3 · 1123 × 794 px'}
    assert out['multiSinglePhone'] == {'button': 'Save PNG', 'summary': 'Page 1 of 3 · 1123 × 794 px'}
    assert out['emptyDraw']['button'] == 'Save PNG'
