"""Local UI-only file-manager actions. Never mounted on the peer listener."""

import ipaddress
import secrets
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from familiar.attachments import AttachmentStore
from familiar.config import chat_dir, scratch_dir
from familiar.memory import user_memory_path
from familiar.reveal import RevealError, reveal
from familiar.server.files_api import resolve_root
from familiar.store import Store
from familiar.tools.workspace import _resolved
from familiar.worktree import git
from familiar.worktree import manager as wm

LOCAL_HEADER = "x-familiar-local"


def local_ui(request: Request, local_token: str) -> bool:
    """Loopback alone also includes SSH forwarding; require the local launcher's separate capability."""
    if "x-familiar-peer" in request.headers or "x-localagent-peer" in request.headers:
        return False
    try:
        address = ipaddress.ip_address(request.client.host if request.client else "")
        address = getattr(address, "ipv4_mapped", None) or address
    except ValueError:
        return False
    supplied = request.headers.get(LOCAL_HEADER, "")
    return address.is_loopback and supplied.isascii() and secrets.compare_digest(supplied, local_token)


def label() -> str:
    if sys.platform == "darwin":
        return "Reveal in Finder"
    return "Reveal in File Explorer" if sys.platform == "win32" else "Reveal in File Manager"


def known_roots(store: Store, attachments: AttachmentStore):
    """Look up git worktrees only when the common project/data roots did not already match."""
    yield from (Path(p) for p in store.opened_folders())
    yield scratch_dir()
    yield attachments.root
    chat_home = chat_dir().resolve()
    for chat in store.list_chats(limit=-1):
        if Path(chat.work_dir).resolve() == chat_home:
            yield chat_home / chat.id
        else:
            repo = git.repo_root(Path(chat.work_dir))
            wt = wm.load(repo, chat.id) if repo else None
            if wt is not None and (wt.path / ".git").exists():
                yield wt.path


def allowed_path(store: Store, attachments: AttachmentStore, path: Path) -> Path:
    """Resolve links before checking ancestry; the rest of the application's data is not a reveal root."""
    try:
        path.resolve(strict=True)
        target = _resolved(path)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(404, "The path does not exist or cannot be resolved") from None
    if target == user_memory_path().resolve():
        return target
    for root in known_roots(store, attachments):
        try:
            root.resolve(strict=True)
            resolved = _resolved(root)
        except (OSError, RuntimeError, ValueError):
            continue
        if target.is_relative_to(resolved):
            return target
    raise HTTPException(403, "The path is outside Familiar's known folders")


class RevealRequest(BaseModel):
    path: str = Field(max_length=32768)
    work_dir: str = Field(default="", max_length=32768)
    chat_id: str | None = Field(default=None, max_length=255)


def make_reveal_router(auth, store: Store, attachments: AttachmentStore, local_token: str) -> APIRouter:
    router = APIRouter(dependencies=[auth])

    @router.post("/api/reveal")
    def show(request: Request, body: RevealRequest) -> dict[str, str]:
        if not local_ui(request, local_token):
            raise HTTPException(403, "File manager actions require a locally launched UI")
        if not body.path or "\0" in body.path or "://" in body.path or "\0" in body.work_dir:
            raise HTTPException(400, "Give a local file or directory path")
        try:
            path = Path(body.path).expanduser()
            if not path.is_absolute():
                if not (body.work_dir or body.chat_id):
                    raise HTTPException(400, "A relative path needs its project or session")
                path = resolve_root(store, body.work_dir, body.chat_id).path / path
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(400, "The local path cannot be resolved") from None
        target = allowed_path(store, attachments, path)
        try:
            reveal(target)
        except RevealError as e:
            raise HTTPException(503, str(e)) from None
        return {"path": str(target)}

    return router
