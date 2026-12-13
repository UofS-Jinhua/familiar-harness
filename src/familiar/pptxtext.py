"""The text of a PowerPoint deck (.pptx, .pptm), and the pictures in it, with the standard library only.

A deck is a zip: ``ppt/presentation.xml`` lists the slides in order and its relationship file names each
slide's XML; a slide's own relationships name its pictures, charts, SmartArt data and speaker notes.
Each slide starts with a ``--- slide N ---`` line; its title becomes a ``#`` line, other text keeps the
outline level as indentation, tables become ``| a | b |`` rows and SmartArt its text as a list. Pictures
get a numbered marker where they are (a logo on every slide keeps one number), so
``Read(file, page_number=N)`` can show the Nth. Speaker notes follow their slide; slide numbers,
dates and footers are left out.
"""

from familiar.ooxml import (Pictures, cell_text, child, children, descendant, local, open_zip, part, picture,
                            rel_id, relationships)

_TITLES = {"title", "ctrTitle"}
_FURNITURE = {"sldNum", "dt", "ftr", "hdr"}


def _placeholder(shape) -> str | None:
    """The placeholder type of a shape (``"body"`` when it is one without a type), or ``None``."""
    for props in shape:
        if local(props.tag).startswith("nv"):
            ph = descendant(props, "ph")
            return None if ph is None else ph.get("type", "body")
    return None


def _paragraphs(body, title: bool) -> list[str]:
    lines = []
    for p in children(body, "p"):
        text = []
        for node in p.iter():
            name = local(node.tag)
            if name == "t":
                text.append(node.text or "")
            elif name == "br":
                text.append("\n")
        line = " ".join("".join(text).split()) if title else "".join(text).strip()
        if not line:
            continue
        if title:
            lines.append("# " + line)
        else:
            props = child(p, "pPr")
            level = int(props.get("lvl", "0")) if props is not None else 0
            lines.append("  " * level + line.replace("\n", "\n" + "  " * level))
    return lines


class _Slide:
    def __init__(self, archive, path: str, pictures: Pictures):
        self.archive, self.pictures = archive, pictures
        self.rels = relationships(archive, path)

    def shapes(self, tree) -> list[str]:
        out: list[str] = []
        for shape in tree:
            name = local(shape.tag)
            if name == "sp":
                kind = _placeholder(shape)
                body = child(shape, "txBody")
                if kind in _FURNITURE or body is None:
                    continue
                out += _paragraphs(body, kind in _TITLES)
            elif name == "grpSp":
                out += self.shapes(shape)
            elif name == "pic":
                blip = descendant(shape, "blip")
                path, _ = self.rels.get(rel_id(blip, "embed") if blip is not None else "", ("", ""))
                if path:
                    out.append(self.pictures.marker(path))
            elif name == "graphicFrame":
                out += self.frame(shape)
            elif name == "AlternateContent":  # newer markup with a fallback: read the first choice
                choice = next(iter(shape), None)
                if choice is not None:
                    out += self.shapes(choice)
        return out

    def frame(self, shape) -> list[str]:
        table = descendant(shape, "tbl")
        if table is not None:
            rows = []
            for tr in children(table, "tr"):
                cells = []
                for tc in children(tr, "tc"):
                    body = child(tc, "txBody")
                    cells.append(cell_text(" ".join(_paragraphs(body, False))) if body is not None else "")
                rows.append("| " + " | ".join(cells) + " |")
            return ["", *rows, ""]
        if descendant(shape, "chart") is not None:
            return ["[chart]"]
        diagram = descendant(shape, "relIds")
        if diagram is not None:  # SmartArt: its text lives in the data part
            path, _ = self.rels.get(rel_id(diagram, "dm"), ("", ""))
            data = part(self.archive, path) if path else None
            if data is not None:
                items = [" ".join((t.text or "").split()) for t in data.iter() if local(t.tag) == "t"]
                return ["- " + item for item in items if item]
        return []

    def notes(self) -> list[str]:
        path = next((p for p, kind in self.rels.values() if kind == "notesSlide"), "")
        root = part(self.archive, path) if path else None
        if root is None:
            return []
        lines = []
        for shape in root.iter():
            if local(shape.tag) == "sp" and _placeholder(shape) == "body":
                body = child(shape, "txBody")
                if body is not None:
                    lines += _paragraphs(body, False)
        return lines


def extract(data: bytes) -> tuple[str, int, list[str]]:
    """``(text, slide count, image paths in the zip)`` of a .pptx; ``ValueError`` if it is not one."""
    archive = open_zip(data, "a PowerPoint deck")
    with archive:
        root = part(archive, "ppt/presentation.xml")
        if root is None:
            raise ValueError("not a PowerPoint deck (it has no ppt/presentation.xml)")
        rels = relationships(archive, "ppt/presentation.xml")
        listed = child(root, "sldIdLst")
        slides = [rels.get(rel_id(s), ("", ""))[0] for s in children(listed, "sldId")] if listed is not None else []
        pictures = Pictures()
        out: list[str] = []
        for number, path in enumerate(slides, 1):
            xml = part(archive, path) if path else None
            if xml is None:
                continue
            hidden = " (hidden)" if xml.get("show", "1") in ("0", "false") else ""
            out.append(f"--- slide {number}{hidden} ---")
            slide = _Slide(archive, path, pictures)
            tree = descendant(xml, "spTree")
            out += slide.shapes(tree) if tree is not None else []
            notes = slide.notes()
            if notes:
                out += ["[notes]", *notes]
            out.append("")
        text = "\n".join(line for i, line in enumerate(out) if line or (i and out[i - 1]))
        return text.strip() + "\n", len(slides), pictures.paths


def image(data: bytes, number: int) -> tuple[bytes, str, int]:
    """``(bytes, mime type, image count)`` of the *number*-th picture (1-based) of a .pptx."""
    _, _, paths = extract(data)
    return picture(data, paths, number)
