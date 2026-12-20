"""The local HTTP + WebSocket server behind the desktop window and the browser UI.

Bound to 127.0.0.1 by default. Every API call and the WebSocket need the
random token printed at start-up (the page receives it in the URL fragment,
which browsers never send to servers). This matters because the server can
run shell commands through the agent.
"""

import asyncio
import logging
import os
import secrets
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, fields
from pathlib import Path
from threading import Lock, Thread
from typing import Any
from familiar.agent.writing import chapter_sessions_setting
from familiar.agent.review import step_review_setting

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from familiar import __version__, skillsync
from familiar.agent.rules import feature
from familiar.attachments import MAX_ATTACHMENT_BYTES, AttachmentStore, unplace
from familiar.config import chat_dir, home_dir, is_chat, save_secret, scratch_dir
from familiar.models.auto import loaded_model
from familiar.models.discovery import loaded_models
from familiar.models.registry import Registry, RegistryError, effort_levels, select_effort
from familiar.monitor import monitor
from familiar.server.files_api import make_files_router
from familiar.server.hub import Hub
from familiar import processes, tailnet
from familiar.memory import (
    MAX_ITEM_CHARS, MEMORY_TYPES, add_memory, change_memory, clean_proposals, memory_path,
    memory_entries, read_memory, read_user_memory, remember, types_enabled, user_memory_path,
    needs_keep, undo_replacement,
)
from familiar.models.sync import sync_local_models
from familiar.remote import Remotes
from familiar.server.models_api import make_router
from familiar.server.devices import HEADERS as DEVICE_HEADERS
from familiar.server.devices import DeviceError, Devices
from familiar.server.peer import PeerListener
from familiar.server.pet import PetTracker, make_pet_router
from familiar.server.remote_api import make_remote_router
from familiar.server.background_api import adopt_legacy_picture, make_background_router
from familiar.server.reveal_api import label as reveal_label, local_ui, make_reveal_router
from familiar.skills import load_skills, project_skills_dir, user_skills_dir
from familiar.server.runner import Busy, RunRequest, TaskRunner, status_payload
from familiar.store import ChatRecord, Store
from familiar.fsutil import remove_tree, tree_size
from familiar.tools.base import ToolError
from familiar.tools.comfyui import load_presets
from familiar.tools import images as image_service
from familiar.tools.search import list_files
from familiar.tools.web import DEEPSEEK_KEY_ENV, SearchProvider, WebSettings, describe_settings, search_chain
from familiar.worktree import ChatWorktree, git
from familiar.worktree import cleanup, direct
from familiar.worktree import manager as wm
from familiar.worktree.direct import DEFAULT_GITIGNORE, init_repository
from familiar.worktree.commit_message import fallback_subject, merge_message_for

STATIC_DIR = Path(__file__).parent / "static"
MAX_DIFF_CHARS = 400_000
MAX_DIR_ENTRIES = 500
MAX_SETTINGS = 50
logger = logging.getLogger(__name__)
MAX_PROJECTS = 50  # folders in the side bar's project tree
NOT_BUILT = """<!doctype html><title>Familiar</title><body style="font-family:system-ui;padding:2em">
<h2>The Familiar UI has not been built</h2><p>Run <code>npm install && npm run build</code> in
<code>frontend/</code>, then restart <code>fam ui</code>.</p></body>"""


def _loaded_ids(registry: Registry) -> set[str]:
    """Model ids a local server currently holds in memory (LM Studio reports it).

    It matters on a single-GPU server: choosing a model that is not loaded makes
    the server load it, which evicts the one that is loaded.
    """
    loaded: set[str] = set()
    for provider in registry.providers.values():
        if not provider.is_local():
            continue
        try:
            loaded |= {m.id for m in loaded_models(provider, timeout=2.0)}
        except (ConnectionError, OSError):
            pass  # the server is off; the UI just shows no "loaded" mark
    return loaded


def _auto_model(registry: Registry) -> str | None:
    """What the ``auto`` role target resolves to right now, if it can be resolved."""
    try:
        return loaded_model(registry).name
    except (RegistryError, ConnectionError, OSError):
        return None


def _registry_payload() -> dict[str, Any]:
    try:
        registry = Registry.load()
    except RegistryError as e:
        return {"error": str(e), "providers": [], "models": [], "roles": {}}
    sync_local_models(registry)  # models come and go in LM Studio; the list follows the server
    loaded = _loaded_ids(registry)
    return {
        "providers": [{"name": p.name, "base_url": p.base_url, "max_concurrency": p.max_concurrency,
                       "local": p.is_local()} for p in registry.providers.values()],
        "models": [{"name": m.name, "provider": m.provider, "context_length": m.context_length,
                    "thinking": m.thinking, "effort_levels": effort_levels(m), "default_effort": select_effort(m),
                    "notes": m.notes, "display_name": m.display_name, "vision": m.vision, "switchable": m.switchable,
                    "local": registry.providers[m.provider].is_local(), "loaded": m.model_id in loaded}
                   for m in registry.models.values()],
        "roles": {name: asdict(role) for name, role in registry.roles.items()},
        "auto_model": _auto_model(registry),
    }


def _dir_listing(path: str, store: Store) -> dict[str, Any]:
    if not path:
        places = [str(Path.home())]
        if hasattr(os, "listdrives"):
            places += os.listdrives()
        return {"path": "", "parent": None, "entries": [{"name": p, "path": p, "repo": False} for p in places],
                "recent": _recent_folders(store)}
    directory = Path(path).expanduser().resolve()
    if not directory.is_dir():
        raise HTTPException(404, f"{directory} is not a directory")
    entries = []
    try:
        children = sorted((c for c in directory.iterdir() if c.is_dir() and not c.name.startswith(".")),
                          key=lambda c: c.name.lower())
    except PermissionError:
        children = []
    for child in children[:MAX_DIR_ENTRIES]:
        entries.append({"name": child.name, "path": str(child), "repo": (child / ".git").exists()})
    parent = str(directory.parent) if directory.parent != directory else ""
    return {"path": str(directory), "parent": parent, "entries": entries, "repo": (directory / ".git").exists()}


def _recent_folders(store: Store) -> list[str]:
    """Recently used folders that still exist; the scratch folder has its own button, Chat its own view."""
    own = {str(scratch_dir().resolve()), str(chat_dir().resolve())}
    return [p for p in store.recent_folders() if p not in own and Path(p).is_dir()]


def _own_placements(store: Store, chat: ChatRecord) -> set[str]:
    """The attachment copies *chat* put in its folder that no other chat of the folder uses.

    Read before the chat's events are deleted. They matter where the chat worked in the folder itself (not a
    git repository, or the scratch folder); a chat on a branch had them in its worktree, which goes with it.
    """
    mine = store.placed_attachments(chat.id)
    for other in store.list_chats(chat.work_dir, limit=-1):
        if mine and other.id != chat.id:
            mine -= store.placed_attachments(other.id)
    return mine


def _chat_worktree(store: Store, chat_id: str) -> ChatWorktree | None:
    chat = store.chat(chat_id)
    if chat is None:
        raise HTTPException(404, f"no chat {chat_id}")
    repo = git.repo_root(Path(chat.work_dir))
    return wm.load(repo, chat_id) if repo is not None else None


def _from_device(fetch: Any) -> Any:
    """Run a fetch from another device, turning its failures into answers the page can show."""
    try:
        return fetch()
    except DeviceError as e:
        raise HTTPException(502, str(e)) from None
    except tailnet.TailscaleError as e:
        raise HTTPException(503, str(e)) from None


def project_tree(store: Store, runner: TaskRunner) -> dict[str, Any]:
    """Every recent folder with its chats, for the side bar's project tree.

    A project's place is set by its chats' activity (the newest task), so selecting a chat in
    another project does not move it; a project without chats sits where opening it put it.
    Chats of a folder that is gone are left to the clean-up dialog. Shown to the owner's other
    devices too (server/peer.py).
    """
    scratch, chat_home = str(scratch_dir().resolve()), str(chat_dir().resolve())
    # Which chats have a task running now: in this server ("here"), or in another Familiar on this
    # machine, e.g. a terminal's `fam run` ("elsewhere"). A task a crash left unfinished is neither.
    here = runner.running_chat()
    running = {chat_id: "here" if chat_id == here else "elsewhere"
               for _, chat_id, owner in store.unfinished() if chat_id == here or processes.owner_alive(owner)}
    by_folder: dict[str, list[dict[str, Any]]] = {}
    for chat in sorted(store.list_chats(limit=-1), key=lambda c: c.updated, reverse=True):
        by_folder.setdefault(chat.work_dir, []).append({**asdict(chat), "running": running.get(chat.id, "")})
    folders = [(path, last) for path, last in store.folder_activity(limit=MAX_PROJECTS)
               if path not in (scratch, chat_home) and Path(path).is_dir()]
    listed = [{"path": path, "chats": by_folder.get(path, []),
               "activity": by_folder[path][0]["updated"] if path in by_folder else last}
              for path, last in folders]
    listed.sort(key=lambda p: p["activity"], reverse=True)
    return {"projects": listed, "scratch": {"path": scratch, "chats": by_folder.get(scratch, [])},
            "chat": {"path": chat_home, "chats": by_folder.get(chat_home, [])}}


def create_app(token: str | None = None, store: Store | None = None, static_dir: Path | None = STATIC_DIR,
               attachments: AttachmentStore | None = None, remotes: Remotes | None = None,
               desktop: bool = False) -> FastAPI:
    """Build the app. ``app.state.token`` holds the access token.

    Args:
        desktop: This server belongs to the desktop window on the same computer, so the page may use
            the window's native dialogs. Another machine's UI can be shown in that window too (the
            machine switcher), and its folders are not on this computer: its server says ``False``.
    """
    token = token or secrets.token_urlsafe(24)
    hub = Hub()
    store = store or Store()
    processes.close_abandoned(store)  # what a crashed Familiar left "running" (H33)
    attachments = attachments or AttachmentStore()
    pet = PetTracker()
    image_settings_lock = Lock()

    def publish(event: dict[str, Any], remember: bool = True) -> None:
        pet.feed(event)  # the desktop pet follows the task too (server/pet.py)
        hub.publish(event, remember)

    runner = TaskRunner(store, publish, attachments=attachments)
    # ssh status and prompts go to the page but never into the backlog of the running task.
    remotes = remotes or Remotes(lambda event: hub.publish(event, remember=False))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        hub.bind(asyncio.get_running_loop())
        peers.start_watching()  # the tailnet listener follows the setting (off unless the user turned it on)
        await asyncio.to_thread(peers.reconcile)
        keeping = asyncio.create_task(keep_idle_worktrees())
        yield
        keeping.cancel()
        await asyncio.to_thread(peers.close)
        runner.stop()
        await asyncio.to_thread(remotes.close_all)  # no ssh process outlives the app

    def chat_busy(chat_id: str) -> bool:
        return chat_id in cleanup.running_chats(store, runner.running_chat())

    def run_auto_keep() -> dict[str, Any]:
        """Keep the worktrees idle past the setting (H29) and tell the open pages which; remembered for later ones."""
        items = cleanup.auto_keep(store, chat_busy)
        if items:
            app.state.auto_kept = {"at": time.time(), "items": items}
            hub.publish({"type": "worktrees_kept", **app.state.auto_kept}, remember=False)
            for item in items:
                logging.getLogger(__name__).info("auto-keep %s (%s): %s", item["branch"], item["title"], item["status"])
            for repo in {item["repo"] for item in items if item["status"] == "kept"}:
                hub.publish({"type": "repo", "work_dir": repo, **status_payload(repo)}, remember=False)
        return {"items": items}

    async def keep_idle_worktrees() -> None:
        """At start and once a day: an idle chat does not hold a whole checkout for ever."""
        while True:
            try:
                await asyncio.to_thread(run_auto_keep)
            except Exception:  # noqa: BLE001 - one failed pass must not end the daily check
                logging.getLogger(__name__).exception("keeping idle worktrees failed")
            await asyncio.sleep(cleanup.DAY)

    app = FastAPI(title="Familiar", version=__version__, lifespan=lifespan)
    app.state.auto_kept = {"at": 0.0, "items": []}
    app.state.token, app.state.hub, app.state.runner, app.state.store = token, hub, runner, store
    app.state.remotes, app.state.pet = remotes, pet
    app.state.local_token = secrets.token_urlsafe(24)
    desktop_state = {"native_dialogs": desktop, "window_close_settings": desktop and sys.platform == "win32"}
    # Called with the keys just changed: the desktop app follows "pet_enabled" (desktop.py).
    app.state.settings_listeners = []

    def change_settings(values: dict[str, Any]) -> None:
        """Store *values* and tell every open page (a switch flipped in one window or the tray shows in all)."""
        store.save_settings(values)
        hub.publish({"type": "settings", "values": values}, remember=False)
        for listener in list(app.state.settings_listeners):
            try:
                listener(values)
            except Exception:  # a listener's trouble is not the page's
                logger.exception("settings listener")

    app.state.change_settings = change_settings
    peers = PeerListener(store, runner, hub, lambda: project_tree(store, runner))
    devices = Devices()
    app.state.peers = peers

    @app.exception_handler(git.GitError)
    def git_failed(_: Request, error: git.GitError) -> JSONResponse:
        """Show what git refused instead of an opaque 500 (branch actions are all git)."""
        return JSONResponse({"detail": str(error)}, status_code=409)

    def authorize(request: Request) -> None:
        header = request.headers.get("authorization", "")
        supplied = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else request.query_params.get("token", "")
        if not secrets.compare_digest(supplied, token):
            raise HTTPException(401, "missing or wrong token")

    api = Depends(authorize)
    app.include_router(make_router(api))
    app.include_router(make_remote_router(api, remotes))
    app.include_router(make_files_router(api, store))
    app.include_router(make_pet_router(api, store, pet))
    app.include_router(make_reveal_router(api, store, attachments, app.state.local_token))
    if legacy := adopt_legacy_picture(store.settings()):
        store.save_settings(legacy)
    app.include_router(make_background_router(api, store.settings, change_settings))

    @app.post("/api/attachments", dependencies=[api])
    async def upload(request: Request, name: str = Query(..., max_length=255)) -> dict[str, Any]:
        """Store an uploaded file (the raw request body) and return its metadata."""
        if int(request.headers.get("content-length") or 0) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(413, f"attachments are limited to {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
        data = await request.body()
        mime = request.headers.get("content-type", "").split(";")[0].strip()
        try:
            stored = await asyncio.to_thread(attachments.add, data, name, "" if mime == "application/octet-stream" else mime)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return stored.to_dict()

    @app.get("/api/attachments/{attachment_id}", dependencies=[api])
    def attachment(attachment_id: str) -> FileResponse:
        try:
            stored = attachments.get(attachment_id)
        except KeyError:
            raise HTTPException(404, "no such attachment") from None
        return FileResponse(attachments.content_path(stored), media_type=stored.mime, filename=stored.name,
                            content_disposition_type="inline")

    @app.get("/api/scratch", dependencies=[api])
    def scratch() -> dict[str, str]:
        """The folder for chats with no project (created on demand)."""
        return {"path": str(scratch_dir())}

    @app.get("/api/files", dependencies=[api])
    def files(work_dir: str = Query(...), limit: int = 4000) -> dict[str, Any]:
        """Files in the folder for @-mentions (same listing the agent's tools see)."""
        root = Path(work_dir).expanduser().resolve()
        if not root.is_dir():
            raise HTTPException(404, f"{root} is not a directory")
        found = [p.relative_to(root).as_posix() for p in list_files(root)[:limit]]
        return {"files": found, "truncated": len(found) >= limit}

    @app.get("/api/state", dependencies=[api])
    def state(request: Request) -> dict[str, Any]:
        return {**runner.state(), **desktop_state, "version": __version__,
                "reveal": local_ui(request, app.state.local_token), "reveal_label": reveal_label()}

    @app.get("/api/models", dependencies=[api])
    def models() -> dict[str, Any]:
        return _registry_payload()

    @app.get("/api/repo", dependencies=[api])
    def repo(work_dir: str = Query(...)) -> dict[str, Any]:
        return status_payload(work_dir)  # its branches too: one git process lists them and the current one

    def _init_target(work_dir: str) -> Path:
        root = Path(work_dir).expanduser().resolve()
        if not root.is_dir():
            raise HTTPException(404, f"{root} is not a directory")
        if root.is_relative_to(home_dir().resolve()):  # scratch, Chat and the rest of Familiar's own data
            raise HTTPException(400, "Familiar's own folders are never git repositories")
        if git.repo_root(root) is not None:
            raise HTTPException(409, f"{root} is already in a git repository")
        return root

    @app.get("/api/git/init", dependencies=[api])
    def git_init_preview(work_dir: str = Query(...)) -> dict[str, Any]:
        """What Initialize Git would write: the suggested .gitignore, or the folder's own when it has one."""
        root = _init_target(work_dir)
        ignore = root / ".gitignore"
        existing = ignore.read_text(encoding="utf-8", errors="replace") if ignore.is_file() else None
        return {"gitignore": DEFAULT_GITIGNORE, "existing": existing}

    @app.post("/api/git/init", dependencies=[api])
    def git_init(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Make the folder a repository whose tasks are committed in place (worktree/direct.py)."""
        root = _init_target(str(body.get("work_dir") or ""))
        running = runner.state()
        if running.get("busy") and Path(running.get("work_dir") or "").expanduser().resolve() == root:
            raise HTTPException(409, "a task is running in this folder; initialize once it has finished")
        gitignore = body.get("gitignore")
        try:
            commit = init_repository(root, gitignore if isinstance(gitignore, str) else DEFAULT_GITIGNORE)
        except (ValueError, git.GitError) as e:
            raise HTTPException(400, str(e)) from e
        payload = status_payload(root)
        hub.publish({"type": "repo", "work_dir": str(root), **payload}, remember=False)
        return {"commit": commit, **payload}

    @app.put("/api/git/location", dependencies=[api])
    def git_location(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Remember where new sessions in this repository work (H30): branch, commit (on the checked-out branch,
        one commit per task) or folder (on the checked-out branch, nothing committed).

        Sessions that already have a task keep their place; a task that is running keeps how it started.
        """
        where = str(body.get("location") or "")
        folder = Path(str(body.get("work_dir") or "")).expanduser()
        repo = git.repo_root(folder.resolve()) if folder.is_dir() else None
        if repo is None or folder.resolve().is_relative_to(home_dir().resolve()):  # scratch, Chat: never repositories
            raise HTTPException(400, f"{folder} is not in a git repository")
        try:
            direct.set_location(repo, where)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        payload = status_payload(repo)
        hub.publish({"type": "repo", "work_dir": str(repo), **payload}, remember=False)
        return payload

    @app.get("/api/skills", dependencies=[api])
    def skills(work_dir: str = Query(...)) -> dict[str, Any]:
        """What the model can open for this folder. Read-only: skills are files the user manages."""
        found = load_skills(Path(work_dir).expanduser())
        return {
            "skills": [{"name": s.name, "description": s.description, "source": s.source,
                        "folder": str(s.folder)} for s in found],
            "user_dir": str(user_skills_dir()),
            "project_dir": str(project_skills_dir(Path(work_dir).expanduser())),
        }

    @app.get("/api/monitor", dependencies=[api])
    def monitor_view(work_dir: str = "", period: str = "7d", scope: str = "project") -> dict[str, Any]:
        """Per-model speed, cache and draft numbers for a project, and cloud spending (monitor.py)."""
        try:
            registry = Registry.load()
            local = {n for n, m in registry.models.items() if m.provider in registry.providers
                     and registry.providers[m.provider].is_local()}
        except RegistryError:
            local = set()
        return monitor(store, work_dir, local, period=period, scope=scope)

    @app.get("/api/processes", dependencies=[api])
    def list_processes(chat_id: str = "", folder: str = "") -> dict[str, Any]:
        """What Familiar's tasks started that still runs (processes.py), with each chat's title."""
        found = processes.running(chat_id=chat_id, folder=folder)
        titles: dict[str, str] = {}
        for item in found:
            if item.chat_id and item.chat_id not in titles:
                record = store.chat(item.chat_id)
                titles[item.chat_id] = record.title if record else ""
        now = time.time()
        return {"processes": [{**p.to_dict(), "chat_title": titles.get(p.chat_id, ""),
                               "uptime": max(0.0, now - p.started) if p.started else 0.0} for p in found]}

    @app.post("/api/processes/stop", dependencies=[api])
    def stop_processes(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Stop processes by pid, or every one of a task, chat or folder (``all: true`` for everything).

        Only processes a task started (they carry its labels) are stopped, whatever pids are sent.
        """
        pids = body.get("pids")
        if isinstance(pids, list) and pids:
            if not all(isinstance(p, int) for p in pids):
                raise HTTPException(400, "pids must be numbers")
            stopped = processes.stop(pids)
        else:
            task_id, chat_id, folder = (str(body.get(k) or "") for k in ("task_id", "chat_id", "folder"))
            if not (task_id or chat_id or folder or body.get("all") is True):
                raise HTTPException(400, "say which: pids, task_id, chat_id, folder, or all: true")
            stopped = processes.stop_matching(task_id, chat_id, folder)
        return {"stopped": stopped}

    def memory_folder(chat_id: str) -> Path:
        """The folder a chat works in: its memory lives there, not in the chat's worktree."""
        record = store.chat(chat_id)
        if record is None or not Path(record.work_dir).is_dir():
            raise HTTPException(404, "no such chat, or its folder is gone")
        return Path(record.work_dir)

    @app.get("/api/memory", dependencies=[api])
    def project_memory(chat_id: str = Query(...)) -> dict[str, Any]:
        """The facts kept for a chat's folder (``.familiar/memory.md``), so a proposal card knows what is saved."""
        root = memory_folder(chat_id)
        items = [] if is_chat(root) else read_memory(root)
        if not types_enabled() and not is_chat(root):
            return {"facts": items, "path": str(memory_path(root))}
        return {"facts": [item["text"] for item in items], "items": items,
                "user_items": read_user_memory(), "path": str(memory_path(root)),
                "user_memory_enabled": feature("user-memory"), "chat": is_chat(root)}

    @app.post("/api/memory", dependencies=[api])
    def keep_memory(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Keep the facts the user accepted from a task's proposal, in the folder of that task's chat."""
        root = memory_folder(str(body.get("chat_id") or ""))
        items = body.get("facts")
        if not types_enabled():
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                raise HTTPException(400, "facts must be a list of strings")
            added = add_memory(root, items)
            return {"added": added, "facts": read_memory(root), "path": str(memory_path(root))}
        if not isinstance(items, list) or not all(isinstance(i, str) or
                isinstance(i, dict) and isinstance(i.get("text"), str) for i in items):
            raise HTTPException(400, "facts must be a list of strings")
        notices = []
        items = clean_proposals(items, root, report=notices.append)
        if notices:
            raise HTTPException(409, "original memory is no longer in the file")
        if any(not needs_keep(item) for item in items):
            raise HTTPException(400, "only facts and pointers need Keep")
        task_id = body.get("task_id")
        if task_id is not None and not any(task.id == task_id for task in store.tasks(body["chat_id"])):
            raise HTTPException(404, "no such task in this chat")
        try:
            added = add_memory(root, items)
        except ValueError as error:  # a check whose project hooks file cannot take it (H22)
            raise HTTPException(400, str(error)) from None
        if task_id is not None and added:
            store.record_event(task_id, {"type": "memory_kept", "items": added})
        return {**project_memory(str(body["chat_id"])), "added": [item["text"] for item in added]}

    def direct_memory(body: dict[str, Any]):
        """Validate a web edit's item; internal memory functions receive only normalized items."""
        root = memory_folder(str(body.get("chat_id") or ""))
        item = body.get("item")
        if (not isinstance(item, dict) or item.get("type") not in MEMORY_TYPES
                or item.get("scope") not in ("project", "all")
                or not isinstance(item.get("text"), str) or not item["text"].strip()
                or item["type"] == "user" and item["scope"] != "all"
                or item["type"] in ("fact", "pointer") and item["scope"] != "project"
                or is_chat(root) and (item["scope"] != "all" or item["type"] not in ("preference", "user"))):
            raise HTTPException(400, "item must have a valid memory type, text and scope")
        return root, {"type": item["type"], "text": item["text"], "scope": item["scope"]}

    @app.delete("/api/memory", dependencies=[api])
    def undo_memory(body: dict[str, Any] = Body(...)) -> dict[str, bool]:
        if "memory_index" in body:
            root = memory_folder(str(body.get("chat_id") or ""))
            task_id = body.get("task_id")
            if not any(task.id == task_id for task in store.tasks(body["chat_id"])):
                raise HTTPException(404, "no such task in this chat")
            events = store.events(task_id)
            saved = [item for event in events if event["type"] == "remembered" for item in event["items"]]
            index = body["memory_index"]
            if type(index) is not int or not 0 <= index < len(saved):
                raise HTTPException(400, "invalid remembered item index")
            if any(event["type"] == "memory_undone" and event["index"] == index for event in events):
                return {"changed": False}
            source = saved[index]
            if source.get("action") == "remove":
                current = source
            else:
                _, current = direct_memory(body)
            changed = undo_replacement(root, source, current) if "replaces" in source else change_memory(root, current, None)
            if changed:
                store.record_event(task_id, {"type": "memory_undone", "index": index})
            return {"changed": changed}
        root, item = direct_memory(body)
        if item["type"] not in ("preference", "user"):
            raise HTTPException(400, "only preferences and user memories can be undone")
        return {"changed": change_memory(root, item, None)}

    @app.put("/api/memory", dependencies=[api])
    def edit_memory(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        root, item = direct_memory(body)
        task_id = str(body.get("task_id") or "")
        if not any(task.id == task_id for task in store.tasks(body["chat_id"])):
            raise HTTPException(404, "no such task in this chat")
        text = body.get("text")
        if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_ITEM_CHARS:
            raise HTTPException(400, f"text must be 1 to {MAX_ITEM_CHARS} characters")
        text = " ".join(text.split())
        scope, local_only = body.get("scope"), body.get("local_only")
        if "scope" in body and (scope not in ("project", "all") or item["type"] != "preference" or is_chat(root)):
            raise HTTPException(400, "only project preferences can change scope")
        if "local_only" in body and not isinstance(local_only, bool):
            raise HTTPException(400, "local_only must be a boolean")
        if not feature("user-memory"):
            scope, local_only = None, None
        target_scope = scope if scope is not None else item["scope"]
        items = read_user_memory() if target_scope == "all" else read_memory(root)
        def norm(value: str) -> str:
            return " ".join(value.lower().split())

        if (norm(text) != norm(item["text"]) or target_scope != item["scope"]) and any(norm(saved["text"]) == norm(text) for saved in items):
            raise HTTPException(409, "that text is already in the memory file")
        changed = change_memory(root, item, text, scope=scope, local_only=local_only)
        updated = {**item, "text": text}
        if scope is not None:
            updated["scope"] = scope
        if local_only is not None:
            updated["local_only"] = local_only
        if changed:
            saved = read_user_memory() if target_scope == "all" else read_memory(root)
            updated = next(entry for entry in saved if entry["type"] == item["type"] and entry["text"] == text)
            # Keep the original event: replay the user's edit after it on refresh.
            store.record_event(task_id, {"type": "memory_edited", "item": item, "text": text,
                                        **({"scope": scope} if scope is not None else {}),
                                        **({"local_only": local_only} if local_only is not None else {})})
        return {"changed": changed, "item": updated}

    def memories_folder(folder: str = Query("")) -> Path | None:
        """The Settings boundary: only explicitly opened projects can select a memory file."""
        if "\0" in folder:
            raise HTTPException(404, "no such opened project")
        root = Path(folder).resolve() if folder else None
        if root is not None and (str(root) not in store.opened_folders() or is_chat(root)):
            raise HTTPException(404, "no such opened project")
        return root

    def memories_enabled() -> None:
        if not types_enabled():
            raise HTTPException(400, "memory types are disabled")

    def memories_item(body: dict[str, Any], root: Path | None) -> dict:
        item = body.get("item")
        if (not isinstance(item, dict) or item.get("type") not in MEMORY_TYPES
                or item.get("scope") not in ("all", "project")
                or item["scope"] == "project" and root is None
                or item["scope"] == "all" and item["type"] not in ("user", "preference")
                or item["type"] == "user" and item["scope"] != "all"
                or not isinstance(item.get("text"), str) or not item["text"].strip()):
            raise HTTPException(400, "item must have a valid memory type, text and scope")
        return {key: item[key] for key in ("type", "text", "scope")}

    def memories_text(value: Any) -> str:
        if not isinstance(value, str) or not 0 < len(value.strip()) <= MAX_ITEM_CHARS:
            raise HTTPException(400, f"text must be 1 to {MAX_ITEM_CHARS} characters")
        return " ".join(value.split())

    @app.get("/api/memories", dependencies=[api])
    def memories(root: Path | None = Depends(memories_folder)) -> dict[str, Any]:
        if not types_enabled():
            return {"enabled": False, "files": [], "max_item_chars": MAX_ITEM_CHARS}
        def file_view(path: Path, name: str, scope: str, items: list[dict]) -> dict:
            return {"path": str(path), "name": name, "scope": scope, "exists": path.exists(), "items": items}
        files = [file_view(user_memory_path(), "", "all", memory_entries())]
        if root is not None:
            files.append(file_view(memory_path(root), root.name, "project", memory_entries(root)))
        return {"enabled": True, "files": files, "max_item_chars": MAX_ITEM_CHARS}

    @app.post("/api/memories", dependencies=[api])
    def add_entry(body: dict[str, Any] = Body(...), root: Path | None = Depends(memories_folder)) -> dict:
        memories_enabled()
        item = memories_item(body, root)
        item["text"] = memories_text(item["text"])
        return {"added": bool(remember(root if root is not None else home_dir(), [item]))}

    @app.put("/api/memories", dependencies=[api])
    def edit_entry(body: dict[str, Any] = Body(...), root: Path | None = Depends(memories_folder)) -> dict:
        memories_enabled()
        item = memories_item(body, root)
        text = memories_text(body.get("text"))
        scope, local_only = body.get("scope"), body.get("local_only")
        if "scope" in body and (item["type"] != "preference" or root is None or scope not in ("all", "project")):
            raise HTTPException(400, "only preferences with an open project can change scope")
        if "local_only" in body and not isinstance(local_only, bool):
            raise HTTPException(400, "local_only must be a boolean")
        target = scope if scope is not None else item["scope"]
        saved = read_user_memory() if target == "all" else read_memory(root)
        norm = lambda value: " ".join(value.lower().split())
        if (target != item["scope"] or norm(text) != norm(item["text"])) and any(norm(s["text"]) == norm(text) for s in saved):
            raise HTTPException(409, "that text is already in the memory file")
        return {"changed": change_memory(root, item, text, scope=scope, local_only=local_only)}

    @app.delete("/api/memories", dependencies=[api])
    def delete_entry(body: dict[str, Any] = Body(...), root: Path | None = Depends(memories_folder)) -> dict:
        memories_enabled()
        return {"changed": change_memory(root, memories_item(body, root), None)}

    @app.put("/api/skills/synced", dependencies=[api])
    async def receive_skills(request: Request, origin: str = Query(..., max_length=64)) -> dict[str, Any]:
        """The user skills of the computer whose app is logged in to this machine (see ``skillsync``)."""
        if int(request.headers.get("content-length") or 0) > skillsync.MAX_BYTES:
            raise HTTPException(413, "too large")
        data = await request.body()
        try:
            count = await asyncio.to_thread(skillsync.unpack, data, origin)
        except skillsync.SyncError as e:
            raise HTTPException(400, str(e)) from None
        return {"skills": count}

    @app.get("/api/web", dependencies=[api])
    def web_settings() -> dict[str, Any]:
        return describe_settings(WebSettings.load())

    @app.put("/api/web", dependencies=[api])
    def put_web_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Change the web tools' settings; API keys go to secrets.env and are never sent back."""
        current = WebSettings.load()
        default_results = (body["default_results"] if "default_results" in body and body["default_results"] is not None
                           else current.default_results)
        fallback_min = (body["fallback_min_results"]
                        if "fallback_min_results" in body and body["fallback_min_results"] is not None
                        else current.fallback_min_results)
        allow_hosts = (body["allow_hosts"]
                       if "allow_hosts" in body and body["allow_hosts"] is not None
                       else current.allow_hosts)
        try:
            keys_to_save: list[tuple[str, str]] = []
            if "providers" in body:
                raw_providers = body["providers"]
                if not isinstance(raw_providers, list):
                    raise ValueError("providers must be a list")
                providers: list[SearchProvider] = []
                for entry in raw_providers:
                    if not isinstance(entry, dict):
                        raise ValueError("each provider must be an object")
                    p = SearchProvider(
                        backend=str(entry.get("backend") or "").strip(),
                        ask=bool(entry.get("ask", False)),
                        url=str(entry.get("url") or "").strip(),
                        api_key_env=str(entry.get("api_key_env") or "").strip(),
                    )
                    providers.append(p)
                    key_val = str(entry.get("api_key") or "").strip()
                    if key_val:
                        if not p.key_env:
                            raise ValueError(f"{p.backend} takes no API key")
                        keys_to_save.append((p.key_env, key_val))
                settings = WebSettings(enabled=bool(body.get("enabled", True)), providers=providers,
                                       default_results=default_results, fallback_min_results=fallback_min,
                                       allow_hosts=allow_hosts)
            else:
                settings = WebSettings(enabled=bool(body.get("enabled", True)), search=str(body.get("search") or ""),
                                       url=str(body.get("url") or "").strip(),
                                       api_key_env=str(body.get("api_key_env") or "").strip(),
                                       fallback=str(body.get("fallback") or ""),
                                       default_results=default_results, fallback_min_results=fallback_min,
                                       allow_hosts=allow_hosts)
                if str(body.get("api_key") or "").strip():
                    if not settings.key_env:
                        raise ValueError(f"{settings.search} takes no API key")
                    keys_to_save.append((settings.key_env, str(body["api_key"])))
            settings.save()
            for env_name, secret_val in keys_to_save:
                save_secret(env_name, secret_val)
            if str(body.get("deepseek_key") or "").strip():  # legacy fallback key field
                save_secret(DEEPSEEK_KEY_ENV, str(body["deepseek_key"]))
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e)) from None
        return describe_settings(settings)

    @app.post("/api/web/search", dependencies=[api])
    def try_web_search(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Search once with the saved settings, so the settings page can show that they work."""
        try:
            results, note, source = search_chain(WebSettings.load(), str(body.get("query") or "Familiar"), fresh=True)
        except ToolError as e:
            raise HTTPException(502, str(e)) from None
        return {"results": [asdict(r) for r in results], "note": note, "source": source}

    def _providers() -> dict[str, Any]:
        try:
            return Registry.load().providers
        except (OSError, RegistryError):
            return {}

    @app.get("/api/images", dependencies=[api])
    def image_settings(probe: bool = False) -> dict[str, Any]:
        """Chat's image service (tools/images.py): never the key, only whether one is stored; with *probe*, whether
        a ComfyUI machine answers now (two seconds at most)."""
        settings = image_service.ImageSettings.load()
        described = image_service.describe_settings(settings, _providers())
        if probe and settings.service == "comfyui":
            described["unreachable"] = image_service.reachable(settings)
        return described

    @app.put("/api/images", dependencies=[api])
    def put_image_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Change the image service; ``api_key`` goes to secrets.env and is never sent back."""
        fields = image_service.ImageSettings.__dataclass_fields__
        settings = image_service.ImageSettings(**{k: str(body.get(k) or "").strip() for k in fields if k != "paused"},
                                               paused=bool(body.get("paused")))
        settings.service = settings.service or "off"
        try:
            if settings.provider and settings.provider not in _providers():
                raise ValueError(f"no provider {settings.provider!r} in the model list")
            with image_settings_lock:
                if str(body.get("api_key") or "").strip():
                    if not settings.api_key_env:
                        raise ValueError("name the variable the key is stored as (e.g. OPENAI_API_KEY)")
                    settings.check()
                    save_secret(settings.api_key_env, str(body["api_key"]).strip())
                settings.save()
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return image_service.describe_settings(settings, _providers())

    @app.patch("/api/images", dependencies=[api])
    def change_image_selection(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Apply the status bar's changes to the currently configured service."""
        with image_settings_lock:
            settings = image_service.ImageSettings.load()
            if not settings.configured:
                raise HTTPException(409, "Configure an image service in Settings > Images first.")
            if "paused" in body:
                if not isinstance(body["paused"], bool):
                    raise HTTPException(400, "paused must be true or false")
                settings.paused = body["paused"]
            if "model" in body:
                if settings.service != "comfyui":
                    raise HTTPException(409, "Workflow selection is only available for ComfyUI.")
                name = str(body["model"]).strip()
                presets, _ = load_presets(image_service.comfyui_dir())
                if name != image_service.AUTO_WORKFLOW and name not in presets:
                    raise HTTPException(400, f"No ComfyUI preset {name!r}.")
                settings.model = name
            settings.save()
        return image_service.describe_settings(settings, _providers())

    @app.post("/api/images/try", dependencies=[api])
    def try_image(body: dict[str, Any] = Body(...)) -> Response:
        """Make one picture with the saved settings, so the settings page can show that they work."""
        settings = image_service.ImageSettings.load()
        prompt = str(body.get("prompt") or "a small red fox, watercolour")
        try:
            if settings.service == "comfyui":  # the quickest picture: no upscaling
                data, _ = image_service.generate_comfyui(settings, prompt, workflow=str(body.get("workflow") or ""),
                                                         quality="fast")
            else:
                data, _ = image_service.generate(settings, prompt, str(body.get("size") or ""), _providers())
        except ToolError as e:
            raise HTTPException(502, str(e)) from None
        return Response(data, media_type={".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp",
                                          ".gif": "image/gif"}[image_service.suffix_of(data)])

    @app.get("/api/settings", dependencies=[api])
    def settings() -> dict[str, Any]:
        """What the page remembers between starts (see ``Store.settings``)."""
        values = store.settings()
        values["chapter_sessions"] = chapter_sessions_setting(values.get("chapter_sessions"))
        values["chapter_review"] = step_review_setting(values.get("chapter_review"))
        return values

    @app.put("/api/settings", dependencies=[api])
    def put_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Store the given keys (null removes one) and return everything."""
        if len(body) > MAX_SETTINGS or any(len(k) > 200 for k in body):
            raise HTTPException(400, "too many settings at once")
        change_settings(body)
        return settings()

    @app.get("/api/recent", dependencies=[api])
    def recent() -> dict[str, Any]:
        """Recent folders, newest first: the window opens the first one when it is not told a folder."""
        return {"folders": _recent_folders(store), "scratch": str(scratch_dir()), "chat": str(chat_dir())}

    @app.get("/api/projects", dependencies=[api])
    def projects() -> dict[str, Any]:
        """Every recent folder with its chats, for the side bar's project tree (see ``project_tree``)."""
        return project_tree(store, runner)

    @app.get("/api/devices", dependencies=[api])
    def list_devices() -> dict[str, Any]:
        """The owner's other online devices and whether their Familiar shares (server/devices.py)."""
        return devices.listing()

    @app.get("/api/devices/{address}/projects", dependencies=[api])
    def device_projects(address: str) -> dict[str, Any]:
        return _from_device(lambda: devices.fetch(address, "/peer/projects"))

    @app.get("/api/devices/{address}/chats/{chat_id}", dependencies=[api])
    def device_chat(address: str, chat_id: str) -> dict[str, Any]:
        return _from_device(lambda: devices.fetch(address, f"/peer/chats/{chat_id}"))

    # What the page may ask another device to do, and the fields each act takes (nothing else is passed on).
    device_acts = {"run": ("chat_id", "folder", "task"), "steer": ("chat_id", "text"), "stop": ("chat_id",),
                   "answer": ("chat_id", "kind", "id", "allow", "text")}

    @app.post("/api/devices/{address}/{act}", dependencies=[api])
    def device_act(address: str, act: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Start, steer or stop a task on another device, or answer its question (docs/devices.md, P3)."""
        if act not in device_acts:
            raise HTTPException(404, f"no such act {act!r}")
        sent = {k: body[k] for k in device_acts[act] if k in body}
        return _from_device(lambda: devices.send(address, f"/peer/{act}", sent))

    @app.websocket("/ws/device")
    async def device_events(websocket: WebSocket) -> None:
        """The live events of another device, relayed: the page connects here, never to the device itself."""
        if not secrets.compare_digest(websocket.query_params.get("token", ""), token):
            await websocket.close(code=4401)
            return
        try:
            url = await asyncio.to_thread(devices.socket_url, websocket.query_params.get("address", ""))
        except (DeviceError, tailnet.TailscaleError) as e:
            await websocket.close(code=4404, reason=str(e)[:120])
            return
        await websocket.accept()
        try:
            async with ws_connect(url, additional_headers=DEVICE_HEADERS, open_timeout=10, max_size=None) as remote:
                async def page_side() -> None:
                    while True:
                        await websocket.receive_text()  # read-only for now (P3 sends from here)

                listener = asyncio.create_task(page_side())
                try:
                    async for message in remote:
                        await websocket.send_text(message if isinstance(message, str) else message.decode())
                finally:
                    listener.cancel()
        except (OSError, WebSocketDisconnect, InvalidStatus, ConnectionClosed, TimeoutError) as e:
            logger.info("device stream ended: %s", e)
        finally:
            try:
                await websocket.close()
            except RuntimeError:
                pass  # already closed by the page

    @app.get("/api/share", dependencies=[api])
    def share_state() -> dict[str, Any]:
        """Whether this device shows itself to its owner's other devices (docs/devices.md), and who is looking."""
        return peers.state()

    @app.put("/api/share", dependencies=[api])
    def put_share(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Turn the tailnet listener on or off; only this device's own page (or `fam share`) can."""
        if not isinstance(body.get("enabled"), bool):
            raise HTTPException(400, "enabled must be true or false")
        return peers.set_enabled(body["enabled"])

    @app.post("/api/recent", dependencies=[api])
    def open_folder(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Put a folder the UI opened first on the recent list."""
        path = Path(str(body.get("path") or "")).expanduser()
        if not str(body.get("path") or "").strip() or not path.is_dir():
            raise HTTPException(404, f"{path} is not a directory")
        store.open_folder(path)
        return recent()

    @app.delete("/api/recent", dependencies=[api])
    def forget_folder(path: str = Query(...)) -> dict[str, Any]:
        store.forget_folder(path)
        return recent()

    @app.get("/api/fs", dependencies=[api])
    def filesystem(path: str = "") -> dict[str, Any]:
        return _dir_listing(path, store)

    @app.get("/api/chats", dependencies=[api])
    def chats(work_dir: str = Query(...), limit: int = 50) -> list[dict[str, Any]]:
        return [asdict(c) for c in store.list_chats(work_dir, limit=limit)]

    @app.get("/api/chats/{chat_id}/subtasks", dependencies=[api])
    def subtasks(chat_id: str) -> list[dict[str, Any]]:
        """The chat's sub-agent runs in the order they started, without their events (the side bar lists them)."""
        return [{"id": t.id, "parent_id": t.parent_id, "task": t.task, "created": t.created, "finished": t.finished,
                 "success": t.success, "reason": t.reason, "steps": t.steps, "total_tokens": t.total_tokens,
                 "model": t.model}
                for t in store.tasks(chat_id, parent_id=None) if t.parent_id]

    @app.get("/api/chats/{chat_id}/subtasks/{task_id}", dependencies=[api])
    def subtask(chat_id: str, task_id: str) -> dict[str, Any]:
        """A sub-agent's run in this chat (a Task or a reader) with its stored events: the sub-session view."""
        found = next((t for t in store.tasks(chat_id, parent_id=None) if t.id == task_id and t.parent_id), None)
        if found is None:
            raise HTTPException(404, f"no sub-agent run {task_id} in chat {chat_id}")
        return {"task": asdict(found), "events": store.events(task_id)}

    @app.get("/api/chats/{chat_id}", dependencies=[api])
    def chat(chat_id: str) -> dict[str, Any]:
        record = store.chat(chat_id)
        if record is None:
            raise HTTPException(404, f"no chat {chat_id}")
        tasks = [{**asdict(t), "events": store.events(t.id)} for t in store.tasks(chat_id)]
        return {"chat": asdict(record), "tasks": tasks}

    def _delete_checkpoints(chat_id: str, wt: ChatWorktree | None) -> None:
        if feature("checkpoints"):
            task_ids = [task.id for task in store.tasks(chat_id, parent_id=None)]
            if wt is not None:
                wm.delete_checkpoints(wt.repo, task_ids)
                wm.delete_reopens(wt.repo, task_ids)
            else:
                work_dir = Path(store.chat(chat_id).work_dir)
                direct.delete_checkpoints(work_dir, task_ids)
                direct.delete_reopens(work_dir, task_ids)

    def _release_bases(chat_id: str) -> None:
        """The chat's tasks need their review baselines no more (another chat may keep the snapshot)."""
        record = store.chat(chat_id)
        if record is not None and not record.branch:
            try:
                direct.release_bases(Path(record.work_dir), [t.id for t in store.tasks(chat_id)])
            except (git.GitError, OSError, TimeoutError):
                pass  # a ref left over: the next compaction drops it

    @app.delete("/api/chats/{chat_id}", dependencies=[api])
    def delete_chat(chat_id: str, discard_branch: bool = False) -> dict[str, Any]:
        """Delete a chat and its transcript.

        A chat whose branch still holds work is refused until the user says to throw that away too:
        the transcript is easy to lose, the commits are not.
        """
        record = store.chat(chat_id)
        if record is None:
            raise HTTPException(404, f"no chat {chat_id}")
        if runner.running_chat() == chat_id:
            raise HTTPException(409, "the chat is running; stop the task first")
        wt = _chat_worktree(store, chat_id)
        notes: list[str] = []
        if wt is not None:
            # A branch that holds nothing goes quietly; one with work on it needs a second yes.
            commits = len(wm.commits(wt))
            unsaved = (wt.path / ".git").exists() and git.is_dirty(wt.path)
            if not discard_branch and (commits or unsaved):
                held = f"{commits} commit(s)" if commits else "uncommitted changes"
                raise HTTPException(409, f"{wt.branch} still has {held} on top of {wt.base}. "
                                         "Merge or keep them first, or delete the chat with its branch.")
            notes = wm.discard(wt)
            hub.publish({"type": "repo", "work_dir": str(wt.repo), **status_payload(wt.repo)}, remember=False)
        _delete_checkpoints(chat_id, wt)
        _release_bases(chat_id)
        placed = _own_placements(store, record)
        tasks = store.delete_chat(chat_id)
        unplace(Path(record.work_dir), placed)
        cleanup.drop_with_last_chat(store, record.work_dir)  # the folder's private snapshot, with its last chat
        if is_chat(Path(record.work_dir)) and chat_id and "/" not in chat_id and "\\" not in chat_id:
            # A Chat chat's stories, charts and pictures live in its own folder, which goes with it.
            folder = chat_dir() / chat_id
            if folder.is_dir() and not remove_tree(folder):
                notes.append(f"could not delete all of {folder}; something has a file in it open")
        return {"tasks": tasks, "branch": wt.branch if wt else None, "notes": notes}

    @app.get("/api/orphaned-chats", dependencies=[api])
    def orphaned_chats() -> list[dict[str, Any]]:
        """Chats whose folder no longer exists, for the page's clean-up dialog."""
        return [asdict(c) for c in store.orphaned_chats()]

    @app.post("/api/orphaned-chats/delete", dependencies=[api])
    def delete_orphaned_chats(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Delete the chosen chats whose folder is gone, with what only they used.

        The folder is checked again here, so a chat whose folder exists is never deleted this way, nor a
        running one. Only records go: the tasks and events, the folder's row in the recent list and its model
        setting (once no chat of that folder is left), and attachments no remaining task refers to. A chat
        branch in a repository that still exists is left alone; the repository's status keeps listing it.
        """
        wanted = {str(i) for i in body.get("ids") or []}
        chosen = [c for c in store.orphaned_chats() if c.id in wanted and runner.running_chat() != c.id]
        attached = {a["id"] for c in chosen for t in store.tasks(c.id, parent_id=None) for a in t.attachments
                    if a.get("id")}
        tasks = sum(store.delete_chat(c.id) for c in chosen)
        remaining = {c.work_dir for c in store.list_chats(limit=-1)}
        folders = {c.work_dir for c in chosen} - remaining
        snapshots = sum(cleanup.drop_with_last_chat(store, folder) for folder in folders)
        for folder in folders:
            store.delete_folder_record(folder)
        store.save_settings({f"model:{folder}": None for folder in folders})
        unused = attached - store.attachments_in_use()
        for attachment_id in unused:
            attachments.remove(attachment_id)
        return {"chats": len(chosen), "tasks": tasks, "attachments": len(unused), "snapshots": snapshots}

    @app.get("/api/orphaned-snapshots", dependencies=[api])
    def orphaned_snapshots() -> list[dict[str, Any]]:
        """Private snapshots whose folder is gone or unknown and has no chat left (H28), for the same dialog."""
        return [asdict(entry) for entry in cleanup.orphan_snapshots(store)]

    @app.post("/api/orphaned-snapshots/delete", dependencies=[api])
    def delete_orphaned_snapshots(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Delete the chosen ones (``keys``); each is checked again first, and one in use again stays."""
        count, size = cleanup.drop_orphans(store, [str(k) for k in body.get("keys") or []])
        return {"snapshots": count, "bytes": size}

    sizes: dict[str, tuple[float, int]] = {}  # worktree folder -> (when measured, bytes)
    measuring: set[str] = set()

    def measure(paths: list[str]) -> None:
        for path in paths:
            try:
                sizes[path] = (time.time(), tree_size(Path(path)))
            finally:
                measuring.discard(path)

    def size_of(path: str) -> int | None:
        """The folder's size if measured in the last 5 minutes (or before); measured in the background otherwise."""
        known = sizes.get(path)
        if (known is None or time.time() - known[0] > 300) and path not in measuring:
            measuring.add(path)
            Thread(target=measure, args=([path],), daemon=True).start()
        return known[1] if known else None

    @app.get("/api/worktrees", dependencies=[api])
    def worktrees() -> dict[str, Any]:
        """The "workspaces and snapshots" panel (H29): every chat worktree on disk, strays, orphan snapshots.

        ``size`` is ``null`` until it is measured in the background (a ``node_modules`` takes a while).
        """
        rows = cleanup.worktree_rows(store, cleanup.running_chats(store, runner.running_chat()))
        return {
            "worktrees": [{**asdict(row), "size": size_of(row.path)} for row in rows],
            "strays": [{"repo": str(s.repo), "path": str(s.path), "kind": s.kind,
                        "size": size_of(str(s.path)) if s.kind == "folder" else 0}
                       for s in cleanup.stray_worktrees(store)],
            "snapshots": [asdict(entry) for entry in cleanup.orphan_snapshots(store)],
            "auto_keep_days": cleanup.auto_keep_days(store),
            "auto_kept": app.state.auto_kept,
        }

    @app.post("/api/worktrees/strays/delete", dependencies=[api])
    def delete_strays(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Delete the chosen strays (``items``: ``{repo, path}``) and prune git's worktree list; each is checked
        again, so a folder a chat owns now is left alone."""
        removed = sum(cleanup.remove_stray(store, str(item.get("repo", "")), str(item.get("path", "")))
                      for item in body.get("items") or [] if isinstance(item, dict))
        return {"removed": removed}

    @app.get("/api/worktrees/auto-kept", dependencies=[api])
    def auto_kept() -> dict[str, Any]:
        """What the last idle check did, for a page opened after it (it also told the pages open then)."""
        return app.state.auto_kept

    @app.post("/api/worktrees/auto-keep", dependencies=[api])
    def auto_keep_now() -> dict[str, Any]:
        """Run the idle check now (it also runs at start and once a day)."""
        return run_auto_keep()

    @app.get("/api/chats/{chat_id}/changes", dependencies=[api])
    def changes(chat_id: str) -> dict[str, Any]:
        wt = _chat_worktree(store, chat_id)
        if wt is None:
            return {"branch": None}
        diff = wm.diff(wt)
        return {
            "branch": wt.branch, "base": wt.base, "checked_out": (wt.path / ".git").exists(),
            "commits": [list(c) for c in wm.commits(wt)], "stat": wm.diff(wt, stat=True),
            "diff": diff[:MAX_DIFF_CHARS], "truncated": len(diff) > MAX_DIFF_CHARS,
        }

    def _branch_action(chat_id: str) -> ChatWorktree:
        if runner.running_chat() == chat_id:
            raise HTTPException(409, "the chat is running; wait for the task to finish")
        wt = _chat_worktree(store, chat_id)
        if wt is None:
            raise HTTPException(404, "the chat has no pending branch")
        return wt

    @app.post("/api/chats/{chat_id}/merge", dependencies=[api])
    def merge(chat_id: str, plain: bool = False) -> dict[str, Any]:
        wt = _branch_action(chat_id)
        try:
            registry = None if plain else Registry.load()
        except RegistryError:
            registry = None
        tasks = [t.task for t in store.tasks(chat_id)]
        result = wm.merge(wt, merge_message_for(registry, tasks, wt.branch))
        hub.publish({"type": "repo", "work_dir": str(wt.repo), **status_payload(wt.repo)}, remember=False)
        return asdict(result)

    @app.post("/api/chats/{chat_id}/keep", dependencies=[api])
    def keep(chat_id: str) -> dict[str, Any]:
        wt = _branch_action(chat_id)
        tasks = [t.task for t in store.tasks(chat_id)]
        committed, notes = wm.keep(wt, lambda diff: fallback_subject(tasks[-1] if tasks else "work in progress"))
        return {"committed": list(committed) if committed else None, "notes": notes}

    @app.post("/api/chats/{chat_id}/discard", dependencies=[api])
    def discard(chat_id: str) -> dict[str, Any]:
        wt = _branch_action(chat_id)
        notes = wm.discard(wt)
        _delete_checkpoints(chat_id, wt)
        hub.publish({"type": "repo", "work_dir": str(wt.repo), **status_payload(wt.repo)}, remember=False)
        return {"notes": notes}

    request_fields = {f.name for f in fields(RunRequest)}

    async def handle(message: dict[str, Any], websocket: WebSocket) -> None:
        kind = message.get("type")
        if kind == "run":
            try:
                request = RunRequest(**{k: v for k, v in message.items() if k in request_fields})
                chat_id = await asyncio.to_thread(runner.start, request, hub.reset_backlog)
            except (Busy, ValueError, TypeError, RegistryError) as e:
                await websocket.send_json({"type": "error", "message": str(e)})
                return
            await websocket.send_json({"type": "accepted", "chat_id": chat_id})
        elif kind == "steer":
            try:
                runner.steer(str(message.get("text", "")), [str(i) for i in message.get("attachments") or []])
            except ValueError as e:
                await websocket.send_json({"type": "error", "message": str(e)})
        elif kind == "set_model":
            runner.set_model(str(message.get("model", "")))
        elif kind == "stop":
            runner.stop()
        elif kind == "approval":
            runner.approvals.answer(str(message.get("id", "")), bool(message.get("allow")))
        elif kind == "answer":
            runner.questions.answer(str(message.get("id", "")), str(message.get("text", "")))
        else:
            await websocket.send_json({"type": "error", "message": f"unknown command {kind!r}"})

    @app.websocket("/ws")
    async def events(websocket: WebSocket) -> None:
        if not secrets.compare_digest(websocket.query_params.get("token", ""), token):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        queue, backlog = hub.subscribe()
        await websocket.send_json({"type": "hello", "state": {**runner.state(), **desktop_state},
                                   "backlog": backlog})

        async def send() -> None:
            while True:
                await websocket.send_json(await queue.get())

        sender = asyncio.create_task(send())
        try:
            while True:
                await handle(await websocket.receive_json(), websocket)
        except WebSocketDisconnect:
            pass
        finally:
            sender.cancel()
            hub.unsubscribe(queue)

    if static_dir is not None and (static_dir / "index.html").is_file():
        @app.get("/")
        @app.get("/index.html")
        def ui_index() -> HTMLResponse:
            # The shell is public. Embed only the two allowlisted appearance preferences.
            settings = store.settings()
            theme = settings.get("theme")
            theme_attr = f' data-theme="{theme}"' if theme in ("dark", "light") else ""
            language = "zh-Hans" if settings.get("language") == "zh-Hans" else "en"
            index = (static_dir / "index.html").read_text(encoding="utf-8")
            index = index.replace('<html lang="en">', f'<html lang="{language}" data-appearance="server"{theme_attr}>', 1)
            return HTMLResponse(index, headers={"Cache-Control": "no-store"})

        app.mount("/", StaticFiles(directory=static_dir, html=True), name="ui")
    else:
        @app.get("/")
        def not_built() -> HTMLResponse:
            return HTMLResponse(NOT_BUILT)

    return app
