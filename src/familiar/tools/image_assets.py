"""Local image conversion; resizing preserves aspect ratio and never claims to remove a background."""

import io
import re

from PIL import Image, ImageOps, UnidentifiedImageError

from familiar.tools.base import ToolError

ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
MAX_PIXELS = 33_554_432
SIZE = re.compile(r"^\s*(\d{2,5})\s*[x×*]\s*(\d{2,5})\s*$")


def dimensions(size: str) -> tuple[int, int] | None:
    if not size:
        return None
    match = SIZE.fullmatch(size)
    if match is None:
        raise ToolError("size must look like 1024x1024, or be left out")
    width, height = map(int, match.groups())
    if not (16 <= width <= 8192 and 16 <= height <= 8192 and width * height <= MAX_PIXELS):
        raise ToolError("image dimensions must be 16..8192 with at most 33,554,432 pixels")
    return width, height


def icon_dimensions(given: list[int] | None) -> list[int]:
    if not isinstance(given, (list, type(None))):
        raise ToolError("icon_sizes must be an array of pixel sizes")
    if any(type(n) is not int or n not in ICON_SIZES for n in given or []):
        raise ToolError(f"icon_sizes must come from {ICON_SIZES}")
    return sorted(set(given or []))


def convert(data: bytes, suffix: str, size: tuple[int, int] | None = None,
            icons: list[int] | None = None, transparent: bool = False) -> tuple[bytes, dict[str, bytes], str]:
    """The requested main image, named PNG/ICO variants, and an honest note about transparency."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > MAX_PIXELS:
                raise ToolError("the source image is too large to convert safely")
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise ToolError(f"could not decode the generated image: {type(e).__name__}") from None
    has_alpha = image.getchannel("A").getextrema()[0] < 255
    note = (" The service returned an opaque picture: the requested transparent background was not supplied; "
            "no background removal was performed." if transparent and not has_alpha else "")

    def fit(box: tuple[int, int]) -> Image.Image:
        scaled = ImageOps.contain(image, box, Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", box, (0, 0, 0, 0))
        canvas.paste(scaled, ((box[0] - scaled.width) // 2, (box[1] - scaled.height) // 2))
        return canvas

    def encoded(picture: Image.Image, kind: str, **kwargs) -> bytes:
        if kind == "JPEG":
            flat = Image.new("RGB", picture.size, "white")
            flat.paste(picture, mask=picture.getchannel("A"))
            picture = flat
        out = io.BytesIO()
        picture.save(out, format=kind, **kwargs)
        return out.getvalue()

    kind = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP", ".gif": "GIF"}[suffix]
    main = encoded(fit(size) if size else image, kind)
    variants = {}
    if icons:
        for n in icons:
            variants[f"-{n}.png"] = encoded(fit((n, n)), "PNG")
        largest = max(icons)
        variants[".ico"] = encoded(fit((largest, largest)), "ICO", sizes=[(n, n) for n in icons])
    return main, variants, note
