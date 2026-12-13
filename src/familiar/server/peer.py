"""The tailnet listener: what this device shows its owner's other devices (docs/devices.md).

Off unless the user turns it on here (setting ``share_on_tailnet``). Then a second server listens on this
device's Tailscale IPv4 address only -- never 0.0.0.0 -- at ``PEER_PORT``, with nothing but ``/peer/*``.
The page's own server keeps listening on 127.0.0.1 alone.

Every request passes ``PeerGate`` first:
- the caller's address must be on the tailnet, and Tailscale must say it is one of this account's
  devices with no tags (``tailnet.Identities``);
- it must not come from a browser: no ``Origin`` header, and an ``X-Familiar-Peer: 1`` header a page
  cannot add without a preflight that is always refused. Tailscale vouches for a device, not for the
  program on it; a web page open on that device would otherwise borrow its identity.

Read: who this is, its projects and chats with what is running, a chat's tasks and events, and the live
event stream. Act (P3): start a task in a chat or in one of this device's own projects (never a folder
the caller names freely), steer or stop the task a chat is running, answer its approval or question.
Every act is recorded with the task as a notice saying which device did it; the task runs with this
device's own models and settings.
"""

import asyncio
import json
import logging
import os
import threading
import time
from dataclasses import asdict
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

from familiar import __version__, tailnet
from familiar.agent.automode import settings_mode
from familiar.agent.writing import chapter_sessions_setting
from familiar.server.hub import Hub
from familiar.server.runner import Busy, RunRequest, TaskRunner
from familiar.store import Store

logger = logging.getLogger(__name__)

PEER_PORT = 47860
PEER_HEADER = "x-familiar-peer"
LEGACY_PEER_HEADER = "x-localagent-peer"  # what devices still on a version from before the rename send
SETTING = "share_on_tailnet"
RECONCILE_EVERY = 5.0  # seconds between checks of the setting and the Tailscale address
SEEN_FOR = 30.0  # a device that asked within this long counts as watching
MAX_BODY = 1_000_000  # bytes of a request from another device
MAX_TASK_CHARS = 100_000


class Watchers:
    """Which devices are looking: those with a live event stream, and those that asked recently."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}
        self._live: dict[str, int] = {}

    def saw(self, device: str) -> None:
        with self._lock:
            self._seen[device] = time.time()

    def stream(self, device: str, delta: int) -> None:
        with self._lock:
            self._live[device] = max(0, self._live.get(device, 0) + delta)

    def now(self) -> list[dict[str, Any]]:
        cutoff = time.time() - SEEN_FOR
        with self._lock:
            names = {d for d, t in self._seen.items() if t >= cutoff} | {d for d, n in self._live.items() if n}
            return [{"device": d, "live": bool(self._live.get(d)), "last_seen": self._seen.get(d, 0.0)}
                    for d in sorted(names)]


class PeerGate:
    """ASGI middleware: refuse everything that is not one of this account's devices, or comes from a browser."""

    def __init__(self, app: Any, identities: tailnet.Identities, watchers: Watchers):
        self.app, self.identities, self.watchers = app, identities, watchers

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        address = (scope.get("client") or ("", 0))[0]
        why = ""
        if "origin" in headers:
            why = "requests from a web page are not accepted"
        elif "1" not in (headers.get(PEER_HEADER), headers.get(LEGACY_PEER_HEADER)):
            why = f"missing the {PEER_HEADER} header"
        device = None
        if not why:
            device, why = await asyncio.to_thread(self.identities.allowed, address)  # whois runs a command
        if why or device is None:
            logger.info("tailnet listener refused %s: %s", address, why)
            return await _refuse(scope, send, why or "refused")
        scope.setdefault("state", {})["device"] = device.name
        self.watchers.saw(device.name)
        await self.app(scope, receive, send)


async def _refuse(scope: dict, send: Any, why: str) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 4403, "reason": why[:120]})
        return
    body = ('{"detail": "' + why.replace('"', "'") + '"}').encode()
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def create_peer_app(store: Store, runner: TaskRunner, hub: Hub, identities: tailnet.Identities,
                    watchers: Watchers, device_name: str, projects: Any) -> Any:
    """The ``/peer/*`` app behind ``PeerGate``. *projects* is the function behind ``/api/projects``."""
    app = FastAPI(title="Familiar peer", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/peer/hello")
    def hello() -> dict[str, Any]:
        return {"device": device_name, "version": __version__, "state": runner.state()}

    @app.get("/peer/projects")
    def peer_projects() -> dict[str, Any]:
        return projects()

    @app.get("/peer/chats/{chat_id}")
    def peer_chat(chat_id: str) -> dict[str, Any]:
        record = store.chat(chat_id)
        if record is None:
            raise HTTPException(404, f"no chat {chat_id}")
        tasks = [{**asdict(t), "events": store.events(t.id)} for t in store.tasks(chat_id)]
        return {"chat": asdict(record), "tasks": tasks}

    async def body_of(request: Request) -> dict[str, Any]:
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            raise HTTPException(413, "too large")
        data = await request.body()
        if len(data) > MAX_BODY:
            raise HTTPException(413, "too large")
        try:
            body = json.loads(data or b"{}")
        except ValueError:
            raise HTTPException(400, "not JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "expected an object")
        return body

    def who(request: Request) -> str:
        return request.scope.get("state", {}).get("device", "another device")

    def own_folders() -> set[str]:
        tree = projects()
        found = {p["path"] for p in tree.get("projects", [])}
        if (tree.get("scratch") or {}).get("path"):
            found.add(tree["scratch"]["path"])
        return {os.path.normcase(f) for f in found}

    @app.post("/peer/run")
    async def peer_run(request: Request) -> dict[str, Any]:
        """Start a task: in a chat (it continues there) or as a new chat in one of this device's own projects."""
        body = await body_of(request)
        task = str(body.get("task") or "").strip()
        if not task or len(task) > MAX_TASK_CHARS:
            raise HTTPException(400, "the task is empty or too long")
        chat_id = str(body.get("chat_id") or "") or None
        if chat_id:
            record = store.chat(chat_id)
            if record is None:
                raise HTTPException(404, f"no chat {chat_id}")
            work_dir = record.work_dir
        else:
            work_dir = str(body.get("folder") or "")
            if os.path.normcase(work_dir) not in own_folders():
                raise HTTPException(403, "only one of this device's own projects")
        settings = store.settings()  # this device's own choices, as its page would send them
        run = RunRequest(work_dir=work_dir, task=task, chat_id=chat_id,
                         review=bool(settings.get("review", False)), allow_cloud=bool(settings.get("allow_cloud", False)),
                         max_steps=int(settings.get("max_steps") or 100),
                         edit_diagnostics=settings.get("edit_diagnostics") is not False,
                         step_extension=settings.get("step_extension"),
                         step_review=settings.get("step_review"), max_cost=settings.get("max_cost"),
                         chapter_review=settings.get("chapter_review"),
                         memory_to_cloud=settings.get("memory_to_cloud") is not False,
                         chat_history_search=settings.get("chat_history_search") is True,
                         plan_approval=settings.get("plan_approval") is True,
                         step_driver=settings.get("step_driver") is True,
                         chapter_sessions=chapter_sessions_setting(settings.get("chapter_sessions")),
                         mode=settings_mode(settings), auto_title=chat_id is None,
                         by_device=who(request))
        try:
            started = await asyncio.to_thread(runner.start, run, hub.reset_backlog)
        except Busy as e:
            raise HTTPException(409, str(e)) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"chat_id": started}

    @app.post("/peer/steer")
    async def peer_steer(request: Request) -> dict[str, Any]:
        """Add a message to the task the chat is running now."""
        body = await body_of(request)
        chat_id, text = str(body.get("chat_id") or ""), str(body.get("text") or "").strip()
        if not text or len(text) > MAX_TASK_CHARS:
            raise HTTPException(400, "the message is empty or too long")
        if runner.running_chat() != chat_id:
            raise HTTPException(409, "that chat is not running a task")
        runner.running_task_note(chat_id, f"{who(request)} sent the next message from another device")
        runner.steer(text)
        return {"ok": True}

    @app.post("/peer/stop")
    async def peer_stop(request: Request) -> dict[str, Any]:
        body = await body_of(request)
        chat_id = str(body.get("chat_id") or "")
        if runner.running_chat() != chat_id:
            raise HTTPException(409, "that chat is not running a task")
        runner.running_task_note(chat_id, f"{who(request)} stopped this task from another device")
        return {"ok": runner.stop()}

    @app.post("/peer/answer")
    async def peer_answer(request: Request) -> dict[str, Any]:
        """Answer the running task's command approval or AskUser question; the first answer from anywhere wins."""
        body = await body_of(request)
        chat_id, request_id, kind = (str(body.get(k) or "") for k in ("chat_id", "id", "kind"))
        if runner.running_chat() != chat_id:
            raise HTTPException(409, "that chat is not running a task")
        if kind == "approval":
            allow = body.get("allow") is True
            ok = runner.approvals.answer(request_id, allow)
            said = f"{'allowed' if allow else 'denied'} the command"
        elif kind == "question":
            ok = runner.questions.answer(request_id, str(body.get("text") or ""))
            said = "answered the question"
        else:
            raise HTTPException(400, "kind must be approval or question")
        if not ok:
            raise HTTPException(409, "already answered, or no longer asked")
        runner.running_task_note(chat_id, f"{who(request)} {said} from another device")
        return {"ok": True}

    @app.websocket("/peer/ws")
    async def peer_events(websocket: WebSocket) -> None:
        device = websocket.scope.get("state", {}).get("device", "?")
        await websocket.accept()
        queue, backlog = hub.subscribe()
        watchers.stream(device, +1)
        await websocket.send_json({"type": "hello", "device": device_name, "state": runner.state(), "backlog": backlog})

        async def send() -> None:
            while True:
                await websocket.send_json(await queue.get())

        sender = asyncio.create_task(send())
        try:
            while True:
                await websocket.receive_text()  # read-only for now: what arrives is dropped
        except WebSocketDisconnect:
            pass
        finally:
            sender.cancel()
            hub.unsubscribe(queue)
            watchers.stream(device, -1)

    return PeerGate(app, identities, watchers)


class PeerListener:
    """Keeps the tailnet listener in step with the setting and with this device's Tailscale address."""

    def __init__(self, store: Store, runner: TaskRunner, hub: Hub, projects: Any, port: int = PEER_PORT,
                 identities: tailnet.Identities | None = None):
        self.store, self.runner, self.hub, self.projects, self.port = store, runner, hub, projects, port
        self.identities = identities or tailnet.Identities()
        self.watchers = Watchers()
        self._lock = threading.Lock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.address = ""
        self.error = ""
        self._stop = threading.Event()
        self._loop: threading.Thread | None = None

    def enabled(self) -> bool:
        return self.store.settings().get(SETTING) is True

    def state(self) -> dict[str, Any]:
        with self._lock:
            listening = self._server is not None
        return {"enabled": self.enabled(), "listening": listening, "address": self.address if listening else "",
                "port": self.port, "error": self.error, "watchers": self.watchers.now() if listening else []}

    def set_enabled(self, on: bool) -> dict[str, Any]:
        self.store.save_settings({SETTING: bool(on)})
        self.reconcile()
        return self.state()

    def start_watching(self) -> None:
        """Check the setting and the address every few seconds (a CLI or a re-login may change them)."""
        if self._loop is None:
            self._loop = threading.Thread(target=self._watch, name="tailnet-listener", daemon=True)
            self._loop.start()

    def _watch(self) -> None:
        while not self._stop.wait(RECONCILE_EVERY):
            try:
                self.reconcile()
            except Exception:  # keep checking; the error is in state()
                logger.exception("tailnet listener check failed")

    def reconcile(self) -> None:
        if not self.enabled():
            self.error = ""
            self._close()
            return
        try:
            me = tailnet.status()
        except tailnet.TailscaleError as e:
            self.error = str(e)
            self._close()
            return
        if not me.ipv4:
            self.error = "this device has no Tailscale IPv4 address"
            self._close()
            return
        with self._lock:
            same = self._server is not None and self.address == me.ipv4
        if same:
            return
        self._close()
        self._open(me.ipv4, me.name)

    def _open(self, address: str, name: str) -> None:
        self.identities.forget()
        self.watchers = Watchers()  # who looked at the last listener is not looking at this one
        app = create_peer_app(self.store, self.runner, self.hub, self.identities, self.watchers, name, self.projects)
        server = uvicorn.Server(uvicorn.Config(app, host=address, port=self.port, log_level="warning",
                                               lifespan="off", ws_max_size=4 * 1024 * 1024))
        thread = threading.Thread(target=server.run, name="tailnet-server", daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not server.started:
            server.should_exit = True
            self.error = f"could not listen on {address}:{self.port} (is the port taken?)"
            return
        with self._lock:
            self._server, self._thread, self.address = server, thread, address
        self.error = ""

    def _close(self) -> None:
        with self._lock:
            server, thread = self._server, self._thread
            self._server = self._thread = None
        if server is not None:
            server.should_exit = True
            if thread is not None:
                thread.join(timeout=10)

    def close(self) -> None:
        self._stop.set()
        self._close()
