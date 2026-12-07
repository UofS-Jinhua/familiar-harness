"""The text of a Word document (.docx), and the pictures in it, with the standard library only.

A .docx is a zip: the body is ``word/document.xml``, pictures are under ``word/media/`` and the
relationship file maps the ids the body uses to those files. The text keeps what a reader needs:
headings as ``#`` lines, list items as ``-``, tables as ``| a | b |`` rows, footnotes at the end, and
a marker where each picture is, numbered in order, so ``Read(file, page_number=N)`` can show the Nth.
Deleted text of tracked changes and field codes are left out; inserted text is ordinary text.
"""

import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
V = "{urn:schemas-microsoft-com:vml}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
              ".webp": "image/webp"}
_HEADING = re.compile(r"^(?:heading|标题)\s*(\d)$", re.IGNORECASE)


def _xml(archive: zipfile.ZipFile, name: str):
    try:
        return ElementTree.fromstring(archive.read(name))
    except KeyError:
        return None


def _relationships(archive: zipfile.ZipFile) -> dict[str, str]:
    root = _xml(archive, "word/_rels/document.xml.rels")
    if root is None:
        return {}
    return {rel.get("Id"): posixpath.normpath(posixpath.join("word", rel.get("Target", "")))
            for rel in root.iter(f"{REL}Relationship") if rel.get("TargetMode") != "External"}


def _heading_levels(archive: zipfile.ZipFile) -> dict[str, int]:
    """Style id -> heading level, from the style names (ids are localised: a Chinese Word uses "1")."""
    root = _xml(archive, "word/styles.xml")
    levels: dict[str, int] = {}
    if root is None:
        return levels
    for style in root.iter(f"{W}style"):
        name = style.find(f"{W}name")
        match = _HEADING.match(name.get(f"{W}val", "") if name is not None else "")
        if match:
            levels[style.get(f"{W}styleId", "")] = int(match.group(1))
        elif name is not None and name.get(f"{W}val", "").lower() == "title":
            levels[style.get(f"{W}styleId", "")] = 1
    return levels


class _Reader:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.rels = _relationships(archive)
        self.levels = _heading_levels(archive)
        self.images: list[str] = []  # zip paths, in the order they appear

    def image(self, rel_id: str) -> str:
        target = self.rels.get(rel_id, "")
        if not target:
            return ""
        if target not in self.images:
            self.images.append(target)
        number = self.images.index(target) + 1
        suffix = posixpath.splitext(target)[1].lower()
        how = (f"Read this file with page_number={number} to see it" if suffix in IMAGE_MIME
               else f"a {suffix.lstrip('.').upper() or 'picture'} file, which cannot be shown")
        return f"[image {number}: {posixpath.basename(target)}; {how}]"

    def inline(self, element) -> str:
        """The text of a paragraph's runs, in order."""
        out: list[str] = []
        for node in element.iter():
            tag = node.tag
            if tag == f"{W}t":
                out.append(node.text or "")
            elif tag == f"{W}tab":
                out.append("\t")
            elif tag in (f"{W}br", f"{W}cr"):
                out.append("\n")
            elif tag == f"{W}footnoteReference":
                out.append(f"^{node.get(f'{W}id')}")
            elif tag == f"{A}blip":
                out.append(" " + self.image(node.get(f"{R}embed", "")) + " ")
            elif tag == f"{V}imagedata":
                out.append(" " + self.image(node.get(f"{R}id", "")) + " ")
        return "".join(out)

    def paragraph(self, p) -> str:
        props = p.find(f"{W}pPr")
        prefix = ""
        if props is not None:
            style = props.find(f"{W}pStyle")
            level = self.levels.get(style.get(f"{W}val", "")) if style is not None else None
            outline = props.find(f"{W}outlineLvl")
            if level is None and outline is not None:
                level = int(outline.get(f"{W}val", "0")) + 1
            numbering = props.find(f"{W}numPr")
            if level:
                prefix = "#" * min(level, 6) + " "
            elif numbering is not None:
                depth = numbering.find(f"{W}ilvl")
                prefix = "  " * int(depth.get(f"{W}val", "0") if depth is not None else 0) + "- "
        text = re.sub(r"[ \t]+\n", "\n", self.inline(p)).strip()
        return prefix + text if text else ""

    def table(self, tbl) -> list[str]:
        rows = []
        for tr in tbl.findall(f"{W}tr"):
            cells = []
            for tc in tr.findall(f"{W}tc"):
                parts = [self.paragraph(p) for p in tc.iter(f"{W}p")]
                cells.append(" ".join(part.replace("\n", " ") for part in parts if part).replace("|", "\\|"))
            rows.append("| " + " | ".join(cells) + " |")
        return rows

    def block(self, parent) -> list[str]:
        out: list[str] = []
        for child in parent:
            if child.tag == f"{W}p":
                text = self.paragraph(child)
                if text:
                    out.append(text)
            elif child.tag == f"{W}tbl":
                out.extend(["", *self.table(child), ""])
            elif child.tag == f"{W}sdt":  # a content control: its content is ordinary blocks
                content = child.find(f"{W}sdtContent")
                if content is not None:
                    out.extend(self.block(content))
        return out

    def footnotes(self) -> list[str]:
        root = _xml(self.archive, "word/footnotes.xml")
        if root is None:
            return []
        notes = []
        for note in root.iter(f"{W}footnote"):
            if note.get(f"{W}type") in ("separator", "continuationSeparator", "continuationNotice"):
                continue
            text = " ".join(t for t in (self.paragraph(p) for p in note.iter(f"{W}p")) if t)
            if text:
                notes.append(f"^{note.get(f'{W}id')} {text}")
        return notes


def _clean(element) -> None:
    """Drop deleted text and field codes, which are in the XML but not on the page."""
    for parent in element.iter():
        for child in list(parent):
            if child.tag in (f"{W}del", f"{W}delText", f"{W}instrText"):
                parent.remove(child)


def extract(data: bytes) -> tuple[str, list[str]]:
    """``(text, image paths in the zip)`` of a .docx; ``ValueError`` if it is not one."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("not a .docx file (it is not a zip archive)") from None
    with archive:
        root = _xml(archive, "word/document.xml")
        if root is None:
            raise ValueError("not a .docx file (it has no word/document.xml)")
        _clean(root)
        reader = _Reader(archive)
        body = root.find(f"{W}body")
        lines = reader.block(body if body is not None else root)
        notes = reader.footnotes()
        if notes:
            lines += ["", "[footnotes]", *notes]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        return text + "\n", reader.images


def image(data: bytes, number: int) -> tuple[bytes, str, int]:
    """``(bytes, mime type, image count)`` of the *number*-th picture (1-based) of a .docx."""
    _, images = extract(data)
    if not 1 <= number <= len(images):
        raise ValueError(f"the document has {len(images)} image(s); image {number} does not exist")
    path = images[number - 1]
    mime = IMAGE_MIME.get(posixpath.splitext(path)[1].lower())
    if not mime:
        raise ValueError(f"image {number} is {posixpath.basename(path)}, a format that cannot be shown")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(path), mime, len(images)
