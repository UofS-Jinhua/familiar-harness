"""Build the Familiar icons from the ink fox artwork in assets/icon-source.png.

Writes assets/familiar.ico (the shortcut, the desktop window and its taskbar button) and
frontend/public/icon.png (the page's favicon and the logo in the top bar; ``npm run build`` copies it
into the package). Both outputs are committed, so setup needs neither this script nor Pillow; run it
only when the artwork changes:

    .venv\\Scripts\\python -m pip install pillow
    .venv\\Scripts\\python scripts/make_icon.py

The PNG already has the rounded tile and transparent corners from assets/icon-source.svg.
Resize the whole tile at every size so the ears, tail and prompt keep their proportions.
"""

from io import BytesIO
from pathlib import Path

from PIL import Image

SIZES = (16, 24, 32, 48, 64, 128, 256)
PAGE_ICON_SIZE = 128
ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "assets" / "icon-source.png"


def png_bytes(image: Image.Image) -> bytes:
    out = BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def ico(images: list[tuple[int, bytes]]) -> bytes:
    """An .ico holding PNG-encoded images (supported since Windows Vista)."""
    import struct

    offset = 6 + 16 * len(images)
    directory, body = b"", b""
    for size, data in images:
        directory += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        body += data
        offset += len(data)
    return struct.pack("<HHH", 0, 1, len(images)) + directory + body


def main() -> None:
    with Image.open(SOURCE) as source:
        art = source.convert("RGBA")
    images = {size: png_bytes(art.resize((size, size), Image.Resampling.LANCZOS)) for size in SIZES}
    target = ROOT / "assets" / "familiar.ico"
    target.write_bytes(ico(list(images.items())))
    print(f"wrote {target} ({target.stat().st_size:,} bytes, sizes {', '.join(str(s) for s in SIZES)})")
    page_icon = ROOT / "frontend" / "public" / "icon.png"
    page_icon.write_bytes(images[PAGE_ICON_SIZE])
    print(f"wrote {page_icon}")


if __name__ == "__main__":
    main()
