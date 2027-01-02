"""Read-only, bounded CSV/XLSX extraction; no workbook code or formula is executed.

Supported layouts: complete sessions, named person/date/code columns (optional clinic and times),
people down rows with dates across columns, and the transposed grid. Dates use
ISO, unambiguous day/month/year, or named months; day numbers need one known
month. A grid cell is one duty code, optionally ``code @ clinic``. Complex cells
and ambiguous dates remain unparsed instead of inventing assignments.
"""
from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import math
import posixpath
import re
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import PurePath
from xml.etree import ElementTree as ET

from packages.contracts.schemas import MAX_SHIFT_SERVICES, MAX_WORKSPACE_DAYS, SCORE_CHECK_LIMITS, validate_duty_end_date
from packages.domain.validation import person_active_on
from .staff_import import match_key


REFERENCE_SHEET = 'Reference'
TEMPLATE_VERSION = '1'
REFERENCE_SECTIONS = {
    'People': ('name', 'short code'),
    'Duty Types': ('name', 'default start', 'default end'),
    'Locations': ('name',),
    'Services / Clinics': ('name',),
}
MAX_FILE_BYTES = SCORE_CHECK_LIMITS['file_bytes']
MAX_EXPANDED_BYTES = 40 * 1024 * 1024
MAX_PART_BYTES = 10 * 1024 * 1024
MAX_ZIP_PARTS = 512
MAX_ROWS = 10000
MAX_COLUMNS = 512
MAX_CELLS = 100000
MAX_CELL_CHARS = 10000
MAX_WORKBOOK_CELLS = 5 * MAX_CELLS  # empty ones too: a formatted sheet writes many
MAX_TEXT_CHARS = MAX_FILE_BYTES  # one shared text can stand in every cell
MAX_FORMAT_CHARS = 255  # Excel's own limit
FORMAT_LITERALS = re.compile(r'"[^"]*"|\\.|\[[^][]*\]')  # linear, also for brackets that never close
SPREADSHEET_EXTENSIONS = frozenset({'.csv', '.tsv', '.xlsx'})


class ScoreCheckParseError(ValueError):
    """An upload is invalid, unsafe, too large, or an unsupported file format."""


class EmptySpreadsheet(ScoreCheckParseError):
    """The upload has no populated cells."""


@dataclass
class PreparedScoreCheckFile:
    file_ref: str
    sha256: str
    sheets: dict[str, dict[tuple[int, int], str]] = field(repr=False)
    unparsed: list[dict] = field(default_factory=list, repr=False)
    stored: int = field(default=0, repr=False)
    chars: int = field(default=0, repr=False)

    @property
    def cell_values(self):
        return {f"{sheet}!{_column(col)}{row}": value
                for sheet, cells in self.sheets.items() for (row, col), value in cells.items()}

    @property
    def cell_refs(self):
        return frozenset(self.cell_values)

    @property
    def text(self):
        return json.dumps(self.cell_values, ensure_ascii=False)


def _column(number):
    result = ''
    while number:
        number, letter = divmod(number - 1, 26)
        result = chr(65 + letter) + result
    return result


def _coordinates(value):
    match = re.fullmatch(r'([A-Z]+)([1-9][0-9]*)', value)
    if not match or len(value) > 12:
        raise ScoreCheckParseError('Invalid worksheet cell reference')
    col = 0
    for letter in match[1]:
        col = col * 26 + ord(letter) - 64
    row = int(match[2])
    if row > MAX_ROWS or col > MAX_COLUMNS:
        raise ScoreCheckParseError('The spreadsheet has too many rows or columns')
    return row, col


def _store(prepared, sheet, row, col, value, reason='', *, literal=False):
    if row > MAX_ROWS or col > MAX_COLUMNS:
        raise ScoreCheckParseError('The spreadsheet has too many rows or columns')
    value = str(value).strip()
    if not value:
        return
    if len(value) > MAX_CELL_CHARS or '\x00' in value:
        raise ScoreCheckParseError('A spreadsheet cell is too long or contains NUL characters')
    cells = prepared.sheets[sheet]
    if (row, col) in cells:
        raise ScoreCheckParseError('Duplicate worksheet cell reference')
    cells[row, col] = value
    prepared.stored += 1
    prepared.chars += len(value)
    if prepared.stored > MAX_CELLS:
        raise ScoreCheckParseError('The spreadsheet has too many populated cells')
    if prepared.chars > MAX_TEXT_CHARS:
        raise ScoreCheckParseError('The spreadsheet has too much text')
    if reason or (not literal and value.startswith('=')):
        prepared.unparsed.append({'file_ref': prepared.file_ref,
            'cell_ref': f'{sheet}!{_column(col)}{row}', 'value': value,
            'reason': reason or 'Formula cells are not evaluated; replace with a value'})


def _xml(archive, name):
    try:
        with archive.open(name) as stream:
            content = stream.read(MAX_PART_BYTES + 1)
    except (KeyError, RuntimeError, zipfile.BadZipFile, NotImplementedError, zlib.error) as exc:
        raise ScoreCheckParseError('The XLSX contains an unreadable workbook part') from exc
    if len(content) > MAX_PART_BYTES:
        raise ScoreCheckParseError('An expanded workbook part is too large')
    if b'\x00' in content or re.search(br'<!\s*(?:DOCTYPE|ENTITY)\b', content, re.I):
        raise ScoreCheckParseError('Workbook XML declarations or encoding are unsafe')
    try:
        return ET.fromstring(content)
    except (ET.ParseError, ValueError, RecursionError) as exc:
        raise ScoreCheckParseError('The XLSX contains malformed XML') from exc


def _part_path(target):
    target = target.replace('\\', '/')
    result = posixpath.normpath(target.lstrip('/') if target.startswith('/') else 'xl/' + target)
    if not result.startswith('xl/') or '?' in result or '#' in result or ':' in result:
        raise ScoreCheckParseError('Invalid workbook part path')
    return result


def check_workbook_room(data: bytes, *, extra_bytes: int, total_chars: int):
    """Reserve room for edits in a generated workbook, including the largest expanded part.

    For the server's own output only. Untrusted uploads must go through prepare_score_check_file.
    """
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        sizes = [part.file_size for part in archive.infolist()]
    if (max(sizes) + extra_bytes > MAX_PART_BYTES or sum(sizes) + extra_bytes > MAX_EXPANDED_BYTES
            or len(data) + extra_bytes > MAX_FILE_BYTES or total_chars > MAX_TEXT_CHARS):
        raise ScoreCheckParseError('The workbook would be too large after editing')


def _xlsx_text(element):
    # Undo Excel's quoting of a literal _xHHHH_ exactly once per text run.
    # Never reinterpret the resulting name (e.g. _x0041_) as a character code.
    return ''.join(re.sub(r'_x005[Ff]_(?=x[0-9a-fA-F]{4}_)', '_', t.text or '')
                   for t in element.findall('.//{*}t'))


def _xlsx(data, prepared, *, times=True, text_and_days=False, flat_table=False):
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ScoreCheckParseError('The file is not a valid XLSX workbook') from exc
    with archive:
        parts = archive.infolist()
        if (len(parts) > MAX_ZIP_PARTS or len({p.filename for p in parts}) != len(parts)
                or sum(p.file_size for p in parts) > MAX_EXPANDED_BYTES
                or any(p.file_size > MAX_PART_BYTES or p.flag_bits & 1
                       or p.file_size > max(p.compress_size, 1) * 200 for p in parts)):
            raise ScoreCheckParseError('The expanded workbook exceeds safe archive limits')
        if flat_table and any(p.filename.lower().endswith('.bin') for p in parts):
            raise ScoreCheckParseError('Save a copy without binary parts such as printer settings, macros or embedded objects')
        workbook = _xml(archive, 'xl/workbook.xml')
        relationships = _xml(archive, 'xl/_rels/workbook.xml.rels')
        targets = {}
        for rel in relationships:
            if rel.get('TargetMode') == 'External':
                raise ScoreCheckParseError('External workbook links are not supported')
            if not rel.get('Id') or rel.get('Id') in targets:
                raise ScoreCheckParseError('Workbook relationship identifiers must be unique')
            targets[rel.get('Id')] = _part_path(rel.get('Target', ''))
        shared = []
        shared_path = next((targets[r.get('Id')] for r in relationships
                            if r.get('Type', '').endswith('/sharedStrings')), 'xl/sharedStrings.xml')
        if shared_path in archive.namelist():
            shared = [_xlsx_text(el) for el in _xml(archive, shared_path)]
        styles_path = next((targets[r.get('Id')] for r in relationships
                            if r.get('Type', '').endswith('/styles')), 'xl/styles.xml')
        date_styles, time_styles, stamp_styles = set(), set(), set()
        if styles_path in archive.namelist():
            styles = _xml(archive, styles_path)
            formats = {}
            for el in styles.findall('./{*}numFmts/{*}numFmt'):
                code = el.get('formatCode', '')
                if len(code) > MAX_FORMAT_CHARS:
                    raise ScoreCheckParseError('A workbook number format is too long')
                formats[int(el.get('numFmtId'))] = FORMAT_LITERALS.sub('', code).lower()
            for index, style in enumerate(styles.findall('./{*}cellXfs/{*}xf')):
                fmt = int(style.get('numFmtId', '0'))
                pattern = formats.get(fmt, '')
                if fmt in {*range(14, 18), 22, *range(27, 37), *range(50, 59)} or re.search('[yd]', pattern):
                    date_styles.add(index)
                    if times and (fmt == 22 or re.search('[hs]', pattern)):
                        stamp_styles.add(index)  # shows a time beside its date
                elif fmt in {*range(18, 22), 45, 46, 47} or re.search('[hs]', pattern):
                    time_styles.add(index)
        props = workbook.find('./{*}workbookPr')
        epoch = date(1904, 1, 1) if props is not None and props.get('date1904') in ('1', 'true') else None
        read, cell_count, sheet_names = set(), 0, set()
        for sheet in workbook.findall('./{*}sheets/{*}sheet'):
            name = sheet.get('name', '')
            if not name or len(name) > 100 or '!' in name or name in sheet_names:
                raise ScoreCheckParseError('Workbook sheet names must be unique and unambiguous')
            sheet_names.add(name)
            rel_id = next((v for k, v in sheet.attrib.items() if k.endswith('}id')), None)
            if rel_id not in targets:
                raise ScoreCheckParseError('The workbook is missing a worksheet')
            if targets[rel_id] in read:
                raise ScoreCheckParseError('Workbook sheets must not share one worksheet')
            read.add(targets[rel_id])
            if flat_table and sheet.get('state', 'visible') != 'visible':
                raise ScoreCheckParseError('Use visible worksheets only')
            if sheet.get('state', 'visible') in {'hidden', 'veryHidden'}:
                continue
            prepared.sheets[name] = {}
            worksheet = _xml(archive, targets[rel_id])
            if flat_table and worksheet.find('./{*}mergeCells/{*}mergeCell') is not None:
                raise ScoreCheckParseError('Unmerge cells so each edit belongs to just one row and column')
            cells = worksheet.findall('./{*}sheetData/{*}row/{*}c')
            cell_count += len(cells)
            if cell_count > MAX_WORKBOOK_CELLS:
                raise ScoreCheckParseError('The spreadsheet has too many cells')
            cell_sources = {}
            for cell in cells:
                row, col = _coordinates(cell.get('r', ''))
                kind = cell.get('t', '')
                raw = cell.findtext('./{*}v', '')
                reason = ''
                if cell.find('./{*}f') is not None:
                    raw = '=' + cell.findtext('./{*}f', '')
                    reason = 'Formula cells are not evaluated; replace with a value'
                elif flat_table and kind not in ('s', 'inlineStr', '', 'n', 'd', 'str'):
                    raise ScoreCheckParseError('Use text or dates instead of errors or logical values')
                elif kind == 's':
                    try:
                        index = int(raw)
                        if index < 0:
                            raise ValueError
                        raw = shared[index]
                    except (ValueError, IndexError) as exc:
                        raise ScoreCheckParseError('Invalid workbook shared string reference') from exc
                elif kind == 'inlineStr':
                    raw = ''.join(_xlsx_text(el) for el in cell.findall('./{*}is'))
                elif kind == 'e':
                    reason = 'Workbook cell contains an error'
                elif raw and kind in ('', 'n'):
                    style = int(cell.get('s', '0'))
                    if style in date_styles or style in time_styles:
                        try:
                            number = float(raw)
                            if not math.isfinite(number) or number < 0:
                                raise ValueError
                            if text_and_days and (style not in date_styles or not number.is_integer()):
                                raise ValueError
                            if style in date_styles:
                                if epoch is None and int(number) == 60:
                                    raise ValueError  # Excel's fictional 1900-02-29.
                                base = epoch or (date(1899, 12, 31) if number < 60 else date(1899, 12, 30))
                                # Kept to the minute, as a time of its own is; the last half minute of a day is the next day's.
                                minutes = round((number - int(number)) * 1440) if style in stamp_styles else 0
                                raw = (base + timedelta(days=int(number) + minutes // 1440)).isoformat()
                                if style in stamp_styles:
                                    raw += f' {minutes % 1440 // 60:02}:{minutes % 60:02}'
                            elif 0 <= number <= 1 and abs(number * 1440 - round(number * 1440)) < .00001:
                                minutes = round(number * 1440)
                                raw = f'{minutes // 60:02}:{minutes % 60:02}'
                            else:
                                raise ValueError
                        except (ValueError, OverflowError):
                            reason = 'Unsupported spreadsheet date or time value'
                    elif text_and_days:
                        reason = 'Format identifiers as Text in Excel and re-enter the original digits, including zeros.'
                elif raw and text_and_days and kind != 'str':
                    reason = 'Use text or a whole day.'

                literal = kind in ('s', 'inlineStr') and not reason
                _store(prepared, name, row, col, raw, reason, literal=literal)
                if raw:
                    cell_sources[row, col] = reason, literal
            for merged in worksheet.findall('./{*}mergeCells/{*}mergeCell'):
                if text_and_days:
                    raise ScoreCheckParseError('Unmerge cells before reviewing changes.')
                refs = merged.get('ref', '').split(':')
                if len(refs) == 1 and refs[0]:
                    refs.append(refs[0])
                if len(refs) != 2:
                    raise ScoreCheckParseError('Invalid merged worksheet cell reference')
                start_row, start_col = _coordinates(refs[0])
                end_row, end_col = _coordinates(refs[1])
                if start_row > end_row or start_col > end_col:
                    raise ScoreCheckParseError('Invalid merged worksheet cell reference')
                if ((end_row - start_row + 1) * (end_col - start_col + 1)
                        > MAX_CELLS):
                    raise ScoreCheckParseError('The spreadsheet has too many populated cells')
                value = prepared.sheets[name].get((start_row, start_col))
                if value is None:
                    continue
                reason, literal = cell_sources[start_row, start_col]
                for row in range(start_row, end_row + 1):
                    for col in range(start_col, end_col + 1):
                        if (row, col) not in prepared.sheets[name]:
                            _store(prepared, name, row, col, value, reason, literal=literal)
                            cell_sources[row, col] = reason, literal


def prepare_score_check_file(data: bytes, filename: str, *, file_ref: str | None = None, times: bool = True,
                             text_and_days: bool = False, flat_table: bool = False):
    """Keep bounded source values and exact references for deterministic/AI validation.

    `text_and_days`: preserve exact identifiers and explicit actions in correction sheets. Excel numbers
    can lose leading zeros and merged cells would copy an action into other rows.
    `flat_table`: for editable tables, refuse hidden sheets and merged cells rather than
    dropping sheets or propagating a value into adjacent records.
    `times`: whether a workbook cell with a date and a time keeps its time.
    The score check wants the time: a duty has a start and an end.
    The leave import wants the day: leave is entered by whole days, and other programs write a day as its midnight.
    Staff and session imports take CSV text and the sheet takes pasted text, so neither comes through here.
    """
    if not data:
        raise EmptySpreadsheet('Files must contain data and be at most 10 MiB')
    if len(data) > MAX_FILE_BYTES:
        raise ScoreCheckParseError('Files must contain data and be at most 10 MiB')
    file_ref = file_ref or filename
    if not file_ref or len(file_ref) > 300:
        raise ScoreCheckParseError('File reference must contain at most 300 characters')
    prepared = PreparedScoreCheckFile(file_ref, hashlib.sha256(data).hexdigest(), {})
    extension = PurePath(filename).suffix.casefold()
    if extension == '.xlsx':
        try:
            _xlsx(data, prepared, times=times, text_and_days=text_and_days, flat_table=flat_table)
        except (ValueError, OverflowError, TypeError, zipfile.BadZipFile) as exc:
            if isinstance(exc, ScoreCheckParseError):
                raise
            raise ScoreCheckParseError('The XLSX contains invalid workbook values') from exc
    elif extension in SPREADSHEET_EXTENSIONS:
        try:
            text = data.decode('utf-8-sig')
            if '\x00' in text:
                raise ScoreCheckParseError('CSV files cannot contain NUL characters')
            try:
                dialect = csv.Sniffer().sniff(text[:8192], delimiters=',;\t')
                delimiter = dialect.delimiter
            except csv.Error:
                delimiter = '\t' if extension == '.tsv' else max(',;\t', key=text.count)
            prepared.sheets['CSV'] = {}
            for row, values in enumerate(csv.reader(io.StringIO(text, newline=''), delimiter=delimiter, strict=True), 1):
                if row > MAX_ROWS or len(values) > MAX_COLUMNS:
                    raise ScoreCheckParseError('The spreadsheet has too many rows or columns')
                for col, value in enumerate(values, 1):
                    _store(prepared, 'CSV', row, col, value)
        except (UnicodeDecodeError, csv.Error) as exc:
            raise ScoreCheckParseError('This CSV could not be read. In Excel, save the sheet as “CSV UTF-8” and choose it again.') from exc
    else:
        raise ScoreCheckParseError('Deterministic extraction supports CSV, TSV and XLSX files')
    if not any(prepared.sheets.values()):
        raise EmptySpreadsheet('The spreadsheet contains no populated cells')
    return prepared


def spreadsheet_table(prepared, sheet):
    """Return a worksheet as sparse cells, retaining file row numbers and read findings."""
    rows = {}
    for (row, column), value in prepared.sheets[sheet].items():
        rows.setdefault(row, {'number': row, 'cells': {}, 'problems': {}})['cells'][column - 1] = value
    for problem in prepared.unparsed:
        name, cell = problem['cell_ref'].rsplit('!', 1)
        if name == sheet:
            row, column = _coordinates(cell)
            rows[row]['cells'].pop(column - 1)
            rows[row]['problems'][column - 1] = problem['reason']
    first = rows.pop(min(rows)) if rows else None
    if first is None or not first['cells']:
        return [], []
    columns = first['cells'].keys() | first['problems'].keys()
    header = [first['cells'].get(col, '') for col in range(max(columns) + 1)]
    return header, [rows[row] for row in sorted(rows)]


def spreadsheet_days(header):
    return {column: day for column, text in enumerate(header) if (day := _date(text, day_first=True))}


def day_grid_ranges(header, rows, person_column):
    """Group the written codes by person row and consecutive calendar days."""
    columns = set(range(len(header)))
    for row in rows:
        columns.update(row['cells'].keys() | row['problems'].keys())
    columns.discard(person_column)
    header_days = spreadsheet_days(header)
    dates = {col: header_days.get(col) for col in sorted(columns)}
    counts = Counter(day for day in dates.values() if day is not None)
    findings = []
    for col, day in dates.items():
        if day is None:
            findings.append(f'Column {_column(col + 1)} has no readable date.')
        elif counts[day] > 1:
            findings.append(f'Column {_column(col + 1)} repeats the date {day.isoformat()}.')
    valid_dates = {col: day for col, day in dates.items() if day is not None and counts[day] == 1}
    ranges, codes = [], Counter()
    for row in rows:
        person = row['cells'].get(person_column, '')
        person_error = row['problems'].get(person_column)
        populated = (row['cells'].keys() | row['problems'].keys()) & valid_dates.keys()
        for col in sorted(populated):
            if code := row['cells'].get(col):
                codes[code] += 1
        last = end = None
        for col in sorted(populated, key=valid_dates.__getitem__):
            day = valid_dates[col]
            code = row['cells'].get(col, '')
            error = row['problems'].get(col)
            if last and code and last['cells'][1] == code and (day - end).days == 1:
                last['cells'][3] = day.isoformat()
            else:
                cells = {0: person, 1: code, 2: day.isoformat(), 3: day.isoformat()}
                problems = {col: message for col, message in enumerate((person_error, error)) if message}
                last = {'number': row['number'], 'cells': cells, 'problems': problems}
                ranges.append(last)
            end = day
    return ranges, [{'code': code, 'days': days} for code, days in codes.items()], findings


_TIE_MARGIN = .05


def _alias_index(candidates):
    """Keep candidate rows, since even two rows for one ID can have different cutovers."""
    by_length = {}
    for item in candidates:
        if not item.get('id'):
            continue
        aliases = [item.get(k, '') for k in ('display_name', 'name', 'short_code', 'code', 'staff_number', 'rota_name')]
        aliases += list(item.get('rota_aliases') or []) + list(item.get('aliases') or [])
        for alias in aliases:
            if isinstance(alias, str) and (key := match_key(alias)):
                by_length.setdefault(len(key), {}).setdefault(key, []).append(item)
    return by_length


def _active_alias_index(candidates):
    return _alias_index(c for c in candidates if c.get('active') is not False)


def match_score_check_label(value, candidates):
    """Suggest an existing record; duplicates/ties never select an arbitrary ID."""
    return _match_label(value, _active_alias_index(candidates))


def _match_label(value, by_length, day=None):
    def eligible_ids(items):
        return [str(item['id']) for item in items if day is None or
                person_active_on(item.get('active', True), item.get('inactive_from'), day)]

    key = match_key(value)
    n = len(key)
    exact = eligible_ids(by_length.get(n, {}).get(key, ()))
    scores = dict.fromkeys(exact, 1.0)
    for length, aliases in by_length.items():
        if exact:
            # SequenceMatcher scores 2 * matching characters / total length.
            # Distinct strings of equal length must miss at least one character.
            most_matches = n - 1 if n == length else min(n, length)
            if 2 * most_matches / (n + length) < 1 - _TIE_MARGIN:
                continue
        for alias, items in aliases.items():
            if alias == key:
                continue
            ids = eligible_ids(items)
            if not ids:
                continue
            score = SequenceMatcher(None, key, alias, autojunk=False).ratio()
            for ident in ids:
                scores[ident] = max(scores.get(ident, 0), score)
    ranked = sorted(scores.items(), key=lambda entry: (-entry[1], entry[0]))
    if not key or not ranked or ranked[0][1] < .6:
        return {'suggested_id': None, 'confidence': 0.0, 'reason': 'No sufficiently similar existing record'}
    ident, score = ranked[0]
    if len(ranked) > 1 and ranked[1][1] >= score - _TIE_MARGIN:
        return {'suggested_id': None, 'confidence': min(round(score, 3), .89),
                'reason': 'Several existing records match; choose one explicitly'}
    return {'suggested_id': ident, 'confidence': 1.0 if score == 1 else min(round(score, 3), .89),
            'reason': 'Unique normalized name, code or alias match' if score == 1 else 'Similar spelling; confirm this suggestion'}


HEADERS = {
    'person': {'person', 'name', 'staff', 'staff name', 'employee', 'display name', 'staff number'},
    'date': {'date', 'day'},
    'duty_code': {'code', 'duty', 'duty code', 'duty type', 'assignment type', 'shift', 'session'},
    'clinic': {'clinic', 'service', 'location'},
    'start': {'start', 'start time', 'from'}, 'end': {'end', 'end time', 'to'},
    'overtime': {'overtime'}, 'team_lead': {'team lead', 'lead'},
}


def _header(value):
    key = match_key(value).replace('_', ' ').replace('-', ' ')
    return next((field for field, names in HEADERS.items() if key in names), None)


def _date(value, month=None, *, day_first=False):
    value = value.strip()
    # A workbook cell with a date and a time says its day as one with a date alone does.
    value = re.sub(r'(?<=^\d{4}-\d\d-\d\d) (?:[01]\d|2[0-3]):[0-5]\d$', '', value)
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass
    numeric = re.fullmatch(r'(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})', value)
    if numeric:
        first, second, year = map(int, numeric.groups())
        if not day_first and first <= 12 and second <= 12 and first != second:
            return None
        day, mon = (second, first) if not day_first and second > 12 else (first, second)
        try:
            return date(year, mon, day)
        except ValueError:
            return None
    named = re.fullmatch(r'(\d{1,2})[\s\-/]+([A-Za-z]+)[\s,\-/]+(\d{4})', value)
    reverse = re.fullmatch(r'([A-Za-z]+)[\s\-/]+(\d{1,2})[\s,\-/]+(\d{4})', value)
    if named or reverse:
        day, mon, year = named.groups() if named else (reverse[2], reverse[1], reverse[3])
        names = {name.casefold(): i for i in range(1, 13) for name in (calendar.month_name[i], calendar.month_abbr[i])}
        try:
            return date(int(year), names[mon.casefold()], int(day))
        except (ValueError, KeyError):
            return None
    if month and re.fullmatch(r'\d{1,2}', value):
        try:
            return date(*month, int(value))
        except ValueError:
            pass
    return None


def _month(cells, period_start, period_end):
    last_day = period_end - timedelta(days=1) if period_end else None
    if period_start and last_day and (period_start.year, period_start.month) == (last_day.year, last_day.month):
        return period_start.year, period_start.month
    months = set()
    for (row, _), value in cells.items():
        if row > 20:
            continue
        for mon in range(1, 13):
            found = re.search(r'\b(?:' + calendar.month_name[mon] + '|' + calendar.month_abbr[mon] + r')\s+(\d{4})\b', value, re.I)
            if found:
                months.add((int(found[1]), mon))
    return next(iter(months)) if len(months) == 1 else None


def _clock(value):
    return value if re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d|24:00', value) else None


def person_match_days(assignments):
    """Each match covers a person's whole file, so use their latest assigned day."""
    days = {}
    for item in assignments:
        person, day = item['person'], date.fromisoformat(item['date'])
        days[person] = max(day, days.get(person, day))
    return days


def _reference(prepared):
    sheets = [cells for name, cells in prepared.sheets.items() if name.casefold() == REFERENCE_SHEET.casefold()]
    if len(sheets) > 1:
        raise ScoreCheckParseError('Use only one Reference sheet')
    if not sheets:
        return {}
    cells, keys = sheets[0], ('shiftez_template_version', 'period_start', 'period_end', 'seed_basis', 'seed_fingerprint')
    if not any(cells.get((i, 1)) in keys for i in range(1, len(keys) + 1)):
        return {}
    metadata = {cells.get((i, 1)): cells.get((i, 2), '') for i in range(1, len(keys) + 1)}
    if metadata.keys() != set(keys) or metadata.get(keys[0]) != TEMPLATE_VERSION:
        raise ScoreCheckParseError('Incomplete or unsupported Reference template metadata')
    start, end = (_date(metadata[k]) for k in keys[1:3])
    if not start or not end or not 0 < (end - start).days <= MAX_WORKSPACE_DAYS:
        raise ScoreCheckParseError('Invalid Reference period')
    if metadata['seed_basis'] not in {'workspace', 'publication', 'recurring_series', 'blank'} or not re.fullmatch(
            '[a-f0-9]{64}', metadata['seed_fingerprint']):
        raise ScoreCheckParseError('Invalid Reference seed metadata')
    rows = {}
    for (row, col), value in cells.items():
        rows.setdefault(row, {})[col] = value
    if any(item['cell_ref'].rsplit('!', 1)[0].casefold() == REFERENCE_SHEET.casefold() for item in prepared.unparsed
           ) or any(max(rows[i]) > 2 for i in range(1, len(keys) + 1)):
        raise ScoreCheckParseError('Unexpected Reference metadata or unreadable cells')
    index = len(keys) + 1
    for title, columns in REFERENCE_SECTIONS.items():
        if (index in rows or rows.get(index + 1) != {1: title}
                or rows.get(index + 2) != dict(enumerate(columns, 1))):
            raise ScoreCheckParseError('Unexpected Reference section layout')
        index += 3
        while index in rows:
            values = rows[index]
            if (1 not in values or max(values) > len(columns)
                    or title == 'Duty Types' and any(not _clock(v) for c, v in values.items() if c > 1)):
                raise ScoreCheckParseError('Unexpected Reference data row')
            index += 1
    if max(rows) >= index:
        raise ScoreCheckParseError('Unexpected rows after the Reference sections')
    return {'starts_on': start.isoformat(), 'ends_on': end.isoformat(),
            'seed_basis': metadata['seed_basis'], 'seed_fingerprint': metadata['seed_fingerprint']}


def _session_headers(values):
    names = {col: match_key(value).replace(' ', '_') for col, value in values.items()}
    keys = set(names.values())
    markers = {'session_id', 'services', 'state', 'end_date'}
    if 'date' not in keys or not keys & markers or not any(_header(v) == 'duty_code' for v in values.values()):
        return {}
    return {col: key for col, key in names.items() if key in markers or key == 'location'}


def parse_score_check_file(data, filename=None, *, file_ref=None, people=(), duty_types=(), clinics=(), locations=(),
                           period_start=None, period_end=None, group=''):
    """Return the shared RotaExtraction shape, without persisting or applying suggestions."""
    prepared = data if isinstance(data, PreparedScoreCheckFile) else prepare_score_check_file(data, filename, file_ref=file_ref)
    period_start = date.fromisoformat(period_start) if isinstance(period_start, str) else period_start
    period_end = date.fromisoformat(period_end) if isinstance(period_end, str) else period_end
    if period_start and period_end and period_end <= period_start:
        raise ScoreCheckParseError('The exclusive extraction end must be after its start')
    result = {key: [] for key in ('files', 'people', 'duty_codes', 'clinics', 'locations', 'sessions', 'assignments', 'unparsed', 'warnings')}
    metadata = _reference(prepared)
    result['unparsed'] = list(prepared.unparsed)
    blocked = {item['cell_ref'] for item in result['unparsed']}
    declared = {key: {} for key in ('people', 'duty_codes', 'clinics', 'locations')}
    sessions, seats, references = {}, set(), set()
    services = [c for c in clinics if c.get('kind') != 'location']
    locations = locations or [c for c in clinics if c.get('kind') == 'location']
    catalog_indexes = {}

    def unparsed(ref, value, reason):
        if ref not in blocked:
            result['unparsed'].append({'file_ref': prepared.file_ref, 'cell_ref': ref,
                                       'value': str(value), 'reason': reason})
            blocked.add(ref)

    def declare(kind, value, ref):
        if (kind, value, ref) in references:
            return
        references.add((kind, value, ref))
        if value in declared[kind]:
            declared[kind][value]['cell_refs'].append(ref)
            return
        if len(declared[kind]) >= 10000:
            raise ScoreCheckParseError('The spreadsheet has too many distinct people, duty codes or clinics')
        item = {'file_ref': prepared.file_ref, 'cell_refs': [ref]}
        if kind == 'people':
            item['as_written'] = value
            declared[kind][value] = item
            result[kind].append(item)
            return
        candidates = {'duty_codes': duty_types, 'locations': locations,
                      'clinics': services if result['coverage_basis'] == 'complete_sessions' else clinics}[kind]
        # Mixed coverage is rejected before declaration, so each kind has one catalog per file.
        if kind not in catalog_indexes:
            catalog_indexes[kind] = _active_alias_index(candidates)
        match = _match_label(value, catalog_indexes[kind])
        item.update(confidence=match['confidence'], reason=match['reason'])
        if kind == 'duty_codes':
            item.update(code=value, meaning_as_written=value, suggested_type_id=match['suggested_id'], kind='other')
            candidate = next((c for c in duty_types if str(c.get('id')) == match['suggested_id']), {})
            if match['confidence'] == 1:
                item['kind'] = candidate.get('kind') if candidate.get('kind') in ('duty', 'leave', 'off', 'other') else 'duty'
        elif kind == 'locations':
            item.update(as_written=value, suggested_location_id=match['suggested_id'])
        else:
            item['as_written'] = value
            candidate = next((c for c in candidates if str(c.get('id')) == match['suggested_id']), {})
            location = candidate.get('kind') == 'location'
            item['suggested_location_id'] = match['suggested_id'] if location else None
            item['suggested_service_id'] = None if location else match['suggested_id']
        declared[kind][value] = item
        result[kind].append(item)

    def record_session(get, cell, ref, day, flags):
        code, person = get('duty_code'), get('person')
        start, end = get('start'), get('end')
        location = get('location')
        labels = [v.strip() for v in get('services').split(';') if v.strip()]
        state = match_key(get('state')) or 'scheduled'
        if not person and any((flags or {}).values()):
            unparsed(ref, code, 'Overtime and team lead need a person')
            return
        if state not in {'scheduled', 'cancelled'}:
            unparsed(cell('state'), get('state'), 'State must be scheduled or cancelled')
            return
        if (len(labels) > MAX_SHIFT_SERVICES or len(set(labels)) != len(labels) or
                any(len(v) > 160 for v in [*labels, location, get('session_id')])):
            unparsed(ref, code, f'Use up to {MAX_SHIFT_SERVICES} distinct services and labels of at most 160 characters')
            return
        if get('clinic'):
            unparsed(cell('clinic'), get('clinic'), 'Use the services column for complete sessions')
            return
        end_day = _date(get('end_date')) if get('end_date') else None
        try:
            if get('end_date') and end_day is None:
                raise ValueError('Use YYYY-MM-DD for the end date')
            validate_duty_end_date(day, end_day, start, end)
        except ValueError as error:
            unparsed(cell('end_date'), get('end_date'), str(error))
            return
        attrs = dict(date=day.isoformat(), start=start or None, end=end or None, duty_code=code,
                     location=location or None, services=labels, state=state)
        if end_day:
            attrs['end_date'] = end_day.isoformat()
        sid = get('session_id') or 'auto-' + hashlib.sha256(json.dumps(attrs, sort_keys=True).encode()).hexdigest()
        if sid in sessions and sessions[sid] != attrs:
            unparsed(cell('session_id') if get('session_id') else ref, sid,
                     'Repeated session_id disagrees on session fields')
            return
        seat = sid, match_key(person)
        if person and seat in seats:
            unparsed(cell('person'), person, 'A person may appear only once per session_id')
            return
        if sid not in sessions:
            if len(sessions) >= SCORE_CHECK_LIMITS['assignments']:
                raise ScoreCheckParseError('The spreadsheet exceeds the extracted session limit')
            sessions[sid] = attrs
            result['sessions'].append({'file_ref': prepared.file_ref, 'cell_ref': ref, 'session_id': sid, **attrs})
        if location:
            declare('locations', location, cell('location'))
        for label in labels:
            declare('clinics', label, cell('services'))
        seats.add(seat)
        return dict(session_id=sid, location=location or None, services=labels, end_date=attrs.get('end_date'))

    file_dates, file_layouts, file_rows, file_groups = [], [], 0, set()
    for sheet, source_cells in prepared.sheets.items():
        if metadata and sheet.casefold() == REFERENCE_SHEET.casefold():
            continue
        complete = False
        cells = {coord: value for coord, value in source_cells.items()
                 if f'{sheet}!{_column(coord[1])}{coord[0]}' not in blocked}
        rows = {}
        for (row, col), value in sorted(cells.items()):
            rows.setdefault(row, {})[col] = value
        month = _month(cells, period_start, period_end)
        inferred_group = group
        if not group:
            for values in list(rows.values())[:20]:
                for col, value in values.items():
                    if match_key(value) == 'group' and values.get(col + 1):
                        inferred_group = values[col + 1]
                    elif re.match(r'^group\s*:', value, re.I):
                        inferred_group = value.split(':', 1)[1].strip()
        layouts = []
        for row, values in list(rows.items())[:30]:
            extra = _session_headers(values)
            fields = {}
            duplicate = False
            for col, value in values.items():
                name = extra.get(col) or _header(value)
                if name in fields:
                    duplicate = True
                if name:
                    fields[name] = col
            if extra:
                complete = True
                layouts.append(('sessions_list', row, fields, duplicate))
                break
            if 'person' in fields and 'date' in fields and ('duty_code' in fields or {'start', 'end'} <= fields.keys()):
                layouts.append(('sessions_list', row, fields, duplicate))
                break
            dates = {col: _date(value, month) for col, value in values.items()}
            dates = {col: day for col, day in dates.items() if day}
            if dates and ('person' in fields or (1 not in values and min(dates) > 1
                    and any(r > row and 1 in v for r, v in rows.items()))):
                layouts.append(('people_by_days', row, (fields.get('person', 1), dates), duplicate))
                break
            if ('date' in fields or 1 not in values) and len(values) >= 1:
                later_dates = [_date(v.get(fields.get('date', 1), ''), month) for r, v in rows.items() if r > row]
                if any(later_dates):
                    layouts.append(('days_by_people', row, (fields.get('date', 1), {c: v for c, v in values.items() if c != fields.get('date', 1)}), duplicate))
                    break
        basis = 'complete_sessions' if complete else 'assignments_only'
        if not rows:
            continue
        if result.setdefault('coverage_basis', basis) != basis:
            raise ScoreCheckParseError('Upload complete sessions and assignment-only sheets as separate files')
        sheet_dates, read_rows = [], set()

        def assignment(person, day_value, code, clinic, ref, person_ref, start='', end='', flags=None,
                       date_ref=None, clinic_ref=None, *, complete=complete, month=month, source_cells=source_cells,
                       sheet_dates=sheet_dates, get=None, cell=None):
            day = day_value if isinstance(day_value, date) else _date(day_value, month)
            if (not complete and not person) or len(person) > 160 or not code or len(code) > 160 or len(clinic) > 160:
                unparsed(ref, source_cells.get(_coordinates(ref.rsplit('!', 1)[1]), code),
                         'A duty type is required and labels cannot exceed 160 characters' if complete else
                         'Person and one duty code are required (maximum 160 characters each)')
                return
            if not day:
                unparsed(date_ref or ref, day_value, 'Date is unreadable or ambiguous; use YYYY-MM-DD')
                return
            if day == date.max:
                unparsed(date_ref or ref, day.isoformat(), 'Date cannot have a representable exclusive period end')
                return
            if (period_start and day < period_start) or (period_end and day >= period_end):
                unparsed(date_ref or ref, day.isoformat(), 'Date is outside the selected period')
                return
            if bool(start) != bool(end) or (start and (not _clock(start) or not _clock(end))):
                unparsed(ref, f'{start}–{end}', 'Provide both start and end in HH:MM format')
                return
            if not complete and re.search(r'[;|\n]', code):
                unparsed(ref, code, 'Multiple duty codes in one cell need manual review')
                return
            details = {}
            if complete:
                details = record_session(get, cell, ref, day, flags)
                if details is None:
                    return
            sheet_dates.append(day)
            declare('duty_codes', code, ref)
            if not person:
                return
            declare('people', person, person_ref)
            if clinic:
                declare('clinics', clinic, clinic_ref or ref)
            if len(result['assignments']) >= SCORE_CHECK_LIMITS['assignments']:
                raise ScoreCheckParseError('The spreadsheet exceeds the extracted assignment limit')
            result['assignments'].append({'file_ref': prepared.file_ref, 'cell_ref': ref,
                'person': person, 'date': day.isoformat(), 'duty_code': code, 'clinic': clinic,
                'start': start or None, 'end': end or None, **(flags or {}), **details})

        if layouts:
            layout, header_row, fields, duplicate = layouts[0]
            if duplicate:
                result['warnings'].append({'file_ref': prepared.file_ref, 'message': f'{sheet}: duplicate header names; no assignments extracted'})
                layout = 'other'
            else:
                for row, values in rows.items():
                    if row <= header_row:
                        continue
                    read_rows.add(row)
                    if layout == 'sessions_list':
                        def get(name, values=values, fields=fields):
                            return values.get(fields.get(name), '')

                        def cell(name, sheet=sheet, fields=fields, row=row):
                            return f'{sheet}!{_column(fields[name])}{row}'

                        if any(cell(name) in blocked for name in fields):
                            continue
                        if not complete and not any(get(name) for name in ('person', 'date', 'duty_code', 'start', 'end')):
                            continue
                        code = get('duty_code')
                        if not complete and not code and get('start') and get('end'):
                            code = f"{get('start')}–{get('end')}"
                        ref = cell('duty_code') if code and 'duty_code' in fields else cell('person') if get('person') else (
                            f'{sheet}!{_column(next(iter(values)))}{row}')
                        flags = {}
                        invalid_flag = False
                        for flag in ('team_lead', 'overtime'):
                            val = match_key(get(flag))
                            if val and val not in ('yes', 'no', 'true', 'false', '1', '0'):
                                unparsed(f'{sheet}!{_column(fields[flag])}{row}', get(flag), f'{flag} must be yes/no or true/false')
                                invalid_flag = True
                            flags[flag] = val in ('yes', 'true', '1')
                        if not invalid_flag:
                            assignment(get('person'), get('date'), code, get('clinic'), ref,
                                       cell('person') if get('person') else ref, get('start'), get('end'), flags,
                                       date_ref=cell('date') if get('date') else ref,
                                       clinic_ref=cell('clinic') if get('clinic') else None, get=get, cell=cell)
                    else:
                        axis_col, axis_values = fields
                        if layout == 'people_by_days':
                            for col in values.keys() - axis_values.keys() - {axis_col}:
                                unparsed(f'{sheet}!{_column(col)}{row}', values[col], 'Column date is unreadable or ambiguous')
                        for col, axis_value in axis_values.items():
                            code = values.get(col, '')
                            if not code:
                                continue
                            ref = f'{sheet}!{_column(col)}{row}'
                            person, day = (values.get(axis_col, ''), axis_value) if layout == 'people_by_days' else (axis_value, values.get(axis_col, ''))
                            person_ref = f'{sheet}!{_column(axis_col if layout == "people_by_days" else col)}{row if layout == "people_by_days" else header_row}'
                            if code.count('@') > 1:
                                unparsed(ref, code, 'Use one duty code, optionally followed by @ clinic')
                                continue
                            code, separator, clinic = code.partition('@')
                            assignment(person, day, code.strip(), clinic.strip() if separator else '', ref, person_ref)
        else:
            layout = 'other'
        if layout == 'other':
            result['warnings'].append({'file_ref': prepared.file_ref,
                'message': f'{sheet}: layout not recognized; use person/date/duty code columns or a labelled date grid'})
            for (row, col), value in cells.items():
                unparsed(f'{sheet}!{_column(col)}{row}', value, 'Unrecognized or ambiguous layout')
        file_dates.extend(sheet_dates)
        file_layouts.append(layout)
        file_rows += len(read_rows)
        if inferred_group:
            if len(inferred_group) > 160:
                result['warnings'].append({'file_ref': prepared.file_ref, 'message': f'{sheet}: group exceeds 160 characters; choose a shorter group'})
            else:
                file_groups.add(inferred_group)
    if not file_layouts and not result['unparsed']:
        raise ScoreCheckParseError('Upload a schedule alongside the Reference sheet')
    result.setdefault('coverage_basis', 'assignments_only')
    if metadata and result['coverage_basis'] == 'complete_sessions':
        if file_dates and (min(file_dates).isoformat() < metadata['starts_on'] or
                           max(file_dates).isoformat() >= metadata['ends_on']):
            raise ScoreCheckParseError('A session is outside the Reference period')
    else:
        metadata = {}
    match_days = person_match_days(result['assignments'])
    people_index = _alias_index(people) if match_days else {}
    for item in result['people']:
        label = item['as_written']
        match = _match_label(label, people_index, match_days[label])
        item.update(suggested_person_id=match['suggested_id'], confidence=match['confidence'], reason=match['reason'])
    if len(file_groups) > 1:
        result['warnings'].append({'file_ref': prepared.file_ref, 'message': 'Sheets contain different groups; choose a group explicitly'})
    result['files'].append({'file_ref': prepared.file_ref,
        'group': next(iter(file_groups)) if len(file_groups) == 1 else '',
        'layout': file_layouts[0] if len(set(file_layouts)) == 1 else 'other',
        'rows_read': file_rows, 'confidence': 1.0 if file_dates and not result['unparsed'] and not result['warnings'] else (.5 if file_dates else 0.0),
        'starts_on': min(file_dates).isoformat() if file_dates else None,
        'ends_on': (max(file_dates) + timedelta(days=1)).isoformat() if file_dates and max(file_dates) < date.max else None, **metadata})
    return result
