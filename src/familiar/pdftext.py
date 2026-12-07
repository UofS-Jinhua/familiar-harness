"""The text of a PDF in reading order, cleaned up for a model to read and Grep.

pdfium (already used to render pages) reports every character with its box, font size and angle, so
the text can be put together line by line and each line judged by where it sits:

- page furniture (running heads, page numbers, the rotated arXiv stamp in the margin) is dropped;
- the text inside a figure (axis ticks, legends) is collapsed into one ``[figure text: …]`` line where
  the figure is, so a plot does not turn into forty lines of numbers between two halves of a sentence;
- footnotes move to the end of their page instead of interrupting a paragraph at a column break;
- a word split by a soft hyphen at the end of a line is joined again (pdfium marks those hyphens,
  unlike a real one in "low-level"), so Grep finds it;
- two-column pages normally come in column order already (LaTeX writes them that way); when a page
  comes interleaved line by line, it is put back in order from the geometry;
- the page marker names the figures and tables whose captions are on that page, and a page without
  a text layer (a scan) says so, because only a look at the page can tell what is on it.

Nothing a reader could need is thrown away except the furniture: a line that looks like figure text
but is not stays in the output, just inside the brackets.
"""

import ctypes
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

MARGIN = 0.08  # running heads and page numbers sit within this fraction of the page's top or bottom
FIGURE_TEXT_CHARS = 300  # of the text inside one figure, kept on its [figure text: …] line
_CAPTION = re.compile(r"^\s*(Figure|Fig\.|Table|Algorithm)\s*(\d+|[IVX]+)\b")
_TICK = re.compile(r"^[\d.,%−+\- ]+$")
_NUMBER_ONLY = re.compile(r"^\s*([\divxlc]+|page \d+( of \d+)?)\s*$", re.IGNORECASE)


@dataclass
class Line:
    text: str
    x0: float
    y0: float  # PDF coordinates: y grows upwards, so a line's top is y1
    x1: float
    y1: float
    size: float  # the most common font size of its characters
    rotated: bool
    hyphen: bool  # it ends in a soft hyphen: the word continues on the next line
    kind: str = "body"  # body / furniture / figure / note

    @property
    def middle(self) -> tuple[float, float]:
        return (self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2


# TeX's math fonts without a Unicode map come out as the letters at the same code: CMEX's display sum is
# "P" or "X", CMSY's prime is "0". Only these few are worth fixing; the rest of a formula is best read
# from the page image anyway.
_TEX_MATH = {"CMEX": {"P": "∑", "X": "∑", "Q": "∏", "Y": "∏", "R": "∫", "Z": "∫"},
             "CMSY": {"0": "′", "1": "∞", "2": "∈", "3": "∋"}}


def _char(code: int) -> str:
    text = chr(code)
    if 0x1D400 <= code <= 0x1D7FF:  # mathematical italic x and friends: plain letters, so Grep finds them
        text = unicodedata.normalize("NFKC", text)
    return text


def _font_name(textpage, index: int) -> str:
    import pypdfium2.raw as raw

    buffer = ctypes.create_string_buffer(128)
    flags = ctypes.c_int()
    length = raw.FPDFText_GetFontInfo(textpage, index, buffer, len(buffer), ctypes.byref(flags))
    return buffer.raw[:max(0, length - 1)].decode("utf-8", "replace") if length else ""


def _line_text(chars: list[tuple[str, tuple | None, float]], size: float) -> str:
    """The line's characters, with raised smaller ones (footnote marks, exponents) written as ``^x``."""
    baseline = sorted(box[1] for _, box, s in chars if box and s == size)
    base = baseline[len(baseline) // 2] if baseline else 0.0
    out: list[str] = []
    raised: list[str] = []

    def flush() -> None:
        if raised:
            text = "".join(raised).strip()
            if len(text) > 6:  # the numerator of an inline fraction, not an exponent or a footnote mark
                out.append(text)
            else:
                out.append(f"^{text}" if len(text) == 1 or text.isalnum() else f"^({text})")
            raised.clear()

    for text, box, s in chars:
        up = box is not None and s <= size * 0.8 and box[1] > base + size * 0.25
        if up or (raised and box is None):  # a space inside a raised run belongs to it
            raised.append(text)
            continue
        flush()
        out.append(text)
    flush()
    return "".join(out).strip()


def _page_lines(textpage) -> list[Line]:
    """The page's characters, in pdfium's (content-stream) order, grouped into lines."""
    import pypdfium2.raw as raw

    left, right, bottom, top = (ctypes.c_double() for _ in range(4))
    lines: list[Line] = []
    chars: list[tuple[str, tuple | None, float]] = []  # text, box (None for a space), font size
    boxes: list[tuple[float, float, float, float]] = []
    sizes: Counter = Counter()
    rotated = 0
    hyphen = False
    space = False  # a space is due before the next character

    def finish() -> None:
        nonlocal rotated, hyphen
        if boxes:
            size = sizes.most_common(1)[0][0]
            text = _line_text(chars, size)
            if text:
                lines.append(Line(text, min(b[0] for b in boxes), min(b[1] for b in boxes),
                                  max(b[2] for b in boxes), max(b[3] for b in boxes),
                                  size, rotated * 2 > len(boxes), hyphen))
        chars.clear(), boxes.clear(), sizes.clear()
        rotated, hyphen = 0, False

    count = raw.FPDFText_CountChars(textpage)
    i = 0
    while i < count:
        index = i
        i += 1
        code = raw.FPDFText_GetUnicode(textpage, index)
        if raw.FPDFText_IsHyphen(textpage, index) == 1:
            hyphen = True
            continue
        if 0xD800 <= code <= 0xDBFF and i < count:  # a character outside the BMP, as a surrogate pair
            code = 0x10000 + ((code - 0xD800) << 10) + (raw.FPDFText_GetUnicode(textpage, i) - 0xDC00)
            i += 1
        if code in (0, 0xFFFE, 0xFFFF):
            continue
        text = _char(code)
        generated = raw.FPDFText_IsGenerated(textpage, index) == 1
        if text.isspace() or generated:
            space = space or bool(chars)
            continue
        if not raw.FPDFText_GetCharBox(textpage, index, left, right, bottom, top):
            continue
        box = (left.value, bottom.value, right.value, top.value)
        size = round(raw.FPDFText_GetFontSize(textpage, index), 1)
        unit = max(size, 1)
        if boxes:
            # Lines are decided here from the geometry, not from pdfium's line breaks: it puts none after a
            # soft hyphen, and one before a raised footnote mark. A character starts a new line when it
            # overlaps none of the last few vertically (a comma after a raised mark still overlaps the word
            # before it), when it goes back to the left, or when it is far to the right on the same
            # baseline (two columns that came as one line).
            last = boxes[-1]
            apart = all(box[3] < b[1] or box[1] > b[3] for b in boxes[-3:])
            if apart or box[0] < last[0] - unit or box[0] - last[2] > 3 * unit:
                finish()
                space = False
            elif space and box[0] - last[2] < unit * 0.1:
                space = False  # pdfium spaces out italic math ("pref ix"); letters this close are one word
        if space:
            chars.append((" ", None, size))
            space = False
        if text in "PQRXYZ0123":
            font = _font_name(textpage, index)
            for prefix, table in _TEX_MATH.items():
                if prefix in font.upper():
                    text = table.get(text, text)
        hyphen = False  # a hyphen only counts at the very end of the line
        angle = raw.FPDFText_GetCharAngle(textpage, index)
        rotated += 0.1 < angle < 6.18 if angle >= 0 else 0
        chars.append((text, box, size))
        boxes.append(box)
        sizes[size] += 1
    finish()
    return lines


def _regions(page, width: float, height: float) -> tuple[list[tuple[float, float, float, float]], float]:
    """Boxes of the page's pictures and embedded drawings, and the largest share of the page one covers."""
    import pypdfium2.raw as raw

    left, bottom, right, top = (ctypes.c_float() for _ in range(4))
    regions = []
    largest = 0.0
    for i in range(raw.FPDFPage_CountObjects(page)):
        obj = raw.FPDFPage_GetObject(page, i)
        if raw.FPDFPageObj_GetType(obj) not in (raw.FPDF_PAGEOBJ_IMAGE, raw.FPDF_PAGEOBJ_FORM):
            continue
        if not raw.FPDFPageObj_GetBounds(obj, left, bottom, right, top):
            continue
        share = max(0.0, right.value - left.value) * max(0.0, top.value - bottom.value) / (width * height)
        largest = max(largest, share)
        if 0.01 < share < 0.85:  # not a bullet, not a whole-page background or scan
            regions.append((left.value, bottom.value, right.value, top.value))
    return regions, largest


def _inside(line: Line, region: tuple[float, float, float, float]) -> bool:
    x, y = line.middle
    return region[0] <= x <= region[2] and region[1] <= y <= region[3]


def _shape(text: str) -> str:
    return re.sub(r"\d+", "#", text.lower()).strip()


def _fragment(line: Line) -> bool:
    """A short piece of text of the kind a plot is made of: ticks, axis labels, legend entries."""
    text = line.text
    return len(text) <= 24 and not text.endswith((".", ":", ";", ",")) and not _CAPTION.match(text)


def _same_row(a: Line, b: Line) -> bool:
    overlap = min(a.y1, b.y1) - max(a.y0, b.y0)
    return overlap > 0.5 * min(a.y1 - a.y0, b.y1 - b.y0) and b.x0 > a.x1 - 1


def _rows(lines: list[Line]) -> list[Line]:
    """Put the cells of a table (short pieces side by side on one baseline) back into rows.

    A table comes as one short line per cell, because cells are far apart; joined with `` | `` in the
    order the PDF has them (row by row), they read as the rows they are. Only runs of four or more short
    pieces count, so a heading next to a page number is left alone.
    """
    out: list[Line] = []
    run: list[Line] = []

    def flush() -> None:
        if len(run) < 4:
            out.extend(run)
        else:
            row = run[0]
            for cell in run[1:]:
                if _same_row(row, cell):
                    row = Line(f"{row.text} | {cell.text}", row.x0, min(row.y0, cell.y0), cell.x1,
                               max(row.y1, cell.y1), row.size, row.rotated, cell.hyphen, row.kind)
                else:
                    out.append(row)
                    row = cell
            out.append(row)
        run.clear()

    def numbers_only(line: Line) -> bool:
        return bool(_TICK.match(line.text))

    for line in lines:
        if line.kind == "body" and _fragment(line):
            run.append(line)
        else:
            flush()
            out.append(line)
    flush()
    # The ticks of a vertical axis come one per line: put them on one.
    merged: list[Line] = []
    for line in out:
        if (merged and line.kind == "body" and merged[-1].kind == "body" and numbers_only(line)
                and numbers_only(merged[-1])):
            last = merged[-1]
            merged[-1] = Line(f"{last.text} {line.text}", min(last.x0, line.x0), min(last.y0, line.y0),
                              max(last.x1, line.x1), max(last.y1, line.y1), last.size, last.rotated, False)
        else:
            merged.append(line)
    return merged


def _two_columns(lines: list[Line], width: float) -> float | None:
    """The x of the gutter if the page's body text is set in two columns."""
    body = [ln for ln in lines if ln.kind == "body" and not ln.rotated]
    if len(body) < 10:
        return None
    best, crossing = None, len(body)
    x = width * 0.35
    while x <= width * 0.65:
        n = sum(1 for ln in body if ln.x0 < x < ln.x1)
        if n < crossing:
            best, crossing = x, n
        x += width / 100
    if best is None or crossing > len(body) * 0.2:
        return None
    lefts = sum(1 for ln in body if ln.x1 <= best)
    rights = sum(1 for ln in body if ln.x0 >= best)
    return best if lefts >= len(body) * 0.2 and rights >= len(body) * 0.2 else None


def _column(line: Line, gutter: float) -> str:
    return "L" if line.x1 <= gutter else "R" if line.x0 >= gutter else "S"


def _in_reading_order(lines: list[Line], gutter: float) -> list[Line]:
    """The lines as they are, unless they jump between the columns line by line; then by geometry."""
    sides = [_column(ln, gutter) for ln in lines if ln.kind == "body"]
    switches = sum(1 for a, b in zip(sides, sides[1:]) if {a, b} == {"L", "R"})
    if switches <= max(6, len(sides) // 6):
        return lines  # column order already (the usual case): keep the order the PDF has
    # Lines that span both columns (titles, wide figures) cut the page into bands, read top to bottom;
    # within a band the left column comes before the right one.
    ordered: list[Line] = []
    band: list[Line] = []

    def flush() -> None:
        band.sort(key=lambda ln: (_column(ln, gutter) == "R", -ln.y1))
        ordered.extend(band)
        band.clear()

    for line in sorted(lines, key=lambda ln: -ln.y1):
        if _column(line, gutter) == "S" and line.kind == "body":
            flush()
            ordered.append(line)
        else:
            band.append(line)
    flush()
    return ordered


def _classify(pages: list[tuple[list[Line], float, float, list]]) -> float:
    """Mark furniture, figure text and footnotes in place; return the body font size."""
    sizes: Counter = Counter()
    for lines, *_ in pages:
        for ln in lines:
            sizes[ln.size] += len(ln.text)
    body_size = sizes.most_common(1)[0][0] if sizes else 10.0

    # Running heads and page numbers: in the top or bottom margin, and the same on several pages.
    shapes: Counter = Counter()
    for lines, _, height, _ in pages:
        for shape in {_shape(ln.text) for ln in lines
                      if ln.y0 > height * (1 - MARGIN) or ln.y1 < height * MARGIN}:
            shapes[shape] += 1
    repeated = max(3, len(pages) // 3)
    for lines, width, height, regions in pages:
        mostly_rotated = sum(ln.rotated for ln in lines) * 2 > len(lines)
        for ln in lines:
            in_margin = ln.y0 > height * (1 - MARGIN) or ln.y1 < height * MARGIN
            if (ln.rotated and not mostly_rotated and not any(_inside(ln, r) for r in regions)
                    and (ln.x1 < width * 0.12 or ln.x0 > width * 0.88)):
                ln.kind = "furniture"  # the arXiv stamp and other text up the margin
            elif in_margin and (_NUMBER_ONLY.match(ln.text) or shapes[_shape(ln.text)] >= repeated):
                ln.kind = "furniture"
            elif any(_inside(ln, r) for r in regions) and not _CAPTION.match(ln.text):
                ln.kind = "figure"

        lines[:] = _rows(lines)

        # Footnotes: smaller than the body, in the lower part of the page, with no body text below them.
        for ln in lines:
            if ln.kind != "body" or ln.size >= body_size * 0.9 or ln.y1 > height * 0.4 or _CAPTION.match(ln.text):
                continue
            below = any(o.kind == "body" and o.size >= body_size * 0.9 and o.y1 < ln.y0
                        and o.x0 < ln.x1 and ln.x0 < o.x1 for o in lines)
            if not below:
                ln.kind = "note"
    return body_size


_WORD = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")


def _join_hyphens(lines: list[Line], words: set[str]) -> None:
    """Move the rest of a word split by a soft hyphen up to its first half.

    A hyphen at the end of a line looks the same whether TeX put it there or the word has one
    ("natural-language"), so *words* (every word of the document, lower case) decides: the hyphen
    stays when the document writes the word with it elsewhere and never without.
    """
    body = [ln for ln in lines if ln.kind in ("body", "note")]
    for line, following in zip(body, body[1:]):
        if line.hyphen and following.text:
            word, _, rest = following.text.partition(" ")
            head = _WORD.findall(line.text[-40:])
            tail = _WORD.findall(word)
            keep = False
            if head and tail:
                a, b = head[-1].lower(), tail[0].lower()
                keep = f"{a}-{b}" in words and f"{a}{b}" not in words
            line.text += ("-" if keep else "") + word
            following.text = rest


def _render(number: int, lines: list[Line], scanned: bool) -> str:
    labels = []
    for ln in lines:
        match = _CAPTION.match(ln.text) if ln.kind == "body" else None
        if match and f"{match.group(1)} {match.group(2)}" not in labels:
            labels.append(f"{match.group(1)} {match.group(2)}")
    header = f"--- page {number} ---" + (f" [{', '.join(labels)}]" if labels else "")
    if scanned:
        return (f"{header}\n[this page has no text layer (a scanned page?): "
                f"Read the PDF with page_number={number} to see it]")
    out: list[str] = []
    figure: list[str] = []

    def flush_figure() -> None:
        if figure:
            text = " ".join(figure)
            if len(text) > FIGURE_TEXT_CHARS:
                text = text[:FIGURE_TEXT_CHARS].rsplit(" ", 1)[0] + " …"
            out.append(f"[figure text: {text}]")
            figure.clear()

    for ln in lines:
        if ln.kind == "figure":
            figure.append(ln.text)
            continue
        flush_figure()
        if ln.kind == "body" and ln.text:
            out.append(ln.text)
    flush_figure()
    notes = [ln.text for ln in lines if ln.kind == "note" and ln.text]
    if notes:
        out.append("[footnotes]")
        out.extend(notes)
    return "\n".join([header, *out])


def extract(data: bytes) -> tuple[str, int]:
    """``(text, pages)`` of a PDF, with a ``--- page N ---`` line before each page."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(data)
    try:
        pages = []
        scanned = []
        for index in range(len(document)):
            page = document[index]
            width, height = page.get_size()
            textpage = page.get_textpage()
            try:
                lines = _page_lines(textpage)
            except Exception as e:  # a broken page must not lose the rest of the document
                lines = [Line(f"[text of this page could not be extracted: {e}]", 0, height / 2, width,
                              height / 2, 0, False, False)]
            regions, largest = _regions(page, width, height)
            pages.append((lines, width, height, regions))
            scanned.append(sum(len(ln.text) for ln in lines) < 40 and largest > 0.5)
        _classify(pages)
        words = {w.lower() for lines, *_ in pages for ln in lines for w in _WORD.findall(ln.text)}
        parts = []
        for number, (lines, width, _, _) in enumerate(pages, 1):
            gutter = _two_columns(lines, width)
            if gutter is not None:
                lines = _in_reading_order(lines, gutter)
            _join_hyphens(lines, words)
            parts.append(_render(number, lines, scanned[number - 1]))
        return "\n\n".join(parts) + "\n", len(pages)
    finally:
        document.close()
