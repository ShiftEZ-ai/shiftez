"""Read a bounded spreadsheet for review without saving the upload or calling external services."""
from pathlib import PurePath

from apps.api.auth import require_role
from apps.api.errors import Problem, require
from packages.contracts import schemas as s

from .score_check_parser import (
    EmptySpreadsheet, ScoreCheckParseError, SPREADSHEET_EXTENSIONS, prepare_score_check_file, spreadsheet_table,
)

WORKSHEET_NAME_LIMIT = 31


def require_access(actor, collection, mode):
    from apps.api.commands import command_roles
    from .bulk_selection import collection_readers

    entry = s.bulk_collection_registry(command_roles, collection_readers)[collection]
    require_role(actor, *entry['readers'])
    actions = entry['actions']
    edit = next((actions[key] for key in s.BULK_EDIT_ACTIONS if key in actions), None)
    # Leave additions use the dedicated import permission, day-grid reader and duplicate checks.
    action = edit if mode == 'change' else entry.get('add')
    if mode == 'add' and collection == 'availability':
        action = None
    require(entry['fields'] and edit and action, 'SHEET_MODE', 'Choose a supported record type and mode.')
    require_role(actor, *action['roles'])


def read_table(data, filename, sheet=None, *, leave=False):
    suffix = PurePath(filename).suffix.casefold()
    prefix = 'LEAVE_FILE' if leave else 'SHEET_FILE'
    require(suffix in SPREADSHEET_EXTENSIONS, f'{prefix}_FORMAT', 'Choose a .csv, .tsv or .xlsx file.', 400)
    try:
        prepared = prepare_score_check_file(data, filename, times=False, flat=not leave)
    except EmptySpreadsheet as error:
        raise Problem(400, f'{prefix}_HEADER', 'This file has no header row.') from error
    except ScoreCheckParseError as error:
        message = 'This workbook could not be read.' if suffix == '.xlsx' else str(error)
        raise Problem(400, f'{prefix}_INVALID', message) from error
    sheets = list(prepared.sheets)
    if not leave:
        require(all(len(name) <= WORKSHEET_NAME_LIMIT for name in sheets), 'SHEET_FILE_SHEET',
                f'Shorten worksheet names to {WORKSHEET_NAME_LIMIT} characters or fewer.')
    if not leave and sheet is None and len(sheets) > 1:
        return {'sheets': sheets, 'sheet': '', 'header': [], 'rows': [], 'date_columns': []}
    selected = sheet if sheet is not None else sheets[0]
    require(selected in prepared.sheets, f'{prefix}_SHEET', 'Choose a worksheet from this file.')
    if not leave:
        require(selected not in prepared.unsupported, 'SHEET_LAYOUT',
                'Use a flat table without hidden rows, hidden columns or merged cells.')
    header, rows = spreadsheet_table(prepared, selected)
    if not leave:
        require(header and all(header) and len(set(h.casefold() for h in header)) == len(header),
                'SHEET_HEADER', 'Give each column a unique text heading.')
        require(not any(col >= len(header) for row in rows for col in (*row['cells'], *row['problems'])),
                'SHEET_WIDTH', 'Some cells have no column heading. Add all headings and choose the file again.')
    return {'sheets': sheets, 'sheet': selected, 'header': header, 'rows': rows, 'date_columns': []}
