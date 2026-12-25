/** What a spreadsheet could read as a formula: = + - @ after any white space (JavaScript's \s, as Python's strip reads it),
 *  or a tab or line break. Read on the NFKC form, so full-width and small forms count too. */
const FORMULA=/^(?: *[\t\r\n]|(?:(?!\uFEFF)[\s\x1c-\x1f\x85])*[=+\-@])/;
/** One CSV field as a spreadsheet reads it (RFC 4180 quoting; OWASP CSV injection). Formula text, and text that already
 *  looks guarded (formula text behind apostrophes), gains one apostrophe, exactly as the server's safe_cell does
 *  (tests/csv_guard_cases.py); here every cell is text, so a plain number (-5, 3.5) stays a number. A field holding a quote,
 *  comma, semicolon, tab or line break is quoted, so no locale's separator starts a new cell inside it. */
export function csvCell(v:string):string{
  const text=/^-?\d+(?:\.\d+)?$/.test(v)||!FORMULA.test(v.replace(/^'+/,'').normalize('NFKC'))?v:"'"+v;
  return /[",;\t\r\n]/.test(text)?`"${text.replace(/"/g,'""')}"`:text;
}
/** Rows of fields as CSV text: CRLF after every row (the file adds the BOM). */
export const csvText=(rows:string[][])=>rows.map(r=>r.map(csvCell).join(',')).join('\r\n')+'\r\n';
