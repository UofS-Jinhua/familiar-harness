"""Excel workbooks and PowerPoint decks: cells, dates, formulas, slides, tables, pictures and notes,
from real .xlsx and .pptx files written by the test."""

import io
import zipfile

import pytest

from familiar import pptxtext, xlsxtext
from familiar.agent.research import check_citations, document_pages, documents_index, with_file_names
from familiar.attachments import ATTACHMENT_DIR, AttachmentStore, describe, place
from familiar.models.probe import solid_png
from familiar.tools import Workspace, make_tools
from familiar.tools.base import ToolError, ToolOutput

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
PNG = solid_png(4, 4, (0, 0, 255))


def rels(*targets: tuple[str, str, str]) -> str:
    return (f'<Relationships xmlns="{PKG}">' + "".join(
        f'<Relationship Id="{rid}" Type="{R}/{kind}" Target="{target}"/>' for rid, kind, target in targets)
        + "</Relationships>")


def zipped(parts: dict[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, content in parts.items():
            z.writestr(name, content)
    return out.getvalue()


def make_xlsx() -> bytes:
    workbook = (f'<workbook xmlns="{MAIN}" xmlns:r="{R}"><sheets>'
                '<sheet name="Sales" sheetId="1" r:id="rId1"/>'
                '<sheet name="Scratch" sheetId="2" state="hidden" r:id="rId2"/>'
                '<sheet name="Blank" sheetId="3" r:id="rId3"/></sheets></workbook>')
    strings = (f'<sst xmlns="{MAIN}"><si><t>Region</t></si><si><t>Revenue</t></si><si><t>Date</t></si>'
               '<si><t>Share</t></si><si><r><t>North</t></r><r><t xml:space="preserve"> | east</t></r>'
               '<rPh><t>ほく</t></rPh></si><si><t>South</t></si><si><t>Total</t></si></sst>')
    styles = (f'<styleSheet xmlns="{MAIN}"><numFmts><numFmt numFmtId="164" formatCode="yyyy/mm/dd"/></numFmts>'
              '<cellXfs><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="10"/><xf numFmtId="20"/></cellXfs>'
              '</styleSheet>')
    sales = (f'<worksheet xmlns="{MAIN}"><sheetData>'
             '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c>'
             '<c r="D1" t="s"><v>3</v></c></row>'
             '<row r="2"><c r="A2" t="s"><v>4</v></c><c r="B2"><v>1200.5</v></c><c r="C2" s="1"><v>45658</v></c>'
             '<c r="D2" s="2"><v>0.125</v></c></row>'
             '<row r="4"><c r="A4" t="s"><v>5</v></c><c r="B4"><v>0.30000000000000004</v></c>'
             '<c r="C4" s="3"><v>0.75</v></c><c r="D4" t="b"><v>1</v></c></row>'
             '<row r="5"/>'
             '<row r="6"><c r="A6" t="s"><v>6</v></c><c r="B6"><f>SUM(B2:B4)</f><v>1200.8</v></c>'
             '<c r="E6" t="inlineStr"><is><t>checked</t></is></c></row>'
             '</sheetData></worksheet>')
    scratch = (f'<worksheet xmlns="{MAIN}"><sheetData><row r="3"><c r="C3" t="str"><f>"a"&amp;"b"</f><v>ab</v></c>'
               '</row></sheetData></worksheet>')
    blank = f'<worksheet xmlns="{MAIN}"><sheetData/></worksheet>'
    return zipped({
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": rels(("rId1", "worksheet", "worksheets/sheet1.xml"),
                                           ("rId2", "worksheet", "/xl/worksheets/sheet2.xml"),
                                           ("rId3", "worksheet", "worksheets/sheet3.xml")),
        "xl/sharedStrings.xml": strings,
        "xl/styles.xml": styles,
        "xl/worksheets/sheet1.xml": sales,
        "xl/worksheets/sheet2.xml": scratch,
        "xl/worksheets/sheet3.xml": blank,
    })


def test_a_workbook_reads_as_tables_with_cell_names_values_and_formulas():
    text, sheets = xlsxtext.extract(make_xlsx())
    lines = text.splitlines()
    assert sheets == 3
    assert lines[0] == "# Sheet 1: Sales (rows 1-6, columns A-E)"
    assert lines[1:3] == ["|   | A | B | C | D | E |", "|---|---|---|---|---|---|"]
    assert "| 1 | Region | Revenue | Date | Share |  |" in lines
    # shared strings with runs (phonetic guide dropped, pipe escaped), a date and a percentage
    assert "| 2 | North \\| east | 1200.5 | 2025-01-01 | 12.5% |  |" in lines
    # float noise cleaned, a time of day, a boolean; the empty rows 3 and 5 are left out
    assert "| 4 | South | 0.3 | 18:00 | TRUE |  |" in lines
    sales = lines[:lines.index("[formulas]")]
    assert not any(line.startswith(("| 3 |", "| 5 |")) for line in sales)
    assert "| 6 | Total | 1200.8 |  |  | checked |" in lines
    assert lines[lines.index("[formulas]") + 1] == "B6: =SUM(B2:B4)"
    assert "# Sheet 2: Scratch (hidden) (rows 3-3, columns C-C)" in lines and "C3: =\"a\"&\"b\"" in lines
    assert "# Sheet 3: Blank (empty)" in lines


def test_a_long_sheet_stops_with_a_count_of_what_is_left(monkeypatch):
    monkeypatch.setattr(xlsxtext, "MAX_ROWS", 2)
    text, _ = xlsxtext.extract(make_xlsx())
    assert "# Sheet 1: Sales (rows 1-6, columns A-D)" in text
    assert "[2 more non-empty rows not shown; read them with a script]" in text


def test_dates_follow_the_workbook_calendar():
    assert xlsxtext._date("1", xlsxtext.datetime.datetime(1899, 12, 30)) == "1900-01-01"
    assert xlsxtext._date("61", xlsxtext.datetime.datetime(1899, 12, 30)) == "1900-03-01"
    assert xlsxtext._date("0", xlsxtext.datetime.datetime(1904, 1, 1)) == "1904-01-01"
    assert xlsxtext.column_name(28) == "AB"


def sp(text_xml: str, ph: str = "") -> str:
    nv = f'<p:nvPr><p:ph type="{ph}"/></p:nvPr>' if ph else "<p:nvPr/>"
    return f'<p:sp><p:nvSpPr><p:cNvPr id="1" name="s"/><p:cNvSpPr/>{nv}</p:nvSpPr><p:txBody>{text_xml}</p:txBody></p:sp>'


def para(text: str, level: int = 0) -> str:
    props = f'<a:pPr lvl="{level}"/>' if level else ""
    return f"<a:p>{props}<a:r><a:t>{text}</a:t></a:r></a:p>"


def slide(shapes: str, hidden: bool = False) -> str:
    show = ' show="0"' if hidden else ""
    return f'<p:sld xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}"{show}><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:sld>'


def make_pptx() -> bytes:
    logo = '<p:pic><p:nvPicPr><p:cNvPr id="9" name="logo"/></p:nvPicPr><p:blipFill><a:blip r:embed="rId2"/></p:blipFill></p:pic>'
    table = ('<p:graphicFrame><p:nvGraphicFramePr/><a:graphic><a:graphicData><a:tbl>'
             + "".join("<a:tr>" + "".join(f"<a:tc><a:txBody>{para(c)}</a:txBody></a:tc>" for c in row) + "</a:tr>"
                       for row in (("Model", "Accuracy"), ("Ours", "84.5")))
             + "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>")
    first = slide(sp(para("Quarterly review"), "ctrTitle") + sp(para("Placeholder team"), "subTitle")
                  + logo + sp(para("7"), "sldNum"))
    second = slide(sp(para("Results"), "title") + sp(para("Accuracy rose") + para("on the held-out set", 1))
                   + f"<p:grpSp><p:nvGrpSpPr/>{table}</p:grpSp>" + logo)
    third = slide(sp(para("Backup"), "title"), hidden=True)
    notes = (f'<p:notes xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree>{sp(para("Mention the baseline."), "body")}'
             f'{sp(para("2"), "sldNum")}</p:spTree></p:cSld></p:notes>')
    presentation = (f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst><p:sldId id="256" r:id="rId7"/>'
                    '<p:sldId id="257" r:id="rId8"/><p:sldId id="258" r:id="rId9"/></p:sldIdLst></p:presentation>')
    return zipped({
        "ppt/presentation.xml": presentation,
        "ppt/_rels/presentation.xml.rels": rels(("rId7", "slide", "slides/slide1.xml"),
                                                ("rId8", "slide", "slides/slide2.xml"),
                                                ("rId9", "slide", "slides/slide3.xml")),
        "ppt/slides/slide1.xml": first,
        "ppt/slides/slide2.xml": second,
        "ppt/slides/slide3.xml": third,
        "ppt/slides/_rels/slide1.xml.rels": rels(("rId2", "image", "../media/image1.png")),
        "ppt/slides/_rels/slide2.xml.rels": rels(("rId2", "image", "../media/image1.png"),
                                                 ("rId3", "notesSlide", "../notesSlides/notesSlide2.xml")),
        "ppt/notesSlides/notesSlide2.xml": notes,
        "ppt/media/image1.png": PNG,
    })


def test_a_deck_reads_slide_by_slide_with_titles_tables_pictures_and_notes():
    text, slides, images = pptxtext.extract(make_pptx())
    lines = text.splitlines()
    marker = "[image 1: image1.png; Read this file with page_number=1 to see it]"
    assert slides == 3 and images == ["ppt/media/image1.png"]
    assert lines[:4] == ["--- slide 1 ---", "# Quarterly review", "Placeholder team", marker]
    assert "7" not in lines  # the slide number placeholder
    second = lines[lines.index("--- slide 2 ---"):lines.index("--- slide 3 (hidden) ---")]
    assert second[1:4] == ["# Results", "Accuracy rose", "  on the held-out set"]
    assert "| Model | Accuracy |" in second and "| Ours | 84.5 |" in second
    assert second.count(marker) == 1  # the same logo keeps its number
    assert second[second.index("[notes]") + 1:] == ["Mention the baseline.", ""]
    assert lines[-1] == "# Backup"


def test_read_shows_workbooks_and_decks_and_refuses_to_edit_them(project):
    (project / "sales.xlsx").write_bytes(make_xlsx())
    (project / "review.pptx").write_bytes(make_pptx())
    (project / "old.xls").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(64))
    tools = {t.name: t for t in make_tools(Workspace(project))}
    sheet = tools["Read"].call({"file_path": "sales.xlsx"})
    assert "cells of an Excel workbook with 3 sheet(s)" in sheet and "B6: =SUM(B2:B4)" in sheet
    deck = tools["Read"].call({"file_path": "review.pptx"})
    assert "PowerPoint deck with 3 slide(s) and 1 image(s)" in deck and "# Results" in deck
    shown = tools["Read"].call({"file_path": "review.pptx", "page_number": 1})
    assert isinstance(shown, ToolOutput) and shown.images[0].startswith("data:image/png;base64,")
    with pytest.raises(ToolError, match="image 2 does not exist"):
        tools["Read"].call({"file_path": "review.pptx", "page_number": 2})
    assert "old binary Office file (.xls)" in tools["Read"].call({"file_path": "old.xls"})
    for name in ("sales.xlsx", "review.pptx"):
        with pytest.raises(ToolError, match="not a text file"):
            tools["Edit"].call({"file_path": name, "old_string": "a", "new_string": "b"})


def test_attached_workbooks_and_decks_get_their_text_beside_them(tmp_path, project):
    store = AttachmentStore(tmp_path / "store")
    book, deck = store.add(make_xlsx(), "sales.xlsx"), store.add(make_pptx(), "review.pptx")
    assert (book.kind, book.pages) == ("xlsx", 3)
    assert (deck.kind, deck.pages, deck.images) == ("pptx", 3, 1)
    placed = place(store, [book, deck], project)
    assert [p.text_path for p in placed] == [f"{ATTACHMENT_DIR}/sales.xlsx.txt", f"{ATTACHMENT_DIR}/review.pptx.txt"]
    assert "B6: =SUM(B2:B4)" in (project / placed[0].text_path).read_text(encoding="utf-8")
    seeing, blind = describe(placed, vision=True), describe(placed, vision=False)
    assert "Excel workbook, 3 sheet(s)" in seeing and "PowerPoint deck, 3 slide(s), 1 image(s)" in seeing
    assert "PowerPoint deck with page_number=N" in seeing and "page_number=N" not in blind


def test_research_mode_reads_a_deck_slide_by_slide_and_checks_slide_citations(project):
    deck = project / "review.pptx"
    deck.write_bytes(make_pptx())
    pages = document_pages(deck)
    assert [page.number for page in pages] == [1, 2, 3]
    quote = '"Accuracy rose on the held-out set"'
    named = with_file_names(f"- {quote} [slide 2]", "review.pptx")
    assert named == f"- {quote} [review.pptx, slide 2]"
    assert "1 found on the cited page" in check_citations(named, "review.pptx", pages)
    moved = check_citations(f"- {quote} [review.pptx, slide 3]", "review.pptx", pages)
    assert "quote is on page 2, but the line cites page 3" in moved
    assert "1 to a page that does not exist" in check_citations("- a claim [review.pptx, slide 9]", "review.pptx", pages)
    assert "- review.pptx — Quarterly review · 3 slides · no notes" in documents_index(project)
    tools = {t.name: t for t in make_tools(Workspace(project))}
    second = tools["Read"].call({"file_path": "review.pptx", "pages": "2"})
    assert "--- slide 2 ---" in second and "# Results" in second
    assert "Quarterly review" not in second and "Backup" not in second


def test_files_that_are_not_workbooks_or_decks_are_refused():
    with pytest.raises(ValueError, match="not an Excel workbook"):
        xlsxtext.extract(b"plain text, not a zip")
    with pytest.raises(ValueError, match="not a PowerPoint deck"):
        pptxtext.extract(zipped({"word/document.xml": "<w/>"}))
