"""Word documents: text, tables, pictures and footnotes, from a real .docx written by the test."""

import io
import zipfile

import pytest

from familiar import docxtext
from familiar.attachments import ATTACHMENT_DIR, AttachmentStore, describe, place
from familiar.models.probe import solid_png
from familiar.tools import Workspace, make_tools
from familiar.tools.base import ToolError, ToolOutput

NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
      'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"')
PNG = solid_png(4, 4, (255, 0, 0))


def para(text: str, style: str = "", numbered: bool = False) -> str:
    props = f'<w:pStyle w:val="{style}"/>' if style else ""
    if numbered:
        props += '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
    return f"<w:p><w:pPr>{props}</w:pPr><w:r><w:t xml:space=\"preserve\">{text}</w:t></w:r></w:p>"


def make_docx() -> bytes:
    picture = ('<w:p><w:r><w:drawing><a:graphic><a:graphicData><a:blip r:embed="rId5"/>'
               '</a:graphicData></a:graphic></w:drawing></w:r></w:p>')
    table = ("<w:tbl>" + "".join(
        "<w:tr>" + "".join(f"<w:tc>{para(cell)}</w:tc>" for cell in row) + "</w:tr>"
        for row in (("Model", "Accuracy"), ("Baseline", "71.2"), ("Ours", "84.5"))) + "</w:tbl>")
    tracked = ('<w:p><w:r><w:t>Kept text</w:t></w:r><w:del><w:r><w:delText> removed by review</w:delText></w:r>'
               '</w:del><w:r><w:t xml:space="preserve"> and more.</w:t></w:r>'
               '<w:r><w:footnoteReference w:id="1"/></w:r></w:p>')
    body = (para("Placeholder report", "1") + para("The study measures accuracy.") + para("first point", numbered=True)
            + picture + table + tracked)
    styles = (f'<w:styles {NS}><w:style w:styleId="1"><w:name w:val="heading 1"/></w:style></w:styles>')
    rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId5" Target="media/image1.png" Type="image"/></Relationships>')
    notes = (f'<w:footnotes {NS}><w:footnote w:type="separator" w:id="-1"><w:p/></w:footnote>'
             f'<w:footnote w:id="1">{para("Measured on the placeholder set.")}</w:footnote></w:footnotes>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}</w:body></w:document>")
        z.writestr("word/styles.xml", styles)
        z.writestr("word/_rels/document.xml.rels", rels)
        z.writestr("word/footnotes.xml", notes)
        z.writestr("word/media/image1.png", PNG)
    return out.getvalue()


def test_text_keeps_headings_lists_tables_pictures_and_footnotes():
    text, images = docxtext.extract(make_docx())
    lines = text.splitlines()
    assert lines[0] == "# Placeholder report"
    assert "- first point" in lines
    assert "| Model | Accuracy |" in lines and "| Ours | 84.5 |" in lines
    assert "[image 1: image1.png; Read this file with page_number=1 to see it]" in lines
    assert "Kept text and more.^1" in lines and "removed by review" not in text
    assert lines[-2:] == ["[footnotes]", "^1 Measured on the placeholder set."]
    assert images == ["word/media/image1.png"]


def test_read_shows_a_word_document_and_its_pictures(project):
    (project / "report.docx").write_bytes(make_docx())
    tools = {t.name: t for t in make_tools(Workspace(project))}
    text = tools["Read"].call({"file_path": "report.docx"})
    assert "text of a Word document with 1 image(s)" in text and "| Ours | 84.5 |" in text
    shown = tools["Read"].call({"file_path": "report.docx", "page_number": 1})
    assert isinstance(shown, ToolOutput) and shown.images[0].startswith("data:image/png;base64,")
    with pytest.raises(ToolError, match="image 2 does not exist"):
        tools["Read"].call({"file_path": "report.docx", "page_number": 2})
    with pytest.raises(ToolError, match="not a text file"):
        tools["Edit"].call({"file_path": "report.docx", "old_string": "a", "new_string": "b"})


def test_an_attached_word_document_gets_its_text_beside_it(tmp_path, project):
    store = AttachmentStore(tmp_path / "store")
    attachment = store.add(make_docx(), "report.docx")
    assert attachment.kind == "docx" and attachment.images == 1
    [placed] = place(store, [attachment], project)
    assert placed.text_path == f"{ATTACHMENT_DIR}/report.docx.txt"
    assert "# Placeholder report" in (project / placed.text_path).read_text(encoding="utf-8")
    seeing, blind = describe([placed], vision=True), describe([placed], vision=False)
    assert "Word document, 1 image(s)" in seeing and "Nth image" in seeing and "Nth image" not in blind


def test_a_file_that_is_not_a_docx_is_refused():
    with pytest.raises(ValueError, match="not a .docx"):
        docxtext.extract(b"plain text, not a zip")
