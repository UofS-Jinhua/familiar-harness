"""What the Excel and PowerPoint readers share: the zip's XML parts, relationships and picture markers.

Both formats come in two XML dialects (transitional and strict) that differ only in namespace URIs,
so elements are matched by their local name.
"""

import io
import posixpath
import zipfile
from xml.etree import ElementTree

from familiar.docxtext import IMAGE_MIME


def local(tag: str) -> str:
    """``row`` for ``{namespace}row``."""
    return tag.rsplit("}", 1)[-1]


def children(element, name: str) -> list:
    return [child for child in element if local(child.tag) == name]


def child(element, name: str):
    return next((c for c in element if local(c.tag) == name), None)


def descendant(element, name: str):
    return next((c for c in element.iter() if local(c.tag) == name), None)


def rel_id(element, name: str = "id") -> str:
    """The ``r:id`` (or ``r:embed`` …) attribute of *element*, whichever relationships namespace it uses."""
    for key, value in element.attrib.items():
        if key.endswith("}" + name) and "relationships" in key:
            return value
    return ""


def open_zip(data: bytes, what: str) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError(f"not {what} (it is not a zip archive)") from None


def part(archive: zipfile.ZipFile, name: str):
    """The parsed XML part *name*, or ``None`` if the zip has no such part."""
    try:
        return ElementTree.fromstring(archive.read(name))
    except KeyError:
        return None


def relationships(archive: zipfile.ZipFile, name: str) -> dict[str, tuple[str, str]]:
    """``id -> (zip path, type)`` of the parts the part *name* refers to (external links left out)."""
    folder, base = posixpath.split(name)
    root = part(archive, posixpath.join(folder, "_rels", base + ".rels"))
    if root is None:
        return {}
    out = {}
    for rel in root:
        if local(rel.tag) != "Relationship" or rel.get("TargetMode") == "External":
            continue
        target = rel.get("Target", "")
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out[rel.get("Id", "")] = (path, rel.get("Type", "").rsplit("/", 1)[-1])
    return out


class Pictures:
    """Pictures in the order the text first meets them, each numbered once however often it recurs."""

    def __init__(self):
        self.paths: list[str] = []

    def marker(self, path: str) -> str:
        if not path:
            return ""
        if path not in self.paths:
            self.paths.append(path)
        number = self.paths.index(path) + 1
        suffix = posixpath.splitext(path)[1].lower()
        how = (f"Read this file with page_number={number} to see it" if suffix in IMAGE_MIME
               else f"a {suffix.lstrip('.').upper() or 'picture'} file, which cannot be shown")
        return f"[image {number}: {posixpath.basename(path)}; {how}]"


def picture(data: bytes, paths: list[str], number: int) -> tuple[bytes, str, int]:
    """``(bytes, mime type, image count)`` of the *number*-th (1-based) of *paths* in the zip *data*."""
    if not 1 <= number <= len(paths):
        raise ValueError(f"the file has {len(paths)} image(s); image {number} does not exist")
    path = paths[number - 1]
    mime = IMAGE_MIME.get(posixpath.splitext(path)[1].lower())
    if not mime:
        raise ValueError(f"image {number} is {posixpath.basename(path)}, a format that cannot be shown")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(path), mime, len(paths)


def cell_text(text: str) -> str:
    """Text fit for one cell of a ``| a | b |`` row."""
    return " ".join(text.split()).replace("|", "\\|")
