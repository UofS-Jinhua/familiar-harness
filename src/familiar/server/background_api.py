"""The home page's own background pictures: the last five chosen, kept in Familiar's folder (Settings → General).

Each picture is one file in ``home_dir()/home-backgrounds``, named by its content (the same picture stored twice is
one file). The settings say which ones there are and which is shown:

- ``home_scene``: ``custom`` shows a picture or nothing; ``paper`` is the paper scene; unset is the sketch scene.
- ``home_backgrounds``: the pictures' names, the one used last first; at most ``KEEP``. Storing one more drops the
  one unused longest, file and all.
- ``home_background``: the name of the picture shown; unset is the plain background.

Every change goes through ``change_settings``, so every open window follows it.
"""

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from familiar.config import home_dir
from familiar.tools.base import ToolError
from familiar.tools.images import suffix_of

MAX_BACKGROUND_BYTES = 25 * 1024 * 1024
KEEP = 5
FOLDER = "home-backgrounds"
LEGACY = "home-background"  # the one picture of the version before the history
MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
NAME = re.compile(r"^[0-9a-f]{16}\.(png|jpg|webp|gif)$")


def _folder() -> Path:
    return home_dir() / FOLDER


def _name(data: bytes, suffix: str) -> str:
    return hashlib.sha256(data).hexdigest()[:16] + suffix


def _forget(names: list[str]) -> None:
    for name in names:
        (_folder() / name).unlink(missing_ok=True)


def _store(data: bytes, name: str) -> None:
    _folder().mkdir(parents=True, exist_ok=True)
    path = _folder() / name
    if not path.exists():
        path.write_bytes(data)


def adopt_legacy_picture(settings: dict[str, Any]) -> dict[str, Any]:
    """The settings that move the old single picture (and the old Blank and Picture scenes) into the history."""
    values: dict[str, Any] = {}
    if settings.get("home_scene") in ("blank", "image") or settings.get("home_wallpaper") == "off":
        values["home_scene"] = "custom"
    if settings.get("home_wallpaper") == "off":
        values["home_wallpaper"] = None
    if "home_background" in settings and not isinstance(settings["home_background"], str):
        values["home_background"] = None
    old = next((p for p in sorted(home_dir().glob(LEGACY + ".*")) if p.suffix in MEDIA), None)
    if old is not None:
        data = old.read_bytes()
        name = _name(data, old.suffix)
        _store(data, name)
        old.unlink()
        values["home_backgrounds"] = [name] + [n for n in settings.get("home_backgrounds") or [] if n != name][:KEEP - 1]
        if settings.get("home_scene") == "image":
            values["home_background"] = name
    return values


def make_background_router(api: Any, settings: Callable[[], dict[str, Any]],
                           change_settings: Callable[[dict[str, Any]], None]) -> APIRouter:
    router = APIRouter(dependencies=[api])

    def history() -> list[str]:
        names = settings().get("home_backgrounds")
        return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []

    def show(name: str) -> dict[str, Any]:
        """Show *name*, move it to the front, and drop what falls past ``KEEP``."""
        kept = [name] + [n for n in history() if n != name]
        _forget(kept[KEEP:])
        values = {"home_scene": "custom", "home_background": name, "home_backgrounds": kept[:KEEP]}
        change_settings(values)
        return values

    def known(name: str) -> str:
        if not NAME.match(name) or name not in history():
            raise HTTPException(404, "no such background picture")
        return name

    @router.get("/api/home-backgrounds/{name}")
    def get_background(name: str) -> FileResponse:
        path = _folder() / known(name)
        if not path.exists():
            raise HTTPException(404, "no such background picture")
        # The name is the content, so a fetched picture never changes.
        return FileResponse(path, media_type=MEDIA[path.suffix], headers={"Cache-Control": "private, max-age=31536000, immutable"})

    @router.put("/api/home-backgrounds")
    async def put_background(request: Request) -> dict[str, Any]:
        """Store the picture (the raw request body) and show it."""
        if int(request.headers.get("content-length") or 0) > MAX_BACKGROUND_BYTES:
            raise HTTPException(413, f"background pictures are limited to {MAX_BACKGROUND_BYTES // (1024 * 1024)} MB")
        data = await request.body()
        if len(data) > MAX_BACKGROUND_BYTES:
            raise HTTPException(413, "background picture too large")
        try:
            suffix = suffix_of(data)
        except ToolError:
            raise HTTPException(400, "not a PNG, JPEG, WebP or GIF picture") from None
        name = _name(data, suffix)
        await asyncio.to_thread(_store, data, name)
        return show(name)

    @router.post("/api/home-backgrounds/{name}/show")
    def show_background(name: str) -> dict[str, Any]:
        """Show a picture chosen before; it becomes the one used last."""
        return show(known(name))

    @router.delete("/api/home-backgrounds/{name}")
    def delete_background(name: str) -> dict[str, Any]:
        """Forget a picture; if it was shown, the page falls back to the plain background."""
        known(name)
        _forget([name])
        values: dict[str, Any] = {"home_backgrounds": [n for n in history() if n != name]}
        if settings().get("home_background") == name:
            values["home_background"] = None
        change_settings(values)
        return values

    return router
