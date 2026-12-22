"""Text cells and what both CSV writers put in the file: packages/domain/reports.py safe_cell and the web's csvCell."""
CASES = [
    # Text a spreadsheet could read as a formula gains one apostrophe.
    ('=SUM(A1:A2)', "'=SUM(A1:A2)"), ('+cmd', "'+cmd"), ('-2+3', "'-2+3"), ('@import', "'@import"),
    ('\uff1dSUM(A1)', "'\uff1dSUM(A1)"), ('\uff0bcmd', "'\uff0bcmd"), ('\uff0d2+3', "'\uff0d2+3"), ('\uff20x', "'\uff20x"),
    ('\ufe661', "'\ufe661"), ('\u207a1', "'\u207a1"), (' =1', "' =1"), ('\u3000\uff1d1', "'\u3000\uff1d1"), ('\xa0=1', "'\xa0=1"),
    ('\x1c=1', "'\x1c=1"), ('\x85=1', "'\x85=1"), ('\tx', "'\tx"), (' \tx', "' \tx"), ('\rx', "'\rx"), ('\nx', "'\nx"),
    ('=مستشفى', "'=مستشفى"), ('-', "'-"),
    # Text that already looks guarded gains one more, so a reader that removes one gives it back.
    ("'=SUM(A1:A2)", "''=SUM(A1:A2)"), ("''=1", "'''=1"), ("' =1", "'' =1"), ("'\uff1d1", "''\uff1d1"), ("'\tx", "''\tx"),
    ("'-5", "''-5"),
    # Everything else is written as it is.
    ("'", "'"), ("''", "''"), ("'quoted'", "'quoted'"), ("O'Synthetic", "O'Synthetic"), (" '=1", " '=1"), ("\uff07=1", "\uff07=1"),
    ('\ufeff=1', '\ufeff=1'), ('\u200f=1', '\u200f=1'),
    ('a=1', 'a=1'), ('', ''), (' ', ' '), ('Zoë', 'Zoë'), ('مستشفى', 'مستشفى'), ('0042', '0042'),
]
