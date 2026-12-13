"""The cells of an Excel workbook (.xlsx, .xlsm) as text, with the standard library only.

A workbook is a zip: ``xl/workbook.xml`` lists the sheets in order, its relationship file names each
sheet's XML, ``xl/sharedStrings.xml`` holds the text most cells point at, and ``xl/styles.xml`` says
which number formats are dates and percentages. Each sheet becomes a table with the column letters on
top and the row number first, so a cell can be named (``C7``) the way the user sees it. A cell shows the
value Excel last computed; the formulas behind them follow their sheet. Empty rows, and columns empty in
every shown row, are left out; a sheet stops after ``MAX_ROWS`` rows with a note of how many are left.
"""

import datetime
import re
from xml.etree import ElementTree

from familiar.ooxml import cell_text, child, children, local, open_zip, part, rel_id, relationships

MAX_ROWS = 5000  # per sheet: past this a table is better read by a script than by a model
MAX_FORMULAS = 200  # per sheet
# Built-in number formats that are dates or times (27-36 and 50-58 are East Asian locale dates).
_DATE_FORMATS = {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)}
_PERCENT_FORMATS = {9, 10}
_QUOTED = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')
_REF = re.compile(r"^([A-Z]+)(\d+)$")


def column_name(number: int) -> str:
    """``A`` for 1, ``AA`` for 27."""
    name = ""
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return name


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


def _text(element) -> str:
    """The text of a shared or inline string: its runs, without the phonetic guide (``rPh``)."""
    out: list[str] = []

    def walk(node):
        for item in node:
            name = local(item.tag)
            if name == "t":
                out.append(item.text or "")
            elif name != "rPh":
                walk(item)

    walk(element)
    return "".join(out)


def _number_formats(archive) -> list[str]:
    """For each cell style index: ``"date"``, ``"percent"`` or ``""``."""
    root = part(archive, "xl/styles.xml")
    if root is None:
        return []
    custom: dict[int, str] = {}
    formats = child(root, "numFmts")
    for fmt in children(formats, "numFmt") if formats is not None else []:
        code = _QUOTED.sub("", fmt.get("formatCode", "")).lower()
        if "%" in code:
            custom[int(fmt.get("numFmtId", "0"))] = "percent"
        elif re.search(r"[dmyhs]", code.split(";")[0]):
            custom[int(fmt.get("numFmtId", "0"))] = "date"
    styles = child(root, "cellXfs")
    kinds = []
    for xf in children(styles, "xf") if styles is not None else []:
        number = int(xf.get("numFmtId", "0") or 0)
        kinds.append(custom.get(number) or ("date" if number in _DATE_FORMATS
                                            else "percent" if number in _PERCENT_FORMATS else ""))
    return kinds


def _plain(value: str) -> str:
    try:
        number = float(value)
    except ValueError:
        return value
    if number.is_integer() and abs(number) < 1e15:
        return str(int(number))
    return format(number, ".15g")


def _date(value: str, base: datetime.datetime) -> str:
    try:
        serial = float(value)
        if base.year == 1899 and 1 <= serial < 60:  # Excel counts a 29 February 1900 that never was
            serial += 1
        moment = base + datetime.timedelta(seconds=round(serial * 86400))
    except (ValueError, OverflowError):
        return value
    if serial < 1 and base.year == 1899:  # a time of day only
        return moment.strftime("%H:%M:%S" if moment.second else "%H:%M")
    if moment.time() == datetime.time():
        return moment.strftime("%Y-%m-%d")
    return moment.strftime("%Y-%m-%d %H:%M:%S" if moment.second else "%Y-%m-%d %H:%M")


class _Book:
    def __init__(self, archive):
        self.archive = archive
        root = part(archive, "xl/sharedStrings.xml")
        self.strings = [_text(si) for si in children(root, "si")] if root is not None else []
        self.formats = _number_formats(archive)
        workbook = part(archive, "xl/workbook.xml")
        props = child(workbook, "workbookPr") if workbook is not None else None
        date1904 = props is not None and props.get("date1904", "0").lower() in ("1", "true")
        self.base = datetime.datetime(1904, 1, 1) if date1904 else datetime.datetime(1899, 12, 30)

    def value(self, cell) -> str:
        kind = cell.get("t", "n")
        if kind == "inlineStr":
            inline = child(cell, "is")
            return _text(inline) if inline is not None else ""
        v = child(cell, "v")
        raw = (v.text or "") if v is not None else ""
        if raw == "":
            return ""
        if kind == "s":
            try:
                return self.strings[int(raw)]
            except (ValueError, IndexError):
                return ""
        if kind == "b":
            return "TRUE" if raw == "1" else "FALSE"
        if kind in ("e", "str", "d"):
            return raw
        style = int(cell.get("s", "0") or 0)
        how = self.formats[style] if style < len(self.formats) else ""
        if how == "date":
            return _date(raw, self.base)
        if how == "percent":
            try:
                return format(float(raw) * 100, ".15g") + "%"
            except ValueError:
                return raw
        return _plain(raw)

    def sheet(self, path: str) -> tuple[list[str], str]:
        """``(table lines, what the heading says about the sheet's size)``."""
        rows: list[tuple[int, dict[int, str]]] = []
        formulas: list[str] = []
        more_formulas = more_rows = 0
        row_number = last_row = 0
        with self.archive.open(path) as stream:
            for _, element in ElementTree.iterparse(stream, events=("end",)):
                if local(element.tag) != "row":
                    continue
                row_number = int(element.get("r") or row_number + 1)
                cells: dict[int, str] = {}
                column = 0
                for cell in children(element, "c"):
                    match = _REF.match(cell.get("r", ""))
                    column = _column_number(match.group(1)) if match else column + 1
                    text = self.value(cell)
                    if text:
                        cells[column] = cell_text(text)
                    formula = child(cell, "f")
                    if formula is not None and formula.text:
                        if len(formulas) < MAX_FORMULAS:
                            formulas.append(f"{column_name(column)}{row_number}: ={formula.text}")
                        else:
                            more_formulas += 1
                element.clear()
                if not cells:
                    continue
                last_row = row_number
                if len(rows) < MAX_ROWS:
                    rows.append((row_number, cells))
                else:
                    more_rows += 1
        if not rows:
            return [], "empty"
        columns = sorted({c for _, cells in rows for c in cells})
        first, last = columns[0], columns[-1]
        size = f"rows {rows[0][0]}-{last_row}, columns {column_name(first)}-{column_name(last)}"
        lines = ["|   | " + " | ".join(map(column_name, columns)) + " |",
                 "|---|" + "---|" * len(columns)]
        lines += [f"| {number} | " + " | ".join(cells.get(c, "") for c in columns) + " |" for number, cells in rows]
        if more_rows:
            lines.append(f"[{more_rows:,} more non-empty rows not shown; read them with a script]")
        if formulas:
            lines += ["", "[formulas]", *formulas]
            if more_formulas:
                lines.append(f"[{more_formulas:,} more formulas not shown]")
        return lines, size


def extract(data: bytes) -> tuple[str, int]:
    """``(text, sheet count)`` of an .xlsx; ``ValueError`` if it is not one."""
    archive = open_zip(data, "an Excel workbook")
    with archive:
        workbook = part(archive, "xl/workbook.xml")
        if workbook is None:
            raise ValueError("not an Excel workbook (it has no xl/workbook.xml)")
        book = _Book(archive)
        rels = relationships(archive, "xl/workbook.xml")
        listed = child(workbook, "sheets")
        sheets = children(listed, "sheet") if listed is not None else []
        out: list[str] = []
        for number, sheet in enumerate(sheets, 1):
            name = sheet.get("name", f"Sheet{number}")
            path, kind = rels.get(rel_id(sheet), ("", ""))
            hidden = " (hidden)" if sheet.get("state", "visible") != "visible" else ""
            if kind != "worksheet" or path not in archive.namelist():
                what = "a chart sheet" if kind == "chartsheet" else "no cells"
                out += [f"# Sheet {number}: {name}{hidden} ({what})", ""]
                continue
            lines, size = book.sheet(path)
            out += [f"# Sheet {number}: {name}{hidden} ({size})", *lines, ""]
        return "\n".join(out).strip() + "\n", len(sheets)
