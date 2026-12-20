"""Run agent tasks for the UI: one at a time, in a worker thread, publishing every event."""

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from familiar.agent import ChatSession
from familiar.agent.writing import DEFAULT_CHAPTER_SESSIONS, chapter_sessions_setting
from familiar.agent.budget import DEFAULT_MAX_COST, max_cost_setting
from familiar.agent.review import step_review_setting
from familiar.agent.title import write_title
from familiar.attachments import Attachment, AttachmentStore
from familiar.config import chat_dir, is_chat, is_scratch
from familiar.agent.automode import CHOICES
from familiar.models.registry import Registry, closest_effort, select_effort
from familiar.store import Store
from familiar.tools.shell import EXTEND_TIMEOUT
from familiar.worktree import repo_status
from familiar.worktree.direct import commits_directly, location

logger = logging.getLogger(__name__)

Publish = Callable[..., None]  # (event, remember=True) -> None, like Hub.publish
APPROVAL_TIMEOUT = 600
QUESTION_TIMEOUT = 1800  # the user may be away; the agent says so and carries on


class Busy(Exception):
    """A task is already running."""


@dataclass
class RunRequest:
    """What the UI asks to run."""

    work_dir: str
    task: str
    chat_id: str | None = None
    base: str | None = None
    isolate: bool = True
    model: str | None = None
    thinking: bool | None = None
    effort: str | None = None
    max_steps: int = 100
    max_sessions: int = 5
    plain_commits: bool = False
    attachments: list[str] = field(default_factory=list)  # ids in the AttachmentStore
    allow_cloud: bool = False  # set_model may offer cloud models
    review: bool = False  # a second pass reads the diff before the commit
    edit_diagnostics: bool = True  # problems in a file said right after its Write / Edit (H4; Settings → General)
    step_extension: str = "auto"  # unattended or unanswered extensions: off / auto
    step_review: str = "auto"
    chapter_review: str = "auto"
    max_cost: float = DEFAULT_MAX_COST  # USD per task, 0: no limit (H10a)
    memory_to_cloud: bool = True
    chat_history_search: bool = False
    plan_approval: bool = False  # ask about the task's first plan before going on (H2h; Settings → General)
    step_driver: bool = False  # settle the plan's current step before writing on (H48; Settings → General)
    chapter_sessions: bool = DEFAULT_CHAPTER_SESSIONS
    subtasks: bool = True  # offer the Task tool (a sub-agent with its own context)
    mode: str = "code"  # "research" (agent/research.py), or "auto": the model picks one (agent/automode.py)
    auto_title: bool = False  # a new chat gets a model-written title after its first task (agent/title.py)
    by_device: str = ""  # another of the owner's devices asked for it (server/peer.py); said in the task's record
    continues: str = ""  # the id of the chat's last, unfinished task: run it again from what it left (H18a)

    def __post_init__(self) -> None:
        self.step_extension = "off" if self.step_extension == "off" else "auto"
        self.step_review = step_review_setting(self.step_review)
        self.chapter_review = step_review_setting(self.chapter_review)
        self.max_cost = max_cost_setting(self.max_cost)
        self.memory_to_cloud = self.memory_to_cloud is not False
        self.chat_history_search = self.chat_history_search is True
        self.plan_approval = self.plan_approval is True
        self.step_driver = self.step_driver is True
        self.chapter_sessions = chapter_sessions_setting(self.chapter_sessions)


class Approvals:
    """Command approvals asked from the agent thread and answered by a UI client."""

    def __init__(self, publish: Publish):
        self.publish = publish
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, list[bool | None]]] = {}
        self._once = threading.Lock()
        self._answered: dict[str, bool] = {}

    def ask(self, command: str, reason: str, kind: str = "command") -> bool | None:
        """Ask the page; paid web, GPU and hooks consent is cached, commands, global installs and extensions ask each time."""
        if kind in ("command", "global_install", "extend"):
            return self._ask(command, reason, kind)
        with self._once:  # sub-agents running side by side wait for the one answer instead of each asking
            if kind not in self._answered:
                self._answered[kind] = self._ask(command, reason, kind)
            return self._answered[kind]

    def forget(self) -> None:
        """A new task starts: the once-per-task answers are asked again."""
        with self._once:
            self._answered.clear()

    def _ask(self, command: str, reason: str, kind: str) -> bool | None:
        request_id = uuid.uuid4().hex[:8]
        answered = threading.Event()
        slot: list[bool | None] = [None if kind == "extend" else False]
        with self._lock:
            self._pending[request_id] = (answered, slot)
        self.publish({"type": "approval_request", "id": request_id, "command": command, "reason": reason,
                      "kind": kind, **({"expires_at": time.time() + EXTEND_TIMEOUT} if kind == "extend" else {})})
        answered.wait(EXTEND_TIMEOUT if kind == "extend" else APPROVAL_TIMEOUT)
        with self._lock:
            self._pending.pop(request_id, None)
        self.publish({"type": "approval_resolved", "id": request_id, "allowed": slot[0]})
        return slot[0]

    def answer(self, request_id: str, allow: bool) -> bool:
        with self._lock:
            entry = self._pending.get(request_id)
        if entry is None:
            return False
        entry[1][0] = allow
        entry[0].set()
        return True

    def deny_all(self) -> None:
        with self._lock:
            entries = list(self._pending.values())
        for answered, _ in entries:
            answered.set()


class Questions:
    """AskUser questions asked from the agent thread and answered by a UI client."""

    def __init__(self, publish: Publish):
        self.publish = publish
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, list[str]]] = {}

    def ask(self, question: str, options: list[str]) -> str:
        request_id = uuid.uuid4().hex[:8]
        answered, slot = threading.Event(), [""]
        with self._lock:
            self._pending[request_id] = (answered, slot)
        self.publish({"type": "question_request", "id": request_id, "question": question, "options": options})
        answered.wait(QUESTION_TIMEOUT)
        with self._lock:
            self._pending.pop(request_id, None)
        self.publish({"type": "question_resolved", "id": request_id, "answer": slot[0]})
        return slot[0]

    def answer(self, request_id: str, text: str) -> bool:
        with self._lock:
            entry = self._pending.get(request_id)
        if entry is None:
            return False
        entry[1][0] = text
        entry[0].set()
        return True

    def close_all(self) -> None:
        """Unblock every waiting question (the task is stopping)."""
        with self._lock:
            entries = list(self._pending.values())
        for answered, _ in entries:
            answered.set()


@dataclass
class _Running:
    request: RunRequest
    session: ChatSession
    thread: threading.Thread
    started: float = field(default_factory=time.time)


class TaskRunner:
    """Owns the single running task and its controls."""

    def __init__(self, store: Store, publish: Publish, registry_loader: Callable[[], Registry] = Registry.load,
                 attachments: AttachmentStore | None = None):
        self.store = store
        self.publish = publish
        self.registry_loader = registry_loader
        self.attachments = attachments or AttachmentStore()
        self.approvals = Approvals(publish)
        self.questions = Questions(publish)
        self._lock = threading.Lock()
        self._current: _Running | None = None

    def _attachments(self, ids: list[str]) -> list[Attachment]:
        try:
            return [self.attachments.get(i) for i in ids]
        except KeyError as e:
            raise ValueError(f"unknown attachment {e.args[0]!r}; upload it again") from None

    def state(self) -> dict[str, Any]:
        with self._lock:
            current = self._current
        if current is None:
            return {"busy": False}
        return {"busy": True, "chat_id": current.session.chat_id, "task_id": current.session.task_id,
                "work_dir": current.request.work_dir, "task": current.request.task, "started": current.started}

    def running_chat(self) -> str | None:
        with self._lock:
            return self._current.session.chat_id if self._current else None

    def start(self, request: RunRequest, on_start: Callable[[], None] | None = None) -> str:
        """Start *request* in a worker thread and return its chat id; raise ``Busy`` if a task runs."""
        work_dir = Path(request.work_dir).expanduser().resolve() if request.work_dir else Path()
        if request.mode == "chat" or (request.work_dir and is_chat(work_dir)):
            # Chat is a place: all its chats live in the Chat folder, and nothing else runs there.
            work_dir, request.mode = chat_dir().resolve(), "chat"
            request.work_dir = str(work_dir)
            chat = self.store.chat(request.chat_id) if request.chat_id else None
            if request.chat_id and (chat is None or not is_chat(Path(chat.work_dir))):
                raise ValueError("that chat belongs to a project, not to Chat")
        if not work_dir.is_dir():
            raise ValueError(f"{work_dir} is not a directory")
        if request.continues:  # the same task again: its own text, whatever the page sent
            request.task = ChatSession.continuable(self.store, request.chat_id, request.continues).task
        if not request.task.strip():
            raise ValueError("the task is empty")
        attachments = self._attachments(request.attachments)
        registry = self.registry_loader()
        resolved = registry.resolve(model=request.model or None)
        if request.effort is None and request.thinking is None and request.chat_id:
            saved = self.store.settings().get(f"effort:{request.chat_id}")
            if saved:
                request.effort = closest_effort(resolved.model, saved)
        request.effort = select_effort(resolved.model, request.effort, request.thinking)
        with self._lock:
            if self._current is not None:
                raise Busy("a task is already running; stop it or wait for it to finish")
            self.approvals.forget()
            chat_id = request.chat_id or self.store.new_chat(work_dir, title=request.task.strip().splitlines()[0][:80])
            self.store.save_settings({f"effort:{chat_id}": request.effort})
            stop = threading.Event()
            session = ChatSession(
                registry, work_dir, store=self.store, chat_id=chat_id, on_event=None,
                isolate=request.isolate, base=request.base or None,
                model_commit_messages=not request.plain_commits, attachment_store=self.attachments,
                review=request.review, subtasks=request.subtasks,
                mode=request.mode if request.mode in (*CHOICES, "chat") else "code",
                model=request.model or None, thinking=request.thinking, effort=request.effort, max_steps=request.max_steps,
                max_sessions=request.max_sessions, approver=self.approvals.ask, stop_event=stop,
                allow_cloud=request.allow_cloud, asker=self.questions.ask, edit_diagnostics=request.edit_diagnostics,
                step_extension=request.step_extension,
                step_review=request.step_review, max_cost=request.max_cost, memory_to_cloud=request.memory_to_cloud,
                chapter_review=request.chapter_review,
                chat_history_search=request.chat_history_search,
                plan_approval=request.plan_approval,
                step_driver=request.step_driver,
                chapter_sessions=request.chapter_sessions,
                extension_approver=self.approvals.ask if not request.by_device else None,
            )
            # An event naming its own task (a sub-agent's start and finish) keeps it. A sub-agent's own events
            # are for a view open on it now; a late client reads them from the store.
            session.on_event = lambda event, s=session: self.publish(
                {"task_id": s.task_id, **event, "chat_id": s.chat_id}, remember=event.get("type") != "subtask_event")
            if request.by_device:
                session.note(f"{request.by_device} started this task from another device")
            thread = threading.Thread(target=self._run, args=(session, request, attachments), name="agent-task",
                                      daemon=True)
            self._current = _Running(request, session, thread)
        if on_start is not None:
            on_start()
        self.publish({"type": "task_started", "chat_id": chat_id, "work_dir": str(work_dir), "task": request.task,
                      "started": time.time(), "request": asdict(request),
                      "attachments": [a.to_dict() for a in attachments]})
        self.publish({"type": "settings", "values": {f"effort:{chat_id}": request.effort}})
        thread.start()
        return chat_id

    def _run(self, session: ChatSession, request: RunRequest, attachments: list[Attachment]) -> None:
        result = None
        try:
            result = session.run(request.task, attachments, continues=request.continues)
        except Exception as e:  # keep the server alive; the UI shows the error
            logger.exception("task crashed")
            self.publish({"type": "error", "message": f"{type(e).__name__}: {e}", "chat_id": session.chat_id})
        finally:
            with self._lock:
                self._current = None
            self.publish({
                "type": "task_finished", "chat_id": session.chat_id, "task_id": session.task_id,
                "success": bool(result and result.success), "reason": result.reason if result else "error",
            })
            self.publish({"type": "repo", "work_dir": request.work_dir, **status_payload(request.work_dir)},
                         remember=False)
            if request.auto_title and request.chat_id is None and result is not None:
                threading.Thread(target=self._title, args=(session, request.task, result.summary),
                                 name="chat-title", daemon=True).start()

    def _title(self, session: ChatSession, task: str, answer: str) -> None:
        """Replace a new chat's first-line title with one a helper model writes."""
        try:
            title = write_title(self.registry_loader(), task, answer, session.task_model())
        except Exception:  # a title is never worth an error in the UI
            logger.exception("chat title failed")
            return
        if title and self.store.chat_exists(session.chat_id):
            self.store.set_title(session.chat_id, title)
            self.publish({"type": "chat_title", "chat_id": session.chat_id, "title": title}, remember=False)

    def steer(self, text: str, attachment_ids: list[str] | None = None) -> bool:
        """Send a message (and uploaded attachments) to the running task; raise ``ValueError`` for unknown ids."""
        attachments = self._attachments(attachment_ids or [])
        with self._lock:
            current = self._current
        if current is None or not (text.strip() or attachments):
            return False
        current.session.steer(text, attachments)
        return True

    def running_task_note(self, chat_id: str, text: str) -> bool:
        """Record *text* with the running task if it belongs to *chat_id* (what another device did to it)."""
        with self._lock:
            current = self._current
        if current is None or current.session.chat_id != chat_id:
            return False
        current.session.note(text)
        return True

    def set_model(self, name: str) -> bool:
        """Move the running task to model *name* from its next step."""
        with self._lock:
            current = self._current
        if current is None or not name:
            return False
        current.session.request_model(name)
        return True

    def stop(self) -> bool:
        with self._lock:
            current = self._current
        if current is None:
            return False
        current.session.request_stop()
        self.approvals.deny_all()
        self.questions.close_all()
        return True


def status_payload(work_dir: str | Path) -> dict[str, Any]:
    """``repo_status`` as JSON-friendly data; Familiar's own folders (scratch, Chat) are never a repository."""
    if is_scratch(Path(work_dir)):
        return {"repo": None, "branch": None, "dirty_files": 0, "pending": [], "direct_commits": False,
                "location": None, "branches": []}
    status = repo_status(work_dir)
    direct = bool(status.repo) and commits_directly(status.repo)
    return {
        "repo": str(status.repo) if status.repo else None,
        "branch": status.branch,
        "dirty_files": status.dirty_files,
        "pending": [asdict(p) for p in status.pending],
        # Initialized by Familiar (worktree/direct.py): new chats work in the folder, each task committed there.
        "direct_commits": direct,
        # Where a new session works by default, as chosen for this repository (H30).
        "location": location(status.repo, direct) if status.repo else None,
        "branches": status.branches,  # for the branch picker
    }
