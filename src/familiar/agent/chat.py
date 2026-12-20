"""Layer 4: chats. Tasks in a chat see the earlier tasks and results, and everything is persisted.

Like KISS Sorcar's ``ChatSorcarAgent.build_chat_prompt``, the history shown to
the model is bounded to 10 entries: the first 2 (they usually set the chat's
intent) plus the 8 most recent. Keeping the head fixed also keeps the prompt
prefix stable, which the local prompt cache rewards. Each result is capped as
well, because a local context window is far smaller than a frontier model's.
"""

import re
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from familiar import processes
from familiar.agent import escapes
from familiar.agent.budget import DEFAULT_MAX_COST, Budget
from familiar.agent.taint import Taint, WebSources
from familiar.agent.delegation import make_delegate, make_reader
from familiar.agent.checks import UNVERIFIED, VERIFIED, KeptFiles, covers, page_check
from familiar.agent.handoff import events_digest, interrupted_call, interrupted_operation, render_task_state
from familiar.agent.loop import Agent, AgentResult, EventSink, Resume, StepReviewResult
from familiar.agent.other_sessions import other_sessions
from familiar.agent.rules import feature
from familiar.agent.task_state import Closure, closure_state, read_closure
from familiar.agent.prompts import ASK_MODE, FOLLOW_UP_INTENT, SCRATCH_NOTE, worktree_note
from familiar.agent.automode import choose_mode
from familiar.agent.research import documents_index, notes_index, reader_role
from familiar.agent.review import (
    CARRIED,
    CARRIED_GONE_STEP,
    CARRIED_OPEN,
    CARRIED_UNREVIEWED,
    FIX_REGRESSION_TASK,
    FIX_TASK,
    REGRESSION_MARK,
    review_changes,
    step_scope,
)
from familiar.attachments import Attachment, AttachmentStore, Placed, place
from familiar.config import chat_dir, is_chat, is_scratch
from familiar.memory import memory_block, remember, task_memory, user_memory_block
from familiar.agent.writing import DEFAULT_CHAPTER_SESSIONS
from familiar.processes import labels as process_labels
from familiar.scratch import Scratch
from familiar.models.registry import Registry, closest_effort
from familiar.store import Store, TaskRecord
from familiar.tools.search_history import make_search_history_tool
from familiar.tools.workspace import Workspace
from familiar.worktree import ChatWorktree, commit_changes, git, prepare, working_diff
from familiar.worktree import direct, manager
from familiar.worktree.direct import Snapshot, SnapshotError, commit_direct, commits_directly, take
from familiar.worktree.commit_message import with_trailer, write_message

MAX_HISTORY = 10
HISTORY_HEAD = 2
MAX_RESULT_CHARS = 2000
MAX_CHAT_RESULT_CHARS = 4000  # in Chat the earlier replies are the conversation ("make the second verse sadder")
MAX_TASK_CHARS = 2000
MAX_PLAN_CHARS = 4000
# Models record a plan and then rarely mark steps done (measured), so a stored plan's statuses lag the work.
STALE_STATUSES = "step statuses may be out of date: check the files for what is done"
# A task that said itself it could not be done is over; one that was cut short can be continued (H18a).
ENDED_BY_ITSELF = ("finished", "implicit_finish")
SCRATCH_LISTED = 5  # deleted scratch files named in the notice
BASELINE_GONE = ("the task it continues started from a state that is no longer recorded, so this review covers "
                 "only what changed since this task started")
REOPEN_BASE_GONE = ("The checkpoint this step was reopened at is no longer recorded, so this diff starts where "
                    "the task started: changes made before that are not in it, and the diff may include work of "
                    "other steps.")


def ended_for_good(success: bool | None, finished: float | None, reason: str) -> bool:
    """Whether a task is over with nothing left to continue: it finished, or said itself it could not be done."""
    return bool(success) or (finished is not None and reason in ENDED_BY_ITSELF)


def snapshot_bases(store: Store, folder: Path) -> dict[str, TaskRecord] | None:
    """The tasks whose review or reopen baselines a compaction of *folder*'s snapshot must keep, by id (H28, H41).

    Each chat working directly in the folder whose last task could be continued keeps that task's
    ``review_base`` and any ``reopen_base``. ``None`` while a task runs in the folder: its own start is not
    held by a ref.
    """
    git_dir = direct.snapshot_dir(folder)
    chats = {c.id for c in store.list_chats(limit=-1)
             if not c.branch and direct.snapshot_dir(Path(c.work_dir)) == git_dir}
    if any(chat_id in chats and processes.owner_alive(owner) for _, chat_id, owner in store.unfinished(False)):
        return None
    lasts = [tasks[-1] for tasks in (store.tasks(chat_id) for chat_id in chats) if tasks]
    return {last.id: last for last in lasts
            if not ended_for_good(last.success, last.finished, last.reason)
            and (last.state.get("review_base") or last.state.get("reopen_base"))}
CONTINUED_RESULT = "(not finished. The task below continues it: its notes are under \"Progress so far\".)"
_NEXT_SECTION = re.compile(r"^## Next\b.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def unfinished_result(record: TaskRecord, limit: int) -> str:
    """An unfinished task's result for the history, cut so that what comes next survives.

    Its notes say what is left near their end (or, since H19a, under ``## Next``), which a cut at *limit*
    characters from the start used to drop. With a ``## Next`` section that comes first; otherwise the head
    and the tail are kept.
    """
    text, notes = record.result.strip(), str(record.state.get("notes") or "").strip()
    if notes and notes not in text:  # a stop or an error: the result is one sentence, the record is in the notes
        text = f"{text}\n\n{notes}".strip()
    if len(text) <= limit or not notes:
        return _clip(text, limit)
    found = _NEXT_SECTION.search(text)
    if found:
        section = found.group().strip()[:limit]
        rest = (text[:found.start()] + text[found.end():]).strip()
        room = max(limit - len(section), 200)
        return f"{section}\n\n{_clip(rest, room)}"
    half = limit // 2
    return f"{text[:half]}\n[... {len(text) - 2 * half} characters omitted ...]\n{text[-half:]}"


def select_history(tasks: list[TaskRecord]) -> list[tuple[int, TaskRecord]]:
    """Keep the first ``HISTORY_HEAD`` tasks and the most recent rest, numbered from 1."""
    numbered = list(enumerate(tasks, 1))
    if len(numbered) <= MAX_HISTORY:
        return numbered
    return numbered[:HISTORY_HEAD] + numbered[-(MAX_HISTORY - HISTORY_HEAD):]


def continued_chain(tasks: list[TaskRecord], continued: str) -> set[str]:
    """The task a new one continues, and the ones that task continued: one piece of work, whose latest notes replace
    the earlier ones."""
    by_id, chain = {record.id: record for record in tasks}, set()
    while continued in by_id and continued not in chain:
        chain.add(continued)
        continued = by_id[continued].continues
    return chain


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + f"\n[... {len(text) - limit} more characters]"


def format_history(tasks: list[TaskRecord], paths: dict[str, str] | None = None,
                   result_chars: int = MAX_RESULT_CHARS, continued: str = "",
                   stopped: dict[str, str] | None = None) -> str:
    """The chat-history block that precedes a new task, or ``""`` for a new chat.

    Args:
        paths: Where each earlier attachment (by id) is in the workspace; they
            are listed, not shown again, and the model can Read them.
        result_chars: How much of each earlier result is shown.
        continued: The id of the task the new one continues: its result and plan open the new task in full,
            so the history keeps one line of it, and of the tasks it continued (``continued_chain``). Measured (H49):
            a task continued five times opened with five generations of notes, all saying to finish the same test.
    """
    if not tasks:
        return ""
    selected = select_history(tasks)
    chain = continued_chain(tasks, continued)
    parts = ["## Earlier tasks in this chat (for reference)"]
    if len(selected) < len(tasks):
        parts.append(f"({len(tasks) - len(selected)} tasks in the middle of the chat are omitted.)")
    for number, record in selected:
        status = {True: "succeeded", False: "not completed", None: "interrupted"}[record.success]
        task = _clip(record.task, MAX_TASK_CHARS)
        files = [paths[a["id"]] for a in record.attachments if paths and a.get("id") in paths]
        if files:
            task += "\nAttachments: " + ", ".join(files)
        parts.append(f"### Task {number}\n{task}")
        if record.id in chain:
            parts.append(f"### Result {number} ({status})\n{CONTINUED_RESULT}")
            continue
        result = _clip(record.result, result_chars) if record.success else unfinished_result(record, result_chars)
        parts.append(f"### Result {number} ({status})\n{result or '(no result)'}")
        if not record.success and feature("task-state") and record.state.get("plan"):
            parts.append(stopped[record.id] if stopped is not None else render_task_state(record.state))
        elif record.plan and not record.success:  # where to pick it up again ("try again" after an error)
            parts.append(f"### Plan {number} when it stopped ({STALE_STATUSES})\n{_clip(record.plan, MAX_PLAN_CHARS)}")
    return "\n\n".join(parts) + "\n\n---"


class ChatSession:
    """Runs tasks in one chat for one working directory, recording them in the store.

    With ``isolate=True`` (the default) and a git repository, every task of
    the chat runs in the chat's own worktree on branch ``la/<chat id>`` and
    ends with a commit there; the user's checkout is untouched until they
    merge. Outside a repository the tasks run directly in ``work_dir``, and a
    snapshot (``worktree/direct.py``) shows the reviewer what each one changed.
    """

    def __init__(
        self,
        registry: Registry,
        work_dir: str | Path,
        *,
        store: Store | None = None,
        chat_id: str | None = None,
        on_event: EventSink | None = None,
        isolate: bool = True,
        base: str | None = None,
        model_commit_messages: bool = True,
        attachment_store: AttachmentStore | None = None,
        review: bool = False,
        subtasks: bool = True,
        mode: str = "code",
        max_cost: float = DEFAULT_MAX_COST,
        memory_to_cloud: bool = True,
        chat_history_search: bool = False,
        chapter_sessions: bool = DEFAULT_CHAPTER_SESSIONS,
        **agent_options: Any,
    ):
        self.registry = registry
        self.work_dir = Path(work_dir).resolve()
        self.store = store or Store()
        self.attachment_store = attachment_store or AttachmentStore()
        self.chat_id = chat_id
        self.on_event = on_event
        self.isolate = isolate
        self.base = base
        self.model_commit_messages = model_commit_messages
        self.review = review  # after a successful task, have the reviewer role read the diff
        self.subtasks = subtasks  # offer the Task tool: work that would fill the context goes to a sub-agent
        # "code"; "ask": a Code agent with read-only tools that answers and changes nothing; "research": papers go
        # to readers, notes and reports are written; "auto": the task's model picks code/research/write before
        # each task starts; "write": project manuscripts; "chat": creative work in data/chat/<chat id>/
        # (agent/companion.py). Chat is a place, not a choice: its chats are all there.
        self.mode = "chat" if is_chat(self.work_dir) else mode
        if self.mode == "chat":
            self.work_dir = chat_dir().resolve()
        self.agent_options = agent_options
        self.max_cost = max_cost  # USD per task, 0: no limit (H10a); each task gets a budget of its own
        self.memory_to_cloud = memory_to_cloud
        self.chat_history_search = chat_history_search
        self.chapter_sessions = chapter_sessions
        self.agent: Agent | None = None
        self.task_id: str | None = None
        self.worktree: ChatWorktree | None = None
        self.snapshot: Snapshot | None = None  # the folder as the task found it, when there is no worktree
        self._unseen = ""  # why there is neither: the reason the task is not reviewed
        self._review_base = ""  # a continued task's review compares with where the task it continues started
        self._start_base = ""  # ...which a Continue of this task inherits (tasks.state ``review_base``)
        self._review_findings = ""  # findings whose fix has not had its second look yet (``review_findings``)
        self._baseline_gone = False  # the continued task's baseline was compacted away or deleted (H28)
        self._direct_commits = False  # a repository Familiar initialized: the task's changes are committed in place
        self._early: list[dict[str, Any]] = []  # events from before the task had an id, recorded once it has one
        self._checkpoints = False
        self._checkpoint_failed = False
        self._completed_steps: set[int] = set()
        self._checkpoint_parent = ""
        self._task_plan: list[dict[str, Any]] = []
        self._last_checkpoint = ""
        self._continued_tasks: list[str] = []

    @staticmethod
    def continuable(store: Store, chat_id: str | None, task_id: str = "") -> TaskRecord:
        """The unfinished task a new one may continue: the chat's last (or *task_id*, which must be it).

        Raises ``ValueError`` when there is none: the chat's last task finished (also by saying it could not
        be done), or is still running somewhere.
        """
        tasks = store.tasks(chat_id) if chat_id else []
        if not tasks:
            raise ValueError("there is no earlier task to continue")
        last = tasks[-1]
        if task_id and last.id != task_id:
            raise ValueError("only the chat's last task can be continued")
        if last.finished is None and processes.owner_alive(store.task_owner(last.id)):
            raise ValueError("that task is still running")
        if ended_for_good(last.success, last.finished, last.reason):
            raise ValueError("the last task ended by itself; there is nothing to continue. Send a new message instead")
        return last

    def _resume(self, record: TaskRecord) -> Resume:
        """What *record* left to continue from: its stored state, or for a crash what its events show."""
        events = None
        notes = str(record.state.get("notes") or "")
        if not notes:
            events = self.store.events(record.id)
            notes = events_digest(events)
        steers = record.state.get("steers")
        if steers is None:  # a crash stored no state: the steer events have the words
            events = self.store.events(record.id) if events is None else events
            steers = [e.get("text") for e in events if e.get("type") == "steer"]
        found = {key: record.state[key] for key in ("files", "checks") if record.state.get(key) is not None}
        resume = Resume(notes=notes, plan=record.plan, steers=[str(s) for s in steers if s], facts=found)
        if feature("handoff-decisions"):
            resume.state = {key: record.state.get(key, []) for key in ("decisions", "do_not_retry")}
        if feature("task-state") and record.state.get("plan"):
            resume.state = {**record.state, "plan": [dict(step) for step in record.state["plan"]]}
            events = self.store.events(record.id) if events is None else events
            resume.interrupted = interrupted_operation(events)
            results = {event["id"] for event in events if event["type"] == "tool_result"}
            for event in reversed(events):
                if event["type"] == "tool_call" and event["name"] == "ViewPage" and event["id"] in results:
                    name = page_check(event["args"])
                    for step in resume.state["plan"]:
                        if step["by"] == "check" and name and covers(name, step["check"]):
                            resume.page_checks.setdefault(step["check"], event["args"])
            if ref := record.state.get("last_checkpoint"):
                resume.changed = self._checkpoint([], since=ref)
        if "memory_corrections" in record.state:
            resume.state["memory_corrections"] = record.state["memory_corrections"]
        return resume

    def _capture_plan(self, steps: list[dict[str, Any]]) -> None:
        """Capture evidence once, retaining a completed step's record after later file writes."""
        previous = {step["id"]: step for step in self._task_plan}
        self._task_plan = []
        for item in steps:
            step = dict(item)
            old = previous.get(step["id"], {})
            if step["by"] == "check":
                proven = self.agent.checks.proven(step["check"], self.agent.workspace.root)
                step["evidence"] = (f"`{proven.command}` → exit {proven.exit_code}" if proven is not None
                                    else old["evidence"])
            if old.get("checkpoint"):
                step["checkpoint"] = old["checkpoint"]
            self._task_plan.append(step)

    def _task_state(self, notes: str = "") -> dict[str, Any]:
        state = {"notes": notes, "steers": list(self.agent.steers), **self.agent.facts()}
        if feature("tainted-egress") and self.taint.active:
            state["tainted"] = True
        if (self.agent.rules.has("memory-from-corrections", self.agent._state())
                and (self.agent.memory_corrections.review_issues or self.agent.memory_corrections.reminded)):
            state["memory_corrections"] = {"review_issues": self.agent.memory_corrections.review_issues,
                                           "reminded": self.agent.memory_corrections.reminded}
        if feature("handoff-decisions"):
            state.update({key: list(entries) for key, entries in self.agent.retained.items()})
        if feature("task-state"):
            state["plan"] = self._task_plan
            if self._last_checkpoint:
                state["last_checkpoint"] = self._last_checkpoint
            state.update(closure_state(Closure(
                dropped=self.agent._dropped,
                reopened=list(self.agent._reopened),
                open_findings=self._open_findings,
                unreviewed=[] if self._handed_over else self._unreviewed,
                reopen_base=self._reopen_base,
                review_rounds=self._review_rounds,
            )))
        if self._start_base:
            state["review_base"] = self._start_base
        if self._baseline_gone:
            state["baseline_unavailable"] = True  # a Continue of this one covers no more than it did
        if self._review_findings and feature("continue-review"):
            state["review_findings"] = self._review_findings
        return state

    def _stopped(self, record: TaskRecord) -> str:
        changed = self._checkpoint([], since=record.state["last_checkpoint"]) if record.state.get("last_checkpoint") else []
        return render_task_state(record.state, interrupted_operation(self.store.events(record.id)), changed)

    def steer(self, message: str, attachments: list[Attachment] | None = None) -> None:
        """Send a message (and attachments) to the running task, if any."""
        agent = self.agent
        if agent is None:
            return
        placed = place(self.attachment_store, attachments, agent.workspace.root) if attachments else []
        if placed and self.task_id is not None:
            self.store.add_task_attachments(self.task_id, [a.to_dict() for a in attachments or []])
        agent.steer(message, placed)

    def note(self, text: str) -> None:
        """Record a notice with the running task (e.g. which device steered it); kept until it has an id."""
        self._record_once_known({"type": "notice", "text": text})

    def request_stop(self) -> None:
        """Stop the running task: say so once, then set the stop event its loop and tools watch (H17b)."""
        stop = self.agent_options["stop_event"]
        if stop.is_set():
            return
        # Recorded before the event is set, so that the result of a command the stop kills comes after it.
        self._record_once_known({"type": "stop", "stage": "requested"})
        stop.set()

    def _record_once_known(self, event: dict[str, Any]) -> None:
        if self.task_id is None:
            self._early.append(event)
        else:
            self._record(event)

    def request_model(self, name: str) -> None:
        """Move the running task to model *name* from its next step."""
        if self.agent is not None:
            self.agent.request_model(name)

    def task_model(self) -> str | None:
        """The model the task is on right now; helpers left at ``auto`` follow it (``Registry.helper``)."""
        return self.agent.resolved.model.name if self.agent is not None else None

    def _live(self, event: dict[str, Any]) -> None:
        """Pass an event on without storing it with this task (a sub-agent's, stored as its own task)."""
        if self.on_event is not None:
            self.on_event(event)

    def _record(self, event: dict[str, Any]) -> None:
        if self.task_id is not None:
            self.store.record_event(self.task_id, event)
        if self.on_event is not None:
            self.on_event(event)
        if feature("task-state") and event["type"] == "plan":
            self._capture_plan(event["steps"])
        if self._checkpoints and not self._checkpoint_failed and event["type"] == "plan":
            completed = {step["id"] for step in event["steps"] if step["status"] == "completed"}
            new = self._new_completed = sorted(completed - self._completed_steps)
            self._completed_steps = completed
            if new:
                self._checkpoint(new)
        if (event["type"] == "tainted" or feature("task-state") and event["type"] in ("plan", "checkpoint", "step_review")
                or event["type"] == "rule" and event["rule"] == "memory-from-corrections"
                or feature("handoff-decisions") and event["type"] == "handoff"
                or feature("continue-review") and event["type"] == "review" and event.get("findings")):
            self.store.save_task_state(self.task_id, self.agent.plan, self._task_state())

    def _checkpoint(self, steps: list[int], *, since: str = "",
                    compare: tuple[str, str] | None = None, start: bool = False) -> list[str] | str:
        """Record steps, compare a retained checkpoint, or remove refs after a normal end."""
        if not self._checkpoints and not since:
            return []
        try:
            if start:
                self._checkpoint_parent = manager.checkpoint_start(self.worktree) if self.worktree is not None else ""
                return []
            elif compare is not None:
                return (manager.checkpoint_diff(self.worktree, *compare) if self.worktree is not None
                        else self.snapshot.checkpoint_diff(*compare))
            elif since:
                return (manager.changed_since(self.worktree, since) if self.worktree is not None
                        else direct.changed_since(self.work_dir, since))
            elif steps:
                if self.worktree is not None:
                    commit, refs = manager.checkpoint(self.worktree, self.task_id, steps, self._checkpoint_parent)
                else:
                    commit, refs = self.snapshot.checkpoint(self.task_id, steps, self._checkpoint_parent)
            elif self.worktree is not None:
                manager.delete_checkpoints(self.worktree.repo, [self.task_id, *self._continued_tasks])
            else:
                direct.delete_checkpoints(self.snapshot.work_tree, [self.task_id, *self._continued_tasks])
        except (git.GitError, SnapshotError, OSError, subprocess.TimeoutExpired) as e:
            if not since and not self._checkpoint_failed:
                self._checkpoint_failed = True
                self._record({"type": "notice", "text": f"checkpoints disabled for this task: {e}"})
            return []
        if steps:
            self._step_base, self._checkpoint_parent = self._checkpoint_parent, commit
            if feature("task-state"):
                for step in self._task_plan:
                    if step["id"] in steps:
                        step["checkpoint"] = f"refs/familiar/checkpoints/{self.task_id}/{step['id']}"
                self._last_checkpoint = refs[-1]
            self._record({"type": "checkpoint", "steps": steps, "commit": commit, "refs": refs})
        return []

    def _readable(self, sha: str) -> bool:
        """Whether the reopened step's baseline object is still readable."""
        if self.worktree is not None:
            return git.succeeds("cat-file", "-e", sha, cwd=self.worktree.path)
        return direct.has_tree(self.snapshot.work_tree, sha)

    def _hold_reopen(self, step: int, sha: str) -> None:
        try:
            if self.worktree is not None:
                manager.hold_reopen(self.worktree.repo, self.task_id, step, sha)
            else:
                direct.hold_reopen(self.snapshot.work_tree, self.task_id, step, sha)
        except (git.GitError, OSError, TimeoutError, subprocess.TimeoutExpired) as e:
            self._record({"type": "notice", "text": f"could not keep where step {step} was reopened: {e}"})

    def _release_reopen(self, step: int) -> None:
        try:
            if self.worktree is not None:
                manager.release_reopen(self.worktree.repo, self.task_id, step)
            else:
                direct.release_reopen(self.snapshot.work_tree, self.task_id, step)
        except (git.GitError, OSError, TimeoutError, subprocess.TimeoutExpired):
            pass  # a ref left over: a later compaction or chat deletion drops it

    def _drop_reopens(self, task_ids: list[str]) -> None:
        try:
            if self.worktree is not None:
                manager.delete_reopens(self.worktree.repo, task_ids)
            else:
                direct.delete_reopens(self.snapshot.work_tree, task_ids)
        except (git.GitError, OSError, TimeoutError, subprocess.TimeoutExpired):
            pass  # a ref left over: a later compaction or chat deletion drops it

    def _review_event(self, event: dict[str, Any]) -> None:
        """Both kinds of review add their tokens to the task's from the reviewer's usage events (the cost is
        the task budget's)."""
        if event["type"] == "usage":
            self._review_tokens += event["prompt_tokens"] + event["completion_tokens"]
        self._record(event)

    def _finish_unreviewed(self, ids: list[int]) -> None:
        """Tell the first task review about steps completed at finish without a step review."""
        agent = self.agent
        if (not feature("step-review") or agent.step_review == "off"
                or not self._checkpoints or self._checkpoint_failed):
            return
        self._unreviewed += [n for n in self._new_completed if n in ids and n not in self._unreviewed]

    def _step_review(self, escalation: int | None) -> StepReviewResult | None:
        agent = self.agent
        if (not feature("step-review") or agent.step_review == "off"
                or not self._checkpoints or self._checkpoint_failed):
            return None
        ids = [escalation] if escalation is not None else self._new_completed
        steps = [s for s in agent._plan.steps if s.id in ids and self._review_rounds.get(s.id, 0) < 2]
        if not steps:
            return None
        # A step its review reopened is looked at again from where that review saw it: its fix, whenever it was
        # made. Measured on a voxel-island run: the fix landed before the step was marked again, the diff since the
        # last checkpoint was empty, and the first review's finding (a page that loads blank) was never settled.
        again = ([s for s in steps if s.id in self._reopen_base or s.id in self._open_findings]
                 if escalation is None else [])
        cloud = self.registry.helper_in_cloud("reviewer", self.task_model())
        model = None
        if escalation is not None and not cloud:
            targets = [m for m in self.registry.switch_targets(agent.allow_cloud)
                       if not self.registry.providers[m.provider].is_local()]
            if not targets:
                return None
            model = targets[0].name
        elif escalation is None and agent.step_review == "auto" and (not cloud or len(agent._plan.steps) < 4):
            return None
        # Several reopened steps marked together: from the earliest of their checkpoints, so every fix is in it.
        again_ids = {s.id for s in again}
        reopened_id = next((n for n in self._reopen_base if n in again_ids), None)
        base = self._reopen_base[reopened_id] if reopened_id is not None else self._step_base
        base_gone = reopened_id is not None and not self._readable(base)
        if base_gone:
            base = self._start_base or self._own_start()
        diff = self._checkpoint([], compare=(self._checkpoint_parent, "") if escalation is not None
                                else (base, self._checkpoint_parent))
        if not diff:
            # Nothing changed since the last step was marked: the work was done under an earlier step. Not worth a
            # review of its own; the task's review is told which steps no step review read (measured: 3 of 5).
            if escalation is None:
                self._unreviewed += [s.id for s in steps if s.id not in self._unreviewed]
            return None
        if escalation is None and agent.step_review == "auto" and not again and git.changed_lines(diff) <= 40:
            return None
        selected = [c for c in agent.checks.latest()
                    if any(s.check and covers(agent.checks.spelled(c), s.check, agent.workspace.root) for s in steps)]
        checks = self._rerun_checks(selected)
        rounds = {s.id: self._review_rounds.get(s.id, 0) + 1 for s in steps}
        self._review_rounds.update(rounds)
        # What the step is judged by: its acceptance, and the check that was to prove it. Measured: in the runs
        # reviewed, all nine steps under review had no acceptance written, so the reviewer had nothing to check.
        scope = "\n".join(step_scope(s) for s in steps)
        spent = self.budget.spent
        earlier = "\n\n".join(
            f"Step {s.id}: {self._open_findings[s.id]}"
            + (f"\n{REOPEN_BASE_GONE}" if base_gone and s.id == reopened_id else "")
            for s in steps if s.id in self._open_findings
        )
        clean, findings, used_model = review_changes(
            self.registry, agent.workspace, self._original_task, diff, steps=scope,
            on_event=self._review_event, stop_event=agent.stop_event, approver=self.agent_options.get("approver"),
            task_model=self.task_model(), checks=checks, earlier=earlier, max_steps=8, model=model,
            task_budget=self.budget, task_taint=self.taint, task_sources=self.sources,
        )
        # A finding stays open until a later review of the step says it is fixed (or the task's review, shown it,
        # is clean); no verdict settles nothing. An escalation's findings count too: they went to the author.
        for step in steps:
            if clean:
                self._open_findings.pop(step.id, None)
                if step.id in self._reopen_base:
                    self._reopen_base.pop(step.id)
                    self._release_reopen(step.id)
            elif clean is False:
                self._open_findings[step.id] = findings
                if escalation is None and rounds[step.id] == 1:  # reopened: its next review starts from here
                    self._reopen_base[step.id] = self._checkpoint_parent
                    self._hold_reopen(step.id, self._checkpoint_parent)
        self._record({"type": "step_review", "steps": list(rounds), "model": used_model, "clean": clean,
                      "findings": findings, "round": max(rounds.values()), "escalation": escalation is not None,
                      "cost": self.budget.spent - spent})
        return StepReviewResult(rounds, clean, findings)

    def _workspace(self) -> tuple[Workspace, str | None, dict[str, Any] | None]:
        """Where the agent works: the chat's worktree, or the user's directory.

        Returns the workspace, the system prompt's git note, and the event describing the choice.
        """
        if self.mode == "chat":  # each Chat chat has a folder of its own for its stories, charts and pictures
            folder = self.work_dir / self.chat_id
            folder.mkdir(parents=True, exist_ok=True)
            return Workspace(folder), None, None
        if is_scratch(self.work_dir):
            # Our own folder: no project, no branches (and never a worktree of the user's home repo).
            return Workspace(self.work_dir), SCRATCH_NOTE, None
        place = self._place()
        if place == "folder" or (place == "" and not self.isolate):
            return Workspace(self.work_dir), None, None
        prepared = prepare(self.work_dir, self.chat_id, base=self.base)
        self.worktree = prepared.worktree
        if self.worktree is None:
            return Workspace(self.work_dir), None, {"type": "notice", "text": f"working directly in {self.work_dir}: {prepared.reason}"}
        wt = self.worktree
        self.store.set_chat_branch(self.chat_id, wt.branch, wt.base)
        workspace = Workspace(wt.work_dir, venv_roots=[self.work_dir, wt.repo], protected_roots=[wt.repo])
        event = {
            "type": "worktree", "branch": wt.branch, "base": wt.base, "path": str(wt.path),
            "created": prepared.created, "restored": prepared.restored,
            "carries_user_changes": wt.carries_user_changes,
        }
        return workspace, worktree_note(wt.branch, wt.base), event

    def _place(self) -> str:
        """Where the chat's first task put it: "branch", "folder", or "" for a chat with no task yet.

        Its later tasks stay there, whatever the page asks for now: a folder that became a repository since
        (Initialize Git) does not move the chat onto a branch, and a repository whose new sessions were set to
        work on the checked-out branch (H30) does not move a chat off its own.
        """
        record = self.store.chat(self.chat_id) if self.chat_id else None
        if record is None or not self.store.tasks(self.chat_id):
            return ""
        return "branch" if record.branch else "folder"

    def _take_snapshot(self, root: Path) -> None:
        """Without a worktree, record the folder now, so the review (and a direct commit) sees this task's changes."""
        self.snapshot, self._unseen, self._direct_commits = None, "", False
        if self.worktree is not None or self.mode in ("chat", "ask"):  # Ask changes nothing: nothing to compare
            return
        self._direct_commits = not is_scratch(root) and commits_directly(root)
        if not (self.review or self._direct_commits or self._checkpoints):
            return
        bases: dict[str, TaskRecord] = {}

        def keep() -> dict[str, str] | None:
            found = snapshot_bases(self.store, root)
            if found is None:
                return None
            bases.update(found)
            return {task_id: str(record.state.get("review_base") or "") for task_id, record in found.items()}

        try:
            self.snapshot = take(root, keep=keep)
        except SnapshotError as e:
            self._unseen = str(e)
            self._checkpoints = False
            return
        for task_id in self.snapshot.lost:  # said once, where a Continue of it reads it (``baseline_unavailable``)
            record = bases[task_id]
            state = {key: value for key, value in record.state.items() if key != "review_base"}
            self.store.save_task_state(task_id, record.plan, {**state, "baseline_unavailable": True})
        if self.snapshot.compacted is not None:
            before, after = self.snapshot.compacted
            self._early.append({"type": "notice", "text": "compacted this folder's private snapshot: "
                                f"{before / 1e6:.1f} MB → {after / 1e6:.1f} MB"})

    def _hold_base(self, continues: str) -> None:
        """Keep this task's review baseline in the folder's snapshot through compactions, then let go of the
        continued task's: the successor holds the same tree first, so there is no moment nobody does (H28)."""
        if self.snapshot is None:
            return  # on a chat branch the baseline is a commit of the branch
        try:
            if not direct.hold_base(self.snapshot.work_tree, self.task_id, self._start_base):
                self._baseline_gone = True
            if continues:
                direct.release_bases(self.snapshot.work_tree, [continues])
        except (git.GitError, OSError, TimeoutError, subprocess.TimeoutExpired) as e:
            self._record({"type": "notice", "text": f"could not keep this task's review baseline: {e}"})

    def _release_base(self) -> None:
        """A task that cannot be continued needs its baseline no more."""
        if self.snapshot is None:
            return
        try:
            direct.release_bases(self.snapshot.work_tree, [self.task_id])
        except (git.GitError, OSError, TimeoutError, subprocess.TimeoutExpired):
            pass  # a ref left over: the next compaction drops it (``snapshot_bases``)

    def _own_start(self) -> str:
        """The commit (chat branch) or snapshot tree this task starts from, for a later Continue's review."""
        try:
            if self.worktree is not None:
                return git.head(self.worktree.path)
        except (git.GitError, OSError):
            return ""
        return self.snapshot.tree if self.snapshot is not None else ""

    @staticmethod
    def _start_changed(changed: Callable[[], list[str]]) -> list[str]:
        try:
            return changed()
        except (git.GitError, OSError, subprocess.TimeoutExpired):
            return []

    @staticmethod
    def _start_read(read: Callable[[str], tuple[bytes, bool] | None], relative: str) -> tuple[bytes, bool] | None:
        try:
            return read(relative)
        except (git.GitError, OSError, subprocess.TimeoutExpired):
            return b"", True

    def _task_start(self) -> escapes.TaskStart | None:
        base = self._start_base
        if not base or self._baseline_gone:
            return None
        worktree = self.worktree
        if worktree is not None:
            directory = worktree.path
            # Git returns paths from the repository root, which can be above the task's workspace.
            prefix = f"{worktree.subdir}/" if worktree.subdir else ""

            def changed() -> list[str]:
                return [path.removeprefix(prefix) for path in manager.changed_paths(worktree, base)
                        if path.startswith(prefix)]

            def read(relative: str) -> tuple[bytes, bool] | None:
                return git.blob(rev=base, path=prefix + relative, cwd=directory, limit=escapes.START_LIMIT)
        else:
            snapshot = self.snapshot
            if snapshot is None:
                return None  # a Continue can inherit a review base with snapshots disabled for this run
            directory = snapshot.work_tree

            def changed() -> list[str]:
                return direct.changed_paths(directory, base)

            def read(relative: str) -> tuple[bytes, bool] | None:
                return direct.blob(directory, base, relative, escapes.START_LIMIT)

        return escapes.TaskStart(partial(self._start_changed, changed), partial(self._start_read, read))

    def _changes(self) -> str | None:
        """What this task (and the task it continues) changed and has not committed, or ``None`` when unseen."""
        try:
            if self.worktree is not None:
                if not (self.worktree.path / ".git").exists():  # working_diff would say "" (nothing changed)
                    self._unseen = f"the chat's worktree {self.worktree.path} is missing"
                    return None
                return working_diff(self.worktree, base=self._review_base)
            if self.snapshot is None:
                return None
            return self.snapshot.diff(base=self._review_base)
        except (SnapshotError, git.GitError, OSError) as e:
            self._unseen = str(e)
            return None

    def _reviewed(self, task: str, result: AgentResult) -> AgentResult:
        """Let the reviewer read what this task changed, have the author fix what it finds, and look once more.

        The second look reads the fixed change with the earlier findings, so a finding answered by weakening
        a test is caught; what it still finds is reported, not fixed again. Runs before the commit, so the
        fix lands in the same commit as the work.
        """
        # A continued task whose earlier run was fixing review findings when it stopped: this is that second look.
        earlier = self._review_findings
        for round_ in (2,) if earlier else (1, 2):
            diff = self._changes()
            if not diff or not diff.strip():
                # Said either way, so the page shows "not reviewed" rather than nothing (invariant 62).
                skipped = ((self._unseen or "this task's changes cannot be seen") if diff is None
                           else "this task changed no files" if round_ == 1 else "no changes are left to review")
                self._review_record({"type": "review", "skipped": skipped, "model": "", "clean": False,
                                     "findings": "", "round": round_})
                return result
            checks = self._rerun_checks()
            # Every round gets the findings open now (a step review in the fix pass may add one); the steps no step
            # review read only the first, which reads the whole change.
            carried, left = self._carried(unreviewed=round_ == 1)
            clean, findings, model = review_changes(
                self.registry, self.agent.workspace, task, diff, on_event=self._review_event,
                stop_event=self.agent.stop_event, approver=self.agent_options.get("approver"),
                task_model=self.task_model(), earlier=earlier, checks=checks, carried=carried,
                task_budget=self.budget, task_taint=self.taint, task_sources=self.sources,
            )
            if clean:  # it read these findings with the rest and found nothing left; only these
                for step_id in left.get("carried", {}).get("open", []):
                    self._open_findings.pop(step_id, None)
                    if step_id in self._reopen_base:
                        self._reopen_base.pop(step_id)
                        self._release_reopen(step_id)
            if clean is not None and left.get("carried", {}).get("unreviewed"):
                self._handed_over = True
            if clean is None:
                self._review_record({"type": "review", "skipped": findings, "model": model, "clean": False,
                                     "findings": "", "round": round_, **left})
                return result
            # A regression the fix introduced gets one more pass, unreviewed: measured, a one-line slip in a fix
            # (a click() that stopped returning its Promise) was otherwise handed over as a known defect.
            regression = round_ == 2 and not clean and REGRESSION_MARK in findings
            if not clean:
                self.agent.memory_corrections.review(findings)
            # Kept until the second look: a fix pass that stops (the step limit, a crash) leaves them to a Continue.
            self._review_findings = findings if round_ == 1 and not clean else ""
            self._review_record({"type": "review", "model": model, "clean": clean, "findings": findings,
                                 "round": round_, **({"fix_again": True} if regression else {}), **left})
            if clean or self.agent.stop_event.is_set():
                if clean and round_ == 2:
                    result.summary += f"\n\n**{model} checked the fix: no problems left.**"
                return result
            if round_ == 2 and not regression:
                result.summary += f"\n\n**{model} checked the fix and still found:**\n{findings}"
                return result
            if regression:
                fixed = self.agent.run(FIX_REGRESSION_TASK.format(task=task, findings=findings))
                return self._merged(result, fixed, f"**{model} checked the fix and found it broke something:**\n"
                                    f"{findings}", f"**Then fixed:**\n{fixed.summary}\n\n"
                                    "_This last fix was not reviewed again._")
            fixed = self.agent.run(FIX_TASK.format(task=task, findings=findings))
            result = self._merged(result, fixed, f"---\n**{model} reviewed this and found:**\n{findings}",
                                  f"**Then fixed:**\n{fixed.summary}")
            if not fixed.success or self.agent.stop_event.is_set():
                return result
            earlier = findings
        return result

    def _carried(self, unreviewed: bool = True) -> tuple[str, dict[str, Any]]:
        """What the step reviews leave to the task's review, as text for it and as step ids for its event."""
        if not (self._unreviewed or self._open_findings):
            return "", {}
        plan = self.agent._plan
        steps = {s.id: s for s in plan.steps} if plan is not None else {}
        unseen = [n for n in self._unreviewed if n in steps and n not in self._open_findings] if unreviewed else []
        open_ = list(self._open_findings)
        items = [CARRIED_UNREVIEWED.format(step=step_scope(steps[n])) for n in unseen]
        items += [
            CARRIED_OPEN.format(
                step=step_scope(steps[n]) if n in steps else CARRIED_GONE_STEP.format(id=n),
                findings=self._open_findings[n],
            )
            for n in open_
        ]
        if not items:
            return "", {}
        return CARRIED.format(items="\n\n".join(items)), {"carried": {"unreviewed": unseen, "open": open_}}

    def _review_record(self, event: dict[str, Any]) -> None:
        if self._baseline_gone:
            event["incomplete"] = BASELINE_GONE
        self._record(event)

    @staticmethod
    def _merged(result: AgentResult, fixed: AgentResult, *parts: str) -> AgentResult:
        """The fix pass's result, carrying what came before it: the summaries in order, and the totals.

        Not the cost: the task's is its budget's (``run``).
        """
        fixed.summary = "\n\n".join([result.summary, *parts])
        fixed.steps += result.steps
        fixed.total_tokens += result.total_tokens
        fixed.elapsed += result.elapsed
        return fixed

    def _rerun_checks(self, checks=None) -> str:
        """Run the author's checks again for the reviewer, who cannot run them itself (it has no shell)."""
        if not self.agent.checks.latest():
            return ""
        with KeptFiles(self.agent.workspace.root) as kept:
            runs, count, failed = self.agent.checks.rerun(self.agent.workspace, self.agent.stop_event, checks=checks)
        if kept.note():
            self._record({"type": "notice", "text": kept.note()})
        if count:
            self._record({"type": "checks_rerun", "output": runs, "count": count, "failed": failed})
        return runs

    def _commit(self, task: str, result: AgentResult, root: Path) -> None:
        """Commit what the task changed on the chat's branch, or in place in a repository Familiar initialized."""
        if self.worktree is None and not (self._direct_commits and self.snapshot is not None):
            return
        registry = self.registry if self.model_commit_messages else None

        def message_for(diff: str) -> str:
            return with_trailer(write_message(registry, task, diff, task_model=self.task_model()), task,
                                result.summary)

        if self.worktree is None:
            self._commit_direct(root, message_for)
            return
        committed = commit_changes(self.worktree, message_for)
        if committed is not None:
            self._record({"type": "task_committed", "branch": self.worktree.branch, "commit": committed[0],
                          "subject": committed[1]})

    def _commit_direct(self, root: Path, message_for) -> None:
        """Commit only the files this task changed, on whatever branch the user has checked out."""
        try:
            committed = commit_direct(root, self.snapshot.changed_paths(), message_for, self.snapshot.diff())
        except (SnapshotError, git.GitError, OSError) as e:
            self._record({"type": "notice", "text": f"could not commit this task's changes: {e}"})
            return
        if committed is not None:
            self._record({"type": "task_committed", "branch": git.current_branch(root) or "HEAD",
                          "commit": committed[0], "subject": committed[1]})

    def _place_attachments(self, root: Path, earlier: list[TaskRecord],
                           attachments: list[Attachment]) -> tuple[dict[str, str], list[Placed]]:
        """Put the chat's attachments into the workspace: earlier tasks' (referenced) and this task's (shown).

        Returns where each earlier attachment is, by id, and this task's placed attachments.
        """
        previous: list[Attachment] = []
        for record in earlier:
            for meta in record.attachments:
                try:
                    previous.append(self.attachment_store.get(meta.get("id", "")))
                except KeyError:
                    continue  # removed from the store; the history still names the task
        if not previous and not attachments:
            return {}, []
        placed = place(self.attachment_store, previous + attachments, root, inline={a.id for a in attachments})
        paths = {p.attachment.id: p.path for p in placed[:len(previous)]}
        return paths, placed[len(previous):]

    def run(self, task: str, attachments: list[Attachment] | None = None, continues: str = "") -> AgentResult:
        """Run *task* (with files the user attached) using this chat's history, and store the outcome.

        With *continues* (the id of the chat's last task, which ended unfinished) the new task is that task
        again, by its own text whatever *task* says, and opens with what it left: its complete notes, its
        plan and what the user said while it ran (H18a).
        """
        attachments = attachments or []
        resume, continued = None, None
        if continues:
            continued = self.continuable(self.store, self.chat_id, continues)
            task = continued.task
        if self.chat_id is None:
            self.chat_id = self.store.new_chat(self.work_dir, title=task.strip().splitlines()[0][:80] if task.strip() else "")
        earlier = self.store.tasks(self.chat_id)
        workspace, git_note, workspace_event = self._workspace()
        resume = self._resume(continued) if continued is not None else None
        self._task_plan = resume.state.get("plan", []) if resume is not None else []
        self._last_checkpoint = resume.state.get("last_checkpoint", "") if resume is not None else ""
        self._continued_tasks = []
        if continues and feature("task-state"):
            self._continued_tasks = list(dict.fromkeys([continues, *(step["checkpoint"].split("/")[-2]
                for step in self._task_plan if step.get("checkpoint"))]))
        paths, placed = self._place_attachments(workspace.root, earlier, attachments)
        chain = continued_chain(earlier, continues)
        stopped = ({record.id: self._stopped(record) for _, record in select_history(earlier)
                    if not record.success and record.id not in chain and record.state.get("plan")}
                   if feature("task-state") else None)
        history = format_history(earlier, paths,
                                 MAX_CHAT_RESULT_CHARS if self.mode == "chat" else MAX_RESULT_CHARS,
                                 continued=continues, stopped=stopped)
        mode, auto_mode = self.mode, None
        if mode == "auto" and continued is not None and continued.mode:
            mode = continued.mode  # the same task: the mode Auto chose for it then
        if mode == "auto":
            previous = next((record for record in reversed(earlier) if record.mode), None)
            choice = choose_mode(self.registry, workspace.root, task, attachments=attachments,
                                 role=self.agent_options.get("role", "main"), model=self.agent_options.get("model"),
                                 previous=previous.mode if previous else "", previous_task=previous.task if previous else "",
                                 stop_event=self.agent_options.get("stop_event"))
            mode, auto_mode = choice.mode, choice.to_event()
        if mode == "code" and earlier and not continues and continued is None and feature("follow-up-intent"):
            history += "\n\n" + FOLLOW_UP_INTENT  # a question or an idea is answered, not built (prompts.py)
        ask = mode == "ask"  # the user wants an answer: Code's prompt with read-only tools, and no review
        if ask:
            history = f"{history}\n\n{ASK_MODE}" if history else ASK_MODE
        self._checkpoints = mode == "code" and feature("checkpoints")
        self._checkpoint_failed = False
        self._completed_steps = {step["id"] for step in self._task_plan if step["status"] == "completed"}
        self._checkpoint_parent = ""
        self._new_completed, self._step_base = [], ""
        closure = read_closure(continued.state) if continued is not None and feature("task-state") else Closure()
        self._review_rounds = closure.review_rounds.copy()
        self._reopen_base = closure.reopen_base.copy()  # step id → the checkpoint its review found problems in
        # step id → what its review found, until a review that was shown it says clean; kept across a Continue
        self._open_findings = closure.open_findings.copy()
        # Steps marked with nothing changed since the step before, so no step review of their own: owed to the task
        # review, also when it comes after a Continue.
        self._unreviewed = closure.unreviewed.copy()
        self._handed_over = False  # a task review gave a verdict with those steps in front of it
        self._review_tokens = 0
        # One budget for the task: its sub-agents and reviewers spend from it too. FAMILIAR_RULES without
        # ``budget`` leaves it without a limit.
        self.budget = Budget(self.max_cost if feature("budget") else 0.0)
        self.taint = Taint(lambda kind, **data: self._record({"type": kind, **data}))
        self.sources = WebSources()
        self._original_task = task
        self._take_snapshot(workspace.root)
        # A continued task reviews from where the task it continues started: that task's work is already in
        # this one's starting point (committed on the chat branch, or in the folder the snapshot just recorded).
        self._baseline_gone = False
        if feature("continue-review"):
            state = continued.state if continued is not None else {}
            self._review_base = str(state.get("review_base") or "")
            # A baseline a compaction could not keep (or a deleted snapshot directory): the review falls back to
            # this task's own start and says its scope is incomplete, instead of failing to read a diff.
            self._baseline_gone = bool(state.get("baseline_unavailable"))
            if (self._review_base and self.snapshot is not None
                    and not direct.has_tree(self.snapshot.work_tree, self._review_base)):
                self._review_base, self._baseline_gone = "", True
            self._start_base = self._review_base or self._own_start()
            self._review_findings = str(state.get("review_findings") or "")
        else:
            self._review_base = self._start_base = self._review_findings = ""
        # Take project context once per task, from the user's folder. Handoffs reuse this same history.
        memory = task_memory(None if mode == "chat" else self.work_dir, self.memory_to_cloud) if feature("user-memory") else None
        known = [memory.local if memory is not None else (
                     user_memory_block() if mode != "chat" and feature("memory-types") else ""),
                 memory_block(self.work_dir) if memory is None and mode != "chat" else "",
                 other_sessions(self.store, self.work_dir, self.chat_id)
                 if mode != "chat" and feature("other-sessions") else "",
                 documents_index(workspace.root) if mode == "research" and feature("document-list") else "",
                 notes_index(workspace.root) if mode == "research" else ""]
        history = "\n\n".join(part for part in (*known, history) if part)
        delegate = None
        # Not for Ask: on one local GPU a sub-agent re-reads what the task already read and is no faster. Measured
        # in 24 Ask runs: 3 of the 4 that delegated hit the probe's step cap, all 20 that did not answered.
        if self.subtasks and mode in ("code", "research"):
            delegate = make_delegate(
                self.registry, workspace, self.store, self.chat_id, lambda: self.task_id, self._record,
                approver=self.agent_options.get("approver"), stop_event=self.agent_options.get("stop_event"),
                git_note=git_note, task_model=self.task_model, live=self._live,
                edit_diagnostics=self.agent_options.get("edit_diagnostics", True),
                web=self.agent_options.get("web"), task_budget=self.budget,
                task_taint=self.taint, task_sources=self.sources,
            )
        reader = None
        if mode == "research":  # readers are what research mode is: they do not depend on the Task switch
            reader = make_reader(self.registry, workspace, self.store, self.chat_id, lambda: self.task_id,
                                 self._record, role=reader_role(self.registry),
                                 stop_event=self.agent_options.get("stop_event"), task_model=self.task_model,
                                 live=self._live, task_budget=self.budget, task_taint=self.taint, task_sources=self.sources)
        options = dict(self.agent_options)
        if ask:
            options["read_only"] = True
        if options.get("effort") is None and options.get("thinking") is None and earlier:
            saved = self.store.settings().get(f"effort:{self.chat_id}") or earlier[-1].effort
            if saved:
                target = self.registry.resolve(options.get("role", "main"), options.get("model")).model
                options["effort"] = closest_effort(target, saved)
        self.agent = Agent(self.registry, workspace, git_note=git_note, on_event=self._record,
                           delegate=delegate, reader=reader, step_reviewer=self._step_review if mode == "code" else None,
                           step_unreviewed=self._finish_unreviewed if mode == "code" else None,
                           mode="code" if ask else mode, ask=ask, auto_mode=auto_mode, task_budget=self.budget, task_taint=self.taint, task_sources=self.sources,
                           task_start=self._task_start(),
                           memory=memory, memory_root=self.work_dir,
                           chapter_sessions=self.chapter_sessions,
                           search_history=make_search_history_tool(self.store, self.work_dir, lambda: self.task_id)
                           if feature("search-history") and (mode != "chat" or self.chat_history_search) else None,
                           **options)
        self.agent.user_task = task  # what the user wrote, for the memories saved without a Keep (H32)
        # Facts and pointers saved like preferences, unless the user turned it off (Settings, New tasks).
        self.agent.memory_auto_keep = self.store.settings().get("memory_auto_keep") is not False
        self.store.save_settings({f"effort:{self.chat_id}": self.agent.effort})
        self.task_id = self.store.add_task(self.chat_id, task, self.agent.resolved.model.name, self.work_dir,
                                           attachments=[a.to_dict() for a in attachments], mode=mode,
                                           effort=self.agent.effort, continues=continues)
        record = {"type": "task_record", "chat_id": self.chat_id, "task_id": self.task_id,
                  **({"continues": continues} if continues else {})}
        if mode != "chat":
            root = workspace.root
            if self.worktree is not None:
                place = {"kind": "branch", "where": self.worktree.branch, "commits": "chat-branch"}
            elif self._direct_commits and self.snapshot is not None:
                place = {"kind": "folder", "where": git.current_branch(root) or str(root), "commits": "current-branch"}
            else:
                place = {"kind": "folder", "where": str(root), "commits": "none"}
            record["work_place"] = place
        self._record(record)
        if self._start_base:
            # Save everything the previous task left so a Continue killed before its first event-driven save can
            # resume from the same state. Start with resume.steers and include new steers when an event saves state.
            start_plan, start_state = "", {}
            if continued is not None:
                start_plan = continued.plan
                start_state = {**continued.state, "notes": resume.notes, "steers": resume.steers}
                for key in ("review_base", "review_findings", "baseline_unavailable"):
                    start_state.pop(key, None)
            self.store.save_task_state(self.task_id, start_plan, {
                **start_state,
                "review_base": self._start_base,
                **({"review_findings": self._review_findings} if self._review_findings else {}),
                **({"baseline_unavailable": True} if self._baseline_gone else {})})
            self._hold_base(continues)
        if continues and self._checkpoints:
            for step, sha in self._reopen_base.items():
                if self._readable(sha):
                    self._hold_reopen(step, sha)
            self._drop_reopens([continues])
        if feature("tainted-egress") and continued is not None and continued.state.get("tainted", False):
            origin = next(event for event in self.store.events(continued.id) if event["type"] == "tainted")
            self.taint.mark(origin["tool"], origin["source"])
        if continues:
            self._record({"type": "notice", "text": "continuing the earlier task from what it left: "
                          + (f"its notes ({len(resume.notes):,} characters)" if resume.notes else "no notes")
                          + (", its plan" if resume.plan else "")
                          + (f", {len(resume.steers)} message(s) you sent meanwhile" if resume.steers else "")})
        for event in self._early:
            self._record(event)
        self._early = []
        # Every command of this task (and of its sub-agents, which share the Background) carries these, so its
        # processes can be listed and stopped by task, chat or folder (familiar/processes.py).
        workspace.background.labels.update(process_labels(self.task_id, self.chat_id, str(self.work_dir)))
        if workspace_event is not None:
            self._record(workspace_event)
        # The run's own settings, beside task_start's harness and model: what a later comparison needs to know.
        self._record({"type": "run_config", "review": self.review and mode not in ("write", "chat", "ask"),
                      "isolate": self.isolate, "branch": self.worktree is not None,
                      "direct_commits": self._direct_commits, "snapshot": self.snapshot is not None,
                      "subtasks": delegate is not None, "max_steps": self.agent.max_steps,
                      "max_sessions": self.agent.max_sessions})
        self._checkpoint([], start=True)
        # Working directly in the folder, the program deletes the scratch files the task adds to ./tmp (H7).
        scratch = Scratch.take(workspace.root) if self.worktree is None and feature("scratch-cleanup") else None
        try:
            result = self.agent.run(task, chat_context=history, attachments=placed, resume=resume)
            if self.review and result.success and mode not in ("write", "ask"):
                result = self._reviewed(task, result)
        except BaseException:
            self._halt(workspace)
            self.store.finish_task(self.task_id, success=False, result="Task interrupted.", reason="interrupted",
                                   plan=self.agent.plan, state=(self._task_state() if feature("task-state") or feature("handoff-decisions") or feature("tainted-egress")
                                                               or self.agent.rules.has("memory-from-corrections", self.agent._state())
                                                              else {"steers": list(self.agent.steers)}))
            self._saved()
            raise
        self._halt(workspace)
        # The verdict is the task's, taken when it ends: a review's reruns and its fix pass came after the first finish.
        self.agent.judge(result)
        if self._open_findings and result.verdict == VERIFIED:
            # Its checks pass, but a step review found a problem no later review saw fixed: the checks passed
            # before that review too (measured: `npm ls three` passed with a page that loaded blank).
            result.verdict = UNVERIFIED
            self._record({"type": "notice", "text": "not verified: what the review of step(s) "
                          + ", ".join(map(str, self._open_findings)) + " found was not seen fixed by a later review"})
        if self._unreviewed and not self._handed_over:
            # No task review read them with a verdict: say which steps nobody but the author read.
            self._record({"type": "notice", "text": "no step review read step(s) "
                          + ", ".join(map(str, self._unreviewed)) + ": their work was done under earlier steps"})
        self.agent.task_end(result)  # the user's task_end hooks (H12), with the task's verdict
        if scratch is not None and (result.success or result.reason in ENDED_BY_ITSELF):  # kept for a Continue
            removed = scratch.clean()
            if removed:
                shown = ", ".join(removed[:SCRATCH_LISTED]) + (", …" if len(removed) > SCRATCH_LISTED else "")
                self._record({"type": "notice", "text": f"deleted {len(removed)} scratch file(s) this task "
                                                          f"made in ./tmp: {shown}"})
        result.cost = self.budget.spent  # the main agent's runs, its sub-agents and its reviews
        result.total_tokens += self._review_tokens
        self._commit(task, result, workspace.root)
        self._checkpoint([])
        if ended_for_good(result.success, 0.0, result.reason):
            self._release_base()
            if self._checkpoints:
                self._drop_reopens([self.task_id])
        self.store.finish_task(
            self.task_id, success=result.success, result=result.summary, reason=result.reason,
            steps=result.steps, sessions=result.sessions, total_tokens=result.total_tokens,
            elapsed=result.elapsed, cost=result.cost, plan=result.plan, verdict=result.verdict,
            # Only an unfinished task leaves something to continue from; the notes are complete here.
            state=None if result.success else self._task_state(result.notes),
        )
        if result.reason == "finished" and feature("memory-types"):
            added = remember(self.work_dir, result.memories)
            if added:
                self._record({"type": "remembered", "items": added})
        self._saved()
        return result

    def _halt(self, workspace: Workspace) -> None:
        """Close the agent and end what its commands left running; after a stop request, say it has halted."""
        self.agent.close()
        if workspace.background.stop():
            # The model is told to stop what it started; when it forgets, its dev server would
            # otherwise hold the port until the user found it.
            self._record({"type": "notice", "text": "stopped the processes this task's commands "
                                                    "left running in the background"})
        if self.agent.stop_event.is_set():
            call = interrupted_call(self.store.events(self.task_id))
            self._record({"type": "stop", "stage": "halted",
                          "interrupted": {"id": call["id"], "name": call["name"]} if call else None})

    def _saved(self) -> None:
        """After a stop request, say the task's record (its state and checkpoints) is written."""
        if not self.agent.stop_event.is_set():
            return
        try:
            self.continuable(self.store, self.chat_id, self.task_id)
            continuable = True
        except ValueError:  # how continuable() says no
            continuable = False
        self._record({"type": "stop", "stage": "saved", "continuable": continuable})
