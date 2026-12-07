"""The desktop pet: what the running task is doing, which character shows it, and where its art is.

The pet window (desktop.py) is a small page that polls ``GET /api/pet``. The state is folded here
from the same events the UI gets (docs/architecture.md §5), so the page needs no event logic.

Art is not shipped with the program: a pet is a folder with a sprite sheet in the layout Codex pets
use (192x208 cells, eight columns, one row per animation), found in the folder the user picked or in
the default places below. Without one the page animates the app's icon.
"""

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from familiar.config import home_dir

# What the pet shows; the page maps each to a row of the sheet.
IDLE, THINKING, CODING, WAITING, DONE, FAILED = "idle", "thinking", "coding", "waiting", "done", "failed"
SHOW_RESULT_FOR = 12.0  # seconds "done" / "failed" stays up before the pet goes back to idle
MIN_SHOW = 1.5  # thinking and coding alternate in a fraction of a second on a fast model: show each this long

# A Codex pet sheet: 192x208 cells, 8 columns; rows by state with their frame counts and durations (ms).
CELL = (192, 208)
ROWS: dict[str, dict[str, Any]] = {
    IDLE: {"row": 0, "durations": [280, 110, 110, 140, 140, 320]},
    "waving": {"row": 3, "durations": [140, 140, 140, 280]},
    DONE: {"row": 4, "durations": [140, 140, 140, 140, 280]},  # the "jumping" row
    FAILED: {"row": 5, "durations": [140] * 7 + [240]},
    WAITING: {"row": 6, "durations": [150] * 5 + [260]},
    CODING: {"row": 7, "durations": [120] * 5 + [220]},  # "running": active work
    THINKING: {"row": 8, "durations": [150] * 5 + [280]},  # "review"
}

# Which character a model gets: the first family whose pattern matches the model or provider name.
FAMILIES = (
    ("deepseek", re.compile(r"deepseek", re.I)),
    ("qwen", re.compile(r"qwen|qwq|tongyi", re.I)),
    ("claude", re.compile(r"claude|anthropic|opus|sonnet|haiku|fable", re.I)),
    ("gpt", re.compile(r"\bgpt|openai|\bo[134]\b|o[134]-|codex", re.I)),
    ("gemini", re.compile(r"gemini|gemma|google", re.I)),
)
SHEETS = ("spritesheet.png", "spritesheet.webp")  # PNG first: the Windows window reads WebP only through Pillow


def family(*names: str) -> str | None:
    """The character family for a model, from its registry name, its model id or its provider."""
    for name, pattern in FAMILIES:
        if any(pattern.search(n or "") for n in names):
            return name
    return None


class PetTracker:
    """Folds the event stream into what the pet shows. Fed from any thread, read by the page's polls."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._state = IDLE
        self._model = ""
        self._provider = ""
        self._task = ""
        self._tool = ""  # the tool being called, while coding
        self._until = 0.0  # when a finished task's done / failed gives way to idle
        self._waiting: set[str] = set()  # open approval and question ids
        self._shown, self._shown_at = IDLE, 0.0  # what snapshot() last reported, and since when

    def feed(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        with self._lock:
            if kind == "subtask_event":  # a sub-agent working is the task working; its finish is not the task's
                inner = event.get("event") or {}
                if inner.get("type") in ("reasoning_delta", "content_delta", "step_start", "tool_call", "tool_output"):
                    self._activity(inner)
                return
            if kind == "task_started":
                self._state, self._task, self._until = THINKING, str(event.get("task") or "")[:200], 0.0
                self._waiting.clear()
                if (event.get("request") or {}).get("model"):  # the model picked in the UI: known before task_start
                    self._model, self._provider = str(event["request"]["model"]), ""
            elif kind in ("task_start", "model_switch"):
                self._model, self._provider = str(event.get("model") or ""), str(event.get("provider") or "")
            elif kind in ("approval_request", "question_request"):
                self._waiting.add(str(event.get("id")))
                self._state = WAITING
            elif kind in ("approval_resolved", "question_resolved"):
                self._waiting.discard(str(event.get("id")))
                if not self._waiting and self._state == WAITING:
                    self._state = THINKING
            elif kind == "task_finished":  # once per task (a review round's own finish is not the end)
                self._waiting.clear()
                if event.get("reason") == "stopped":  # the user stopped it: nothing to announce
                    self._state = IDLE
                    return
                self._state = DONE if event.get("success") else FAILED
                self._until = self._clock() + SHOW_RESULT_FOR
            else:
                self._activity(event)

    def _activity(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if self._state in (DONE, FAILED, IDLE) or self._waiting:
            return  # a late streamed event does not reopen a finished task
        if kind in ("reasoning_delta", "content_delta", "step_start", "handoff_start"):
            self._state = THINKING
        elif kind == "tool_call":
            self._state, self._tool = CODING, str(event.get("name") or "")
        elif kind == "tool_output":
            self._state = CODING

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            if self._state in (DONE, FAILED) and now >= self._until:
                self._state = IDLE
            state = self._state
            busy = (THINKING, CODING)
            if state in busy and self._shown in busy and state != self._shown and now - self._shown_at < MIN_SHOW:
                state = self._shown  # let the last one finish its moment
            elif state != self._shown:
                self._shown, self._shown_at = state, now
            return {"state": state, "model": self._model, "provider": self._provider, "task": self._task,
                    "tool": self._tool if state == CODING else "", "family": family(self._model, self._provider)}


def default_dirs() -> list[Path]:
    """Where pets are looked for when the user picked no folder, the first of a name winning: the program's
    data folder, the checkout's private/pets (art whose license keeps it out of the published source), then
    the pets that come with the repository (assets/pets; absent when the package is installed some other way)."""
    dirs = [home_dir() / "pets"]
    checkout = Path(__file__).resolve().parents[3]
    if (checkout / "pyproject.toml").is_file():
        dirs += [checkout / "private" / "pets", checkout / "assets" / "pets"]
    return dirs


def find_pets(folder: str | None) -> list[dict[str, Any]]:
    """The pets in *folder* (or the default places): every subfolder with a sprite sheet.

    ``pet.json`` is optional: ``family`` (deepseek / qwen / claude / gpt / gemini) says which models the pet is
    for, ``name`` its label; without it the folder name is both. ``rows`` may override a state's row
    and durations for a sheet laid out differently.
    """
    roots = [Path(folder).expanduser()] if folder else default_dirs()
    found: dict[str, dict[str, Any]] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for sub in sorted(p for p in root.iterdir() if p.is_dir()):
            sheet = next((sub / name for name in SHEETS if (sub / name).is_file()), None)
            if sheet is None or sub.name in found:
                continue
            meta: dict[str, Any] = {}
            if (sub / "pet.json").is_file():
                try:
                    meta = json.loads((sub / "pet.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    meta = {}
            rows = {**ROWS, **{k: v for k, v in (meta.get("rows") or {}).items() if k in ROWS}}
            found[sub.name] = {"id": sub.name, "name": str(meta.get("name") or meta.get("displayName") or sub.name),
                               "family": str(meta.get("family") or family(sub.name) or ""),
                               "sheet": sheet, "cell": list(CELL), "rows": rows}
    return list(found.values())


def choose(pets: list[dict[str, Any]], model_family: str | None, fallback: str | None) -> dict[str, Any] | None:
    """The pet for this model's family; otherwise the one the user set as default, otherwise the first."""
    for pet in pets:
        if model_family and pet["family"] == model_family:
            return pet
    for pet in pets:
        if pet["id"] == fallback:
            return pet
    return pets[0] if pets else None


def current(store: Any, tracker: PetTracker) -> tuple[bool, dict[str, Any], dict[str, Any] | None]:
    """Whether the pet is on, what it shows, and which pet shows it (for the page and the native window)."""
    settings = store.settings()
    now = tracker.snapshot()
    pet = choose(find_pets(settings.get("pet_dir") or None), now["family"], settings.get("pet_default"))
    return settings.get("pet_enabled", True) is not False, now, pet


def pet_view(pet: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the page needs to animate *pet*; the sheet is fetched by URL (with ``mtime`` against caching)."""
    if pet is None:
        return None
    sheet: Path = pet["sheet"]
    return {"id": pet["id"], "name": pet["name"], "family": pet["family"], "cell": pet["cell"], "rows": pet["rows"],
            "sheet": f"/api/pet/sheet/{pet['id']}?v={int(sheet.stat().st_mtime)}"}


def make_pet_router(auth: Any, store: Any, tracker: PetTracker) -> APIRouter:
    """``/api/pet`` (what the pet window shows), ``/api/pets`` (the settings page) and the sheets.

    Settings (the ``settings`` table): ``pet_enabled`` (default on), ``pet_dir`` (a folder of pets the
    user picked), ``pet_default`` (the pet for models of no known family).
    """
    router = APIRouter(prefix="/api", dependencies=[auth])

    def pets() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        settings = store.settings()
        return settings, find_pets(settings.get("pet_dir") or None)

    @router.get("/pet")
    def now() -> dict[str, Any]:
        enabled, state, pet = current(store, tracker)
        return {**state, "enabled": enabled, "pet": pet_view(pet)}

    @router.get("/pets")
    def listing() -> dict[str, Any]:
        settings, found = pets()
        folders = [settings["pet_dir"]] if settings.get("pet_dir") else [str(d) for d in default_dirs()]
        return {"enabled": settings.get("pet_enabled", True) is not False, "folder": settings.get("pet_dir") or "",
                "searched": folders, "default": settings.get("pet_default") or "",
                "pets": [pet_view(p) for p in found]}

    @router.get("/pet/sheet/{pet_id}")
    def sheet(pet_id: str) -> FileResponse:
        for pet in pets()[1]:
            if pet["id"] == pet_id:
                return FileResponse(pet["sheet"])
        raise HTTPException(404, "no such pet")

    return router
