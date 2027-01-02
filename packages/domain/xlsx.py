"""SpreadsheetML cell addressing shared by workbook readers and writers."""

MAX_XLSX_COLUMNS = 16_384


def xlsx_column(number: int) -> str:
    """Return the Excel column label for a one-based position (A through XFD)."""
    if not 1 <= number <= MAX_XLSX_COLUMNS:
        raise ValueError(f"XLSX column must be between 1 and {MAX_XLSX_COLUMNS}")
    result = ""
    while number:
        number, letter = divmod(number - 1, 26)
        result = chr(65 + letter) + result
    return result
