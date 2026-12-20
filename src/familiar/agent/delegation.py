"""Running a sub-agent for a task, and keeping its transcript.

The caller only ever sees the sub-agent's report. Everything it did is stored as
a task of its own (``parent_id`` points at the caller's task), so the work can be
traced later without any of it sitting in the caller's context. In practice
``git diff`` answers "what changed" and this transcript answers "why".
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from familiar.agent.budget import Budget
from familiar.agent.taint import Taint, WebSources
from familiar.agent.loop import Agent, EventSink
from familiar.agent.research import READER_STEPS, Reader, ReaderReport
from familiar.agent.subtask import MAX_SUBTASK_STEPS, SUBAGENT_ROLE, SUBTASK_PROMPT
from familiar.models.registry import Registry
from familiar.store import Store
from familiar.tools.shell import Approver
from familiar.tools.web import WebSettings
from familiar.tools.workspace import Workspace

HEADLINE_CHARS = 72


def _headline(instructions: str) -> str:
    """A short name for the sub-task, for task lists and the UI card.

    Instructions start with an order ("Read these 6 files and report ..."), not
    a title, so this is a clipped first line: the card shows the instructions in
    full when you open it.
    """
    first = " ".join(instructions.strip().splitlines()[0].split()) if instructions.strip() else "sub-task"
    return first if len(first) <= HEADLINE_CHARS else first[: HEADLINE_CHARS - 1].rstrip(" ,.;:") + "…"


def _own_workspace(parent: Workspace) -> Workspace:
    """The same directory and the same rules, but its own read-before-edit record.

    Every session starts by forgetting what it read, so sharing the object would
    make a sub-task wipe the caller's record and force it to Read again files it
    still has in its conversation. Anything the sub-agent does change is still
    caught: ``staleness`` compares the content hash, not just the fact of a read.
    """
    return Workspace(parent.root, venv_roots=parent.venv_roots, protected_roots=parent.protected_roots,
                     hidden_env=parent.hidden_env, background=parent.background, read_roots=parent.read_roots,
                     _pinned_venv=parent._pinned_venv, _venv_locked=parent._venv_locked,
                     _initial_venvs=parent._initial_venvs)


def make_delegate(
    registry: Registry,
    workspace: Workspace,
    store: Store,
    chat_id: str,
    parent_task_id: Callable[[], str | None],
    on_event: EventSink,
    *,
    role: str = SUBAGENT_ROLE,
    approver: Approver | None = None,
    stop_event: threading.Event | None = None,
    git_note: str | None = None,
    task_model: Callable[[], str | None] = lambda: None,
    live: EventSink | None = None,
    edit_diagnostics: bool = True,
    web: WebSettings | None = None,
    task_budget: Budget,
    task_taint: Taint,
    task_sources: WebSources,
) -> Callable[[str, bool, int], str]:
    """Build the callable behind the Task tool.

    Args:
        task_model: The caller's model at the moment it delegates (it can switch mid-task);
            see ``Registry.helper`` for when the sub-agent follows it.
        live: Where the sub-agent's own events go as they happen (``run_child``).
        edit_diagnostics: The user's setting, which a sub-agent that edits follows too (H4).
        task_budget: The caller's task budget, which the sub-agent spends from too (H10a).
    """

    def delegate(instructions: str, read_only: bool, budget: int) -> str:
        result = run_child(
            registry, workspace, store, chat_id, parent_task_id(), on_event, role=role, task_model=task_model(),
            recorded=instructions, opening=SUBTASK_PROMPT.format(instructions=instructions),
            headline=_headline(instructions), read_only=read_only, budget=budget, max_steps=MAX_SUBTASK_STEPS,
            approver=approver, stop_event=stop_event, git_note=git_note, live=live, edit_diagnostics=edit_diagnostics,
            web=web, task_budget=task_budget, task_taint=task_taint, task_sources=task_sources,
        )
        if isinstance(result, Exception):
            return f"The sub-agent failed: {result}. Do this yourself."
        verdict = "reports" if result.success else f"did not finish ({result.reason}) and reports"
        return (f"The sub-agent {verdict}:\n\n{result.summary}\n\n"
                f"[it used {result.steps} step(s) and {result.total_tokens:,} tokens of its own context]")

    return delegate


def make_reader(
    registry: Registry,
    workspace: Workspace,
    store: Store,
    chat_id: str,
    parent_task_id: Callable[[], str | None],
    on_event: EventSink,
    *,
    role: str = SUBAGENT_ROLE,
    stop_event: threading.Event | None = None,
    task_model: Callable[[], str | None] = lambda: None,
    live: EventSink | None = None,
    task_budget: Budget,
    task_taint: Taint,
    task_sources: WebSources,
) -> Reader:
    """Build the callable behind ReadPaper: one read-only reader per document (or part of one).

    A reader is a sub-agent in ``reader`` mode: its system prompt is the same everywhere, its
    tools are Read and Grep, and its first message holds the question and the document's text.
    """

    def read(document: str, question: str, opening: str, headline: str, budget: int) -> ReaderReport:
        result = run_child(
            registry, workspace, store, chat_id, parent_task_id(), on_event, role=role, task_model=task_model(),
            recorded=f"{headline}: {question}", opening=opening, headline=headline, read_only=True, budget=budget,
            max_steps=READER_STEPS, stop_event=stop_event, mode="reader", skills=[], document=document, live=live,
            task_budget=task_budget, task_taint=task_taint, task_sources=task_sources,
        )
        if isinstance(result, Exception):
            return ReaderReport(False, f"(the reader failed: {result})", 0, 0, "")
        return ReaderReport(result.success, result.summary, result.steps, result.total_tokens, result.model)

    return read


@dataclass
class _ChildResult:
    success: bool
    summary: str
    reason: str
    steps: int
    total_tokens: int
    model: str


def run_child(
    registry: Registry, workspace: Workspace, store: Store, chat_id: str, parent_id: str | None,
    on_event: EventSink, *, role: str, task_model: str | None, recorded: str, opening: str, headline: str,
    read_only: bool, budget: int, max_steps: int, approver: Approver | None = None,
    stop_event: threading.Event | None = None, git_note: str | None = None, mode: str = "code",
    skills: list | None = None, document: str = "", live: EventSink | None = None, edit_diagnostics: bool = True,
    web: WebSettings | None = None,
    task_budget: Budget,
    task_taint: Taint,
    task_sources: WebSources,
) -> "_ChildResult | Exception":
    """Run one sub-agent as a task of its own and announce it to the caller; an exception is returned, not raised.

    Args:
        recorded: What the child's task row says it was asked (the instructions).
        opening: Its first message.
        document: For a reader, the document it reads (shown on the caller's card).
        live: Gets each of the child's events as ``subtask_event`` (streamed text included), for a
            view that follows the sub-session while it runs; never stored with the caller's events.
        task_budget: The caller's task budget; the child's requests are paid from it (H10a).
    """
    child: dict[str, str] = {}

    def record(event: dict[str, Any]) -> None:
        store.record_event(child["id"], event)  # its steps stay out of the caller's transcript
        if live is not None:
            live({"type": "subtask_event", "subtask_id": child["id"], "event": event})

    model, thinking = registry.helper(role, task_model)
    agent = Agent(
        registry, _own_workspace(workspace), role=role, model=model, thinking=thinking, on_event=record,
        max_steps=max_steps, max_sessions=1, git_note=git_note, approver=approver,
        stop_event=stop_event, read_only=read_only, context_limit=budget, mode=mode, skills=skills,
        web=web, edit_diagnostics=edit_diagnostics, task_budget=task_budget, task_taint=task_taint,
        task_sources=task_sources,
    )
    child["id"] = child_id = store.add_task(
        chat_id, recorded, agent.resolved.model.name, str(workspace.root), parent_id=parent_id or "", effort=agent.effort,
    )
    start = {"type": "subtask_start", "task_id": child_id, "instructions": recorded,
             "read_only": read_only, "budget": budget, "headline": headline, "model": agent.resolved.model.name}
    if document:
        start["document"] = document
    on_event(start)
    try:
        result = agent.run(opening)
    except Exception as e:  # a broken sub-task must not end the caller's task
        store.finish_task(child_id, success=False, result=str(e), reason="error")
        on_event({"type": "subtask_finish", "task_id": child_id, "headline": headline, "success": False,
                  "steps": 0, "total_tokens": 0, "summary": str(e)})
        return e
    finally:
        agent.close()
    store.finish_task(child_id, success=result.success, result=result.summary, reason=result.reason,
                      steps=result.steps, sessions=result.sessions, total_tokens=result.total_tokens,
                      elapsed=result.elapsed, cost=result.cost, verdict=result.verdict)
    on_event({"type": "subtask_finish", "task_id": child_id, "headline": headline,
              "success": result.success, "steps": result.steps, "total_tokens": result.total_tokens,
              "summary": result.summary, "elapsed": result.elapsed})
    return _ChildResult(result.success, result.summary, result.reason, result.steps, result.total_tokens,
                        agent.resolved.model.name)
