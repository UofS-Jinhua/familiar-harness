"""The agent: KISS-style layers 1 and 2.

Layer 1 (``_run_session``) is a ReAct loop over one append-only conversation
with native function calling and a ``finish`` tool. Layer 2 (``run``) chains
sessions: when a conversation fills its context budget, the model writes
handoff notes and a fresh session continues from them instead of compacting
the old conversation in place.
"""

import hashlib
import logging
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from familiar import runinfo
from familiar.agent import eyes
from familiar.agent.budget import REMIND_AT, Budget, dollars
from familiar.agent.chapter_review import review_chapter, review_feedback
from familiar.agent.citation_review import CitationReview, review_citations
from familiar.agent.taint import Taint, WebSources, web_urls, without_code_blocks
from familiar.agent.task_state import read_closure
from familiar.agent.companion import CHAT_TOOLS
from familiar.agent.writing import (
    CHAPTER_CONTINUE, DEFAULT_CHAPTER_SESSIONS, WRITE_TOOLS, chapter_progress, chapter_summaries,
    chapter_handoff, continuation_package, summary_advice, work_folder,
)
from familiar.prose import chapter_files, chapter_number
from familiar.agent.context_parts import ContextParts
from familiar.agent.conversation import Conversation
from familiar.agent.escapes import TaskStart
from familiar.agent.checks import (
    MAX_RERUNS, NOT_APPLICABLE, REFRESH_SECONDS, UNVERIFIED, VERIFIED, Check, CheckLog, KeptFiles, covers, hidden_note,
    not_a_page, rerun_report, shared_checks,
)
from familiar.agent.handoff import (
    FAILED, OUT_OF_CONTEXT, STOPPED, accumulate_notes, facts, note_comparison, note_corrections, render_corrections,
    render_facts, render_task_state, session_digest,
)
from familiar.agent.rules import (
    EscapeHatches, MemoryCorrections, Rules, RunState, UserHooks, check_only_at_finish, default_rules, enabled,
    StuckTest, feature, guidance_of, own_script, rules_setting, step_driver_on,
)
from familiar.agent.research import (
    MAX_CITATION_FINDINGS, READER_CONTEXT, WRITABLE_DIRS, CitationReport, Page, Reader,
    check_answer, citation_samples, cited_documents, make_read_paper_tool, reader_role, report_texts,
)
from familiar.agent.subtask import (
    CLOUD_SUBTASK_CONTEXT,
    MAX_SUBTASK_CONTEXT,
    MIN_SUBTASK_CONTEXT,
    SUBAGENT_ROLE,
    Delegate,
    make_task_tool,
)
from familiar.agent.prompts import (
    FINISH_TOOL,
    finish_memory_schema,
    FINISH_TOOL_REMEMBER_LEGACY,
    HANDOFF_GO_ON,
    HANDOFF_PLAN_LINE,
    HANDOFF_REQUEST,
    HANDOFF_REQUEST_SECTIONS,
    HANDOFF_REQUEST_STUCK,
    WRITE_HANDOFF_REQUEST,
    WRITE_HANDOFF_TEXT_ONLY,
    HANDOFF_TEXT_ONLY,
    HANDOFF_WHY_BUDGET,
    HANDOFF_WHY_CONTEXT,
    HANDOFF_WHY_REWORK,
    HANDOFF_WHY_STALLED,
    HANDOFF_WHY_STEPS,
    HANDOFF_WHY_EXTENSION,
    HANDOFF_WHY_START_OVER,
    MAX_PROGRESS_CHARS,
    IMPLICIT_FINISH_REFUSED,
    PLAN_ALL_DONE,
    PLAN_APPROVAL_CHANGE,
    PLAN_APPROVAL_GO,
    PLAN_APPROVAL_NONE,
    PLAN_APPROVAL_OK,
    PLAN_APPROVAL_QUESTION,
    PLAN_NEXT,
    PLAN_TICKED,
    PLAN_CHECK_ALWAYS_PASSES,
    PLAN_CHECK_NOT_A_COMMAND,
    PLAN_CHECK_SHARED,
    PLAN_REOPENED_UNCHANGED,
    PLAN_UNPROVEN,
    PROGRAM_HIDDEN_FAILED,
    PROGRAM_HIDDEN_PASSED,
    PROGRAM_RAN_HIDDEN,
    PROGRAM_TAIL_LINES,
    PROGRAM_TICKED,
    PROGRAM_TICKED_WEAK,
    PLAN_UNPROVEN_SHOWN,
    STEERING_TEMPLATE,
    build_session_message,
    build_system_prompt,
    model_line,
    relevant_notes,
    root_instructions,
    set_model_tool,
)
from familiar.attachments import Placed, describe, user_content
from familiar.models import make_client
from familiar.models.openai_compat import OpenAICompatClient
from familiar.models.presets import price_factor
from familiar.agent.verifiers import proposal as verifier_proposal
from familiar.memory import (VERIFIER, MemoryItem, TaskMemory, clean_proposals, needs_keep, said_by_user,
                             verifiers_enabled)
from familiar.tools.remember import make_remember_tool
from familiar.models.registry import Registry, Resolved, closest_effort, select_effort
from familiar.models.thinking import ThinkingGuard
from familiar.models.window import scaled, window_scale
from familiar.models.types import Cancelled, ChatResponse, ContextOverflowError, ModelError, ToolCall
from familiar.skills import Skill, catalogue, load_skills, make_skill_tool
from familiar.tools import Asker, Tool, ToolError, WebSettings, Workspace, make_tools
from familiar.tools.base import ToolOutput
from familiar.tools.browser import ACTIONS, find_browser, is_local, step_kind
from familiar.tools.chart import make_chart_tool
from familiar.tools.images import ImageSettings, make_image_tool
from familiar.tools.plan import Plan, Step, make_plan_tool, plan_from_text, read_status_line, status_line
from familiar.tools.shell import Approver
from familiar.tools.shell_syntax import always_passes, check_strength, not_a_command
from familiar.tools.web import fetched_url

logger = logging.getLogger(__name__)

EventSink = Callable[[dict[str, Any]], None]
# What a part of a command may have set up for the check after it, which running the check alone would lose (H25c).
CONTEXT = re.compile(r"(^|[;&|(]\s*|\s)(cd|pushd|export|source|set|\.)\s|(^|[;&|(]\s*)[A-Za-z_]\w*=|\bactivate\b")

MAX_RETRIES = 3  # a cloud service
# A local server that fails is often busy reloading the model. Measured: LM Studio answered HTTP 500 twice
# in a row, the three tries (2 s and 4 s apart) ran out, and a 28-minute task ended with an error.
# Up to about 90 s of patience before giving up on it.
MAX_RETRIES_LOCAL = 7
MAX_RETRY_DELAY = 30
# Images a tool returned (a ViewPage screenshot, an image file Read) go into the stored event too, so its card
# shows them when the task is replayed; past this many characters of data: URLs they are only counted.
MAX_PREVIEW_CHARS = 1_500_000
MAX_IDLE_TURNS = 2
HANDOFF_MAX_TOKENS = 3000
MIN_HANDOFF_CHARS = 80
MIN_SESSION_ROOM = 0.25  # every session may grow by at least this share of the window before handing off
HARD_CONTEXT_LIMIT = 0.9  # ...but never beyond this share, leaving room to write the notes
SWITCH_FIT = 0.8  # set_model refuses a model whose window the conversation would fill beyond this share
NUDGE = (
    "Your reply had no tool call. Every response must call at least one tool. "
    "If the task is complete, call finish with your final summary now."
)
CUT_OFF_NUDGE = (
    "Your reply was cut off by the output-token limit before you called a tool. "
    "Think more briefly and call a tool now."
)
LOOP_NUDGE = (
    "Your thinking went in circles -- you wrote out a passage you had already been through -- so it "
    "was stopped. Do not analyse further: decide with what you already know and call a tool now."
)
LONG_NUDGE = (
    "Your thinking ran past its limit before you called a tool, so it was stopped. "
    "Do not analyse further: decide with what you already know and call a tool now."
)
FILE_HINT = " If you need to remember a plan, write it to a file instead of rehearsing it."
# Thinking that was stopped is lost; what it decided survives only if it goes into a tool call.
PLAN_HINT = " If you have worked out a plan, record it with Plan now instead of working it out again."
HANDOFF_NOTICE = "context budget reached; writing handoff notes for a fresh session"
HANDOFF_REQUESTED = "a handoff was requested; writing handoff notes for a fresh session"
STEP_LIMIT_NOTICE = "the step limit was reached; writing notes so this can be continued"
REWORK_LIMIT_NOTICE = "a step failed its check after two reworks; writing notes so this can be continued"
STALLED_NOTICE = "the task kept stalling after a reminder; writing notes so this can be continued"
START_OVER_NOTICE = "the task kept stalling after a reminder; writing notes for a change of course in a fresh session"
EXTENSION_NOTICE = "the step limit was extended; writing handoff notes for a fresh session"
BUDGET_NOTICE = "the cost limit was reached; writing notes so this can be continued"
PROGRESS_WINDOW = 20
EXTEND_REASON = "The task reached its step limit while still making visible progress."
MIN_PREFILL_SAMPLE = 1000  # fewer uncached prompt tokens than this say more about latency than prefill speed
MIN_RETRY_TOKENS = 2048  # a halved budget never goes below this
MIN_RETRY_THINKING = 500  # ...and a halved thinking bound never goes below this many tokens
MODES = ("code", "research", "reader", "chat", "write")
READER_TOOLS = ("Read", "Grep")  # a reader has its document in its first message; it looks things up in it


@dataclass
class AgentResult:
    """How a task ended."""

    success: bool
    summary: str
    reason: str
    steps: int
    sessions: int
    context_tokens: int
    total_tokens: int
    elapsed: float
    cost: float = 0.0  # USD, from the models' prices; 0 when they are free or unpriced
    plan: str = ""  # the last plan the model recorded, as a checklist ("" when it made none)
    remember: list[MemoryItem] | list[str] = field(default_factory=list)  # proposals; strings only with memory-types off
    memories: list[MemoryItem] = field(default_factory=list)  # direct items, saved by ChatSession after the final run
    failed_checks: list[str] = field(default_factory=list)  # checks whose latest run failed (agent/checks.py)
    # What the program can vouch for, beside the model's own ``success`` (invariant 67): verified, unverified,
    # failing, cited, citation problems, uncited, or n/a.
    verdict: str = ""
    stale_checks: list[str] = field(default_factory=list)  # passed or unknown, but not after the last write
    # Checks that could not be repeated on the files as they are (H35, H47): not in failed_checks.
    unrepeatable_checks: list[str] = field(default_factory=list)
    unrepeatable_reasons: dict[str, str] = field(default_factory=dict)
    # For a task that ended unfinished: the notes to continue from, complete (the summary may be clipped where
    # it is shown again). The model's own where it wrote some, else the mechanical digest. "" when it finished.
    notes: str = ""
    # The program's own record of the files changed and the checks run (``handoff.facts``), stored with them.
    facts: dict[str, Any] = field(default_factory=dict)
    # The steps of the plan not completed when the task ended, as written (H2e): the model may finish over
    # them once it has been asked, and the result says so.
    plan_open: list[str] = field(default_factory=list)
    citations: dict[str, Any] = field(default_factory=dict)
    # Lines the task added that silence a check instead of satisfying it, as ``path:line: label: line`` (H23).
    escape_hatches: list[str] = field(default_factory=list)
    # The user's hooks whose command failed in this task (exit code other than 0 and 2, timeout): they checked
    # nothing. One line each, with the last line of the error.
    hook_failures: list[str] = field(default_factory=list)


@dataclass
class Resume:
    """What an unfinished task left, for the run that continues it (``tasks.state``, docs/harness-plan.md H18a)."""

    notes: str = ""
    plan: str = ""  # its last plan, as the checklist it was stored as
    steers: list[str] = field(default_factory=list)  # what the user sent while it ran
    facts: dict[str, Any] = field(default_factory=dict)  # the files it changed and its checks (``handoff.facts``)
    state: dict[str, Any] = field(default_factory=dict)  # structured step evidence, when the earlier run saved it
    interrupted: str = ""
    changed: list[str] = field(default_factory=list)  # files changed since its retained checkpoint
    page_checks: dict[str, dict] = field(default_factory=dict)  # ViewPage arguments recovered from its events


@dataclass
class _SessionEnd:
    """How one session ended: finished, handoff, stopped, error, max_steps, rework_limit, stalled or budget.

    For a handoff, ``summary`` holds the notes and ``source`` says who wrote them
    (``"model"`` or ``"digest"``).
    """

    kind: str
    summary: str
    success: bool = False
    reason: str = ""
    source: str = ""
    notes: str = ""  # max_steps / rule / budget ending: notes alone (``summary`` wraps them in a sentence for the user)
    passive: bool = True  # a handoff caused by context pressure, rather than a fresh session requested by the program
    progress: str = ""  # visible progress at a max_steps ending (H18c)
    chapter: int = 0
    chapter_total: int = 0


def _reads_only(call: ToolCall) -> bool:
    """Whether a call starts a read-only sub-agent: a reader, or a Task left read-only (the default)."""
    if call.name == "ReadPaper":
        return True
    if call.name != "Task":
        return False
    try:
        value = call.parsed_arguments().get("read_only", True)
    except ValueError:
        return False
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


def _looks_like_notes(response: ChatResponse) -> bool:
    """Whether a reply without a tool call is a reader's notes: complete (not cut off), with a heading and a citation."""
    text = response.content
    return (response.finish_reason not in ("length", "thinking") and len(text) >= 200 and "###" in text
            and "page" in text.lower())


# What the loop does with a reply that called no tool (H46).
TEXT_CONTINUE_FOR_STEERING = "continue_for_steering"  # the user's message waits: read it next, nudge nothing
TEXT_FINISH_DIRECT = "finish_direct"  # a reader's notes are its answer
TEXT_FINISH_VIA_GATES = "finish_via_gates"  # the reply is the answer, as finish(success=true) would be
TEXT_STUCK_ERROR = "stuck_error"
TEXT_NUDGE = "nudge"


def text_turn(mode: str, finish_reason: str | None, has_text: bool, notes_like: bool, idle: int,
              pending: bool) -> str:
    """Choose the action for a reply without a tool call. *idle* counts consecutive such replies,
    including this one.
    """
    if pending:
        return TEXT_CONTINUE_FOR_STEERING
    if mode == "reader" and notes_like:
        return TEXT_FINISH_DIRECT
    if (_chat_reply(mode, finish_reason) or idle >= MAX_IDLE_TURNS) and has_text:
        return TEXT_FINISH_VIA_GATES
    if idle > MAX_IDLE_TURNS:
        return TEXT_STUCK_ERROR
    return TEXT_NUDGE


def _chat_reply(mode: str, finish_reason: str | None) -> bool:
    """A reply that is the answer: chat or ask, and not cut off (by the output limit or the thinking guard).

    Measured in Ask: 11 of 14 tasks wrote the answer as text, were nudged to call finish and wrote it again
    there, 9% of everything generated.
    """
    return mode in ("chat", "ask") and finish_reason not in ("length", "thinking")


def skips_finish_gates(mode: str, finish_reason: str | None, citations_pending: bool) -> bool:
    """Whether a text finish ends without the finish gates: an ordinary chat reply with no citations to check."""
    return _chat_reply(mode, finish_reason) and not citations_pending


def _prefill_rate(response: ChatResponse, cached: int, unsure: bool) -> float | None:
    """Prompt tokens processed per second, for the part of the prompt that was not cached.

    The server's own timing when it gives one (llama.cpp); otherwise the uncached tokens over the time to
    the first token, only when there are enough of them for the prefill to dominate that time, and not
    when the cached share is a guess that is likely wrong (a session's first request: the system prompt
    may well be cached from an earlier task, but nothing says so).
    """
    usage = response.usage
    if usage.prefill_seconds > 0 and usage.prefill_tokens:
        return usage.prefill_tokens / usage.prefill_seconds
    fresh = usage.prompt_tokens - cached
    if unsure or not response.ttft or fresh < MIN_PREFILL_SAMPLE:
        return None
    return fresh / response.ttft


def handoff_threshold(context_length: int, continue_at: float, session_start: int) -> int:
    """Context size at which a session hands off.

    Normally ``continue_at`` of the window. A session that already starts near
    that mark (long chat history, long notes, a small window) still gets
    ``MIN_SESSION_ROOM`` of the window to work with, up to ``HARD_CONTEXT_LIMIT``;
    otherwise it would hand off again after a step or two.
    """
    soft = continue_at * context_length
    room = session_start + MIN_SESSION_ROOM * context_length
    return int(min(max(soft, room), HARD_CONTEXT_LIMIT * context_length))


def _joined(notes: str, more: str) -> str:
    """Notes that were cut off, with the reply that went on from there: a heading or list item starts a line."""
    if more.startswith(("#", "- ", "* ")) or more[:1].isdigit():
        return f"{notes}\n{more}"
    return notes + ("" if more[:1] in ".,;:!?)" else " ") + more


def _attachment_meta(placed: list[Placed] | None) -> list[dict[str, Any]]:
    return [{**p.attachment.to_dict(), "path": p.path} for p in placed or []]


def _wrote_visible_text(conversation: Conversation) -> bool:
    """Whether the model wrote any reply text in this session, which the page shows with its step."""
    return any(m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip()
               for m in conversation.messages())


def _assistant_message(response: ChatResponse) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": response.content}
    # Sent back only where the model wants it (``sends_thinking``). Not a thought that was cut off, by the guard (it
    # was going round in circles) or by the output budget: tens of thousands of tokens that led to nothing.
    if response.reasoning and response.finish_reason not in ("length", "thinking"):
        message["reasoning_content"] = response.reasoning
    if response.tool_calls:
        message["tool_calls"] = [c.to_message() for c in response.tool_calls]
    return message


def _finish_arguments(call: ToolCall) -> tuple[bool, str]:
    args = call.parsed_arguments()
    success = args.get("success", True)
    if isinstance(success, str):
        success = success.strip().lower() not in ("false", "0", "no")
    summary = args.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("finish needs a non-empty summary")
    return bool(success), summary


@dataclass
class StepReviewResult:
    rounds: dict[int, int]
    clean: bool | None
    findings: str


class Agent:
    """Runs one task in one working directory with one model."""

    def __init__(
        self,
        registry: Registry,
        work_dir: str | Path | Workspace,
        *,
        role: str = "main",
        model: str | None = None,
        thinking: bool | None = None,
        effort: str | None = None,
        max_steps: int = 100,
        max_sessions: int = 5,
        last_word: str = "",
        git_note: str | None = None,
        on_event: EventSink | None = None,
        approver: Approver | None = None,
        stop_event: threading.Event | None = None,
        allow_cloud: bool = False,
        asker: Asker | None = None,
        read_only: bool = False,
        delegate: Delegate | None = None,
        context_limit: int = 0,
        skills: list[Skill] | None = None,
        web: WebSettings | None = None,
        mode: str = "code",
        reader: Reader | None = None,
        auto_mode: dict[str, Any] | None = None,
        ask: bool = False,
        edit_diagnostics: bool = True,
        step_extension: str = "auto",
        step_review: str = "auto",
        step_reviewer: Callable[[int | None], StepReviewResult | None] | None = None,
        step_unreviewed: Callable[[list[int]], None] | None = None,
        extension_approver: Approver | None = None,
        task_budget: Budget | None = None,
        task_taint: Taint | None = None,
        task_sources: WebSources | None = None,
        task_start: TaskStart | None = None,
        memory: TaskMemory | None = None,
        memory_root: Path | None = None,
        search_history: Tool | None = None,
        chapter_sessions: bool = DEFAULT_CHAPTER_SESSIONS,
        chapter_review: str = "auto",
        plan_approval: bool = False,
        step_driver: bool = False,
    ):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")
        self.mode = mode
        self.chapter_sessions = chapter_sessions and feature("chapter-sessions") and mode == "write"
        self.chapter_review = chapter_review
        self._chapters_reviewed: set[tuple[Path, int]] = set()
        self._chapter_revision_step = 0
        self.auto_mode = auto_mode  # how Auto chose the mode (agent/automode.py), reported with task_start
        self.ask = ask  # an Ask task (agent/chat.py): a read-only Code agent, reported as mode "ask"
        read_only = read_only or ask
        self.registry = registry
        self.memory = memory
        self.resolved = registry.resolve(role, model)
        role_spec = registry.roles.get(role) or registry.roles.get("main")
        # The run's thinking preference, applied again to every model the task switches to.
        self._thinking_preference = thinking if thinking is not None else (
            role_spec.thinking if role_spec is not None and model is None else None)
        self.effort = select_effort(self.resolved.model, effort, self._thinking_preference)
        self._effort_preference = self.effort
        self.resolved.thinking = self.effort != "off"
        # A sub-agent gets a smaller window than its model's, so both conversations fit the
        # server's shared KV pool; 0 means "the whole window". Its client is told.
        self.context_limit = context_limit
        self._clients: dict[str, OpenAICompatClient] = {}
        self._start_model = self.resolved.model.name  # where a failed switch falls back to
        self.client = self._client_for(self.resolved)
        self.workspace = work_dir if isinstance(work_dir, Workspace) else Workspace(work_dir)
        self.memory_root = memory_root if memory_root is not None else self.workspace.root
        self.workspace.hidden_env |= registry.secret_env_names()  # commands must not see the model keys
        self.git_note = git_note
        self.max_steps = max_steps
        self._original_max_steps = max_steps
        self._progress: deque[tuple[int, int, int]] = deque(maxlen=PROGRESS_WINDOW)
        self.step_extension = step_extension
        self.step_review = step_review
        self.step_reviewer = step_reviewer
        self.step_unreviewed = step_unreviewed
        self.allow_cloud = allow_cloud
        self.extension_approver = extension_approver
        # The task's cost limit, shared with its sub-agents and reviewers (H10a); an agent on its own has no limit.
        self.task_budget = Budget() if task_budget is None else task_budget
        self.max_sessions = max_sessions
        # Asked instead of handoff notes when the step limit is reached: a one-session agent (a reviewer) has
        # nobody to continue from notes, so its last request gets what it has to say now (its verdict).
        self.last_word = last_word
        self.on_event = on_event
        self.task_taint = Taint(self._emit) if task_taint is None else task_taint
        self.task_sources = WebSources() if task_sources is None else task_sources
        self.task_start = task_start
        self.approver = approver
        # H2h: ask the user about the task's first plan (setting plan_approval, off by default). Only with
        # someone to answer: an unattended run has no asker and is never held for a reply.
        self.plan_approval = plan_approval
        self.step_driver = step_driver  # H48: settle the plan's current step before writing on (off by default)
        self._asker = asker
        self._bash_preapproved = False
        self.stop_event = stop_event or threading.Event()
        self._steering: queue.SimpleQueue[tuple[str, list[Placed]]] = queue.SimpleQueue()
        self._model_requests: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._handoff_requested = threading.Event()
        self._current_call = ""
        self._steps = self._context = self._total = 0
        self._task_steps = 0
        self._cost = 0.0
        self._session_start = 0
        self._threshold: int | None = None
        self._prev_prompt = 0
        self._parts = ContextParts()  # what each step's prompt is made of (estimated, see context_parts.py)
        self._skills_text = ""
        self._request: dict[str, Any] = {}  # the latest step request's shape, for its usage event
        self._parallel_share = 1  # sub-agents running at once share the room one would get alone
        self.read_only = read_only
        self.role = role
        self.edit_diagnostics = edit_diagnostics  # the user's setting: problems in a file said right after its edit (H4)
        # The checks it ran and their real outcome (agent/checks.py). Kept across run() calls: the review's
        # fix pass is a second run of the same agent, and the first run's failing checks still count.
        self.checks = CheckLog()
        # Task-level like the checks: the latest plan the model recorded with the Plan tool, and the files it
        # wrote. A review's fix pass is a second run() of the same task and keeps them.
        self._plan: Plan | None = None
        # ...and the task's count of file writes when a step of the plan was last completed: a check that
        # passes ticks the next step only if something was written since (H2a).
        self._step_done_at = 0
        # For the stale-plan reminder (H2c): the run's step at which the plan last changed, and the files
        # written since.
        self._plan_step = 0
        self._written_since_plan: list[str] = []
        self._behind = False  # a file was written since the plan last changed; ``_plan_step`` is then that write's step
        # H25: the checks the program ran itself, by command and the task's count of writes then (once per command
        # on the same files), and what it has to tell the model after this turn's status line.
        self._program_ran: set[tuple[str, int]] = set()
        self._program_said: list[str] = []
        # Steps a step review reopened, with the file-write count then: the program never ticks them, the finish's
        # re-tick skips them, and until a file changes a Plan call does not complete them either; the model's own
        # run of the check after a change ticks them, and a new review comes with that tick.
        self._reopened: dict[int, int] = {}
        # Steps whose check was dropped as one that cannot fail or is no command (the check, why): until the step
        # has a check again, the task is at best unverified.
        self._dropped: dict[int, tuple[str, str]] = {}
        # Steps whose check another step names too (H48): a pass of it completes none of them.
        self._shared: dict[int, list[int]] = {}
        self._runs = 0  # run() calls on this agent: the second and later are a review's fix passes
        self.files_written: list[str] = []
        self._read_pages: dict[str, set[int]] = {}
        self._document_cache: dict[str, list[Page]] = {}
        self._citations: CitationReport | None = None
        self._citation_reviewed = False
        self._citation_review: CitationReview | None = None
        self._user_urls: set[str] = set()
        # Task-level too: what the user sent while the task ran, verbatim. Every later session (after a handoff,
        # in a review's fix pass) opens with them; the model's notes are not trusted to carry them (H15).
        self.steers: list[str] = []
        # The user's own task, when the task run is not (a review's fix pass embeds the findings in its task):
        # set by ChatSession. A preference or user memory must be found in it or in ``steers`` (H32).
        self.user_task: str | None = None
        self.memory_auto_keep = False  # facts and pointers saved without a Keep (ChatSession sets it from settings)
        self.memory_corrections = MemoryCorrections()
        self.retained: dict[str, list[str]] = {"decisions": [], "do_not_retry": []}
        # ...and the same files with what the next session needs of each: whether the task created it and
        # the step of its last change (H19a). The program knows this exactly; the notes need not recall it.
        self._files: dict[str, dict[str, Any]] = {}
        self._deferred: set[str] = set()  # scripts of its own that keep failing (H49, ``RunState.deferred``)
        self.rules = Rules(enabled(default_rules()), self._emit)
        self._loaded_instructions: set[Path] = set()
        self._summary_noticed = False
        self._prose_revision_step = 0
        self._eyes: eyes.Resolved | None | bool = False  # the vision model for a text-only one (False: not looked up)
        self._descriptions: dict[str, str] = {}  # image digest -> its description, so a page is described once
        # The user's skills: the catalogue goes in the prompt, the bodies arrive through the tool.
        self.skills = load_skills(self.workspace.root) if skills is None else skills
        self.workspace.read_roots.extend(self.workspace.resolve(str(s.folder)) for s in self.skills)
        venv = self.workspace.venv()
        if venv is not None:
            self.workspace.read_roots.append(self.workspace.resolve(str(venv)))
        web = WebSettings.load() if web is None else web
        self.workspace.hidden_env.update(web.secret_envs)  # a search key is no business of the commands either
        tools = make_tools(self.workspace, approver, self._on_tool_output, self.stop_event, asker, read_only, web,
                           WRITABLE_DIRS if mode == "research" else (),
                           browser=find_browser() if mode == "code" else None,
                           bash_preapproved=lambda: self._bash_preapproved)  # web front ends are code's
        if mode == "research" or ask:  # research: nothing to test; Ask: running tests can write caches
            tools = [t for t in tools if t.name != "RunTests"]
        elif mode == "reader":
            tools = [t for t in tools if t.name in READER_TOOLS]
        elif mode in ("chat", "write"):  # prose has no shell, tests or software workflow
            allowed = CHAT_TOOLS if mode == "chat" else WRITE_TOOLS
            tools = [t for t in tools if t.name in allowed]
        if not read_only and mode != "reader":
            images = ImageSettings.load()
            if images.api_key_env:
                self.workspace.hidden_env.add(images.api_key_env)
            writable_dirs = WRITABLE_DIRS if mode == "research" else ()
            tools += [make_chart_tool(self.workspace, writable_dirs=writable_dirs),
                      make_image_tool(self.workspace, registry.providers, approver, self.stop_event,
                                      writable_dirs=writable_dirs)]
        if not read_only and mode == "code":  # an agent that only reads has nothing to plan
            tools.append(make_plan_tool(self._record_plan, lambda: self._plan))
        if self.skills and mode != "reader":
            tools.append(make_skill_tool(self.skills))
        switch = None if read_only else self._set_model_tool(allow_cloud)
        if switch is not None:
            tools.append(switch)
        if mode == "chat" and not read_only and feature("user-memory"):
            tools.append(make_remember_tool(self.workspace.root, self._emit))
        if search_history is not None:
            tools.append(search_history)
        parallel = self.resolved.model.max_parallel_subtasks
        if delegate is not None and mode in ("code", "research") and not ask:  # an Ask task does not delegate
            tools.append(make_task_tool(delegate, lambda: self._delegate_budget(SUBAGENT_ROLE),
                                        lambda: self._subtask_cap(SUBAGENT_ROLE),
                                        parallel=parallel, can_write=mode == "code" and not read_only))
        if reader is not None and mode == "research":
            # A paper plus the reply's room does not fit the coding cap of 32K; the caller has read no paper
            # itself, so what is left of its window (the budget) is large.
            readers = reader_role(registry)
            tools.append(make_read_paper_tool(self.workspace, reader, lambda: self._delegate_budget(readers),
                                              lambda: self._subtask_cap(readers, READER_CONTEXT),
                                              parallel=parallel))
        self.tools: dict[str, Tool] = {t.name: t for t in tools}
        if "ViewPage" in self.tools:  # a page check that is out of date at finish is tried again by the program
            self.checks.page = self._look_again
        # Only the main agent proposes memories: a sub-agent's finish goes to its caller, not the user.
        self._remembers = role == "main" and mode not in ("reader", "chat")  # memory is a project's
        self._remember: list[MemoryItem] | list[str] = []
        memory_finish = finish_memory_schema() if feature("memory-types") else FINISH_TOOL_REMEMBER_LEGACY
        self.schemas = [t.schema() for t in tools] + [memory_finish if self._remembers else FINISH_TOOL]

    # ----- public API -------------------------------------------------------

    def steer(self, message: str, attachments: list[Placed] | None = None) -> None:
        """Queue a user message (with attachments) for the running task; it is added before the next model call."""
        if message.strip() or attachments:
            self._steering.put((message.strip(), list(attachments or [])))

    def request_model(self, name: str) -> None:
        """Ask the running task to continue on model *name* from its next step (a user's choice)."""
        self._model_requests.put(name)

    def request_handoff(self) -> None:
        """Hand off to a fresh session after the current step, whatever the context size.

        For measuring handoffs at a chosen point (scripts/eval_adherence.py, docs/harness-plan.md H19g): a
        task that reads selectively may never fill its window. A step that finishes the task still finishes it.
        """
        self._handoff_requested.set()

    @property
    def plan(self) -> str:
        """The latest plan the model recorded, as a checklist, or ``""``."""
        return self._plan.render() if self._plan is not None else ""

    def close(self) -> None:
        """Close the HTTP clients of every model the task used."""
        for client in self._clients.values():
            client.close()

    def run(self, task: str, chat_context: str = "", attachments: list[Placed] | None = None,
            resume: Resume | None = None) -> AgentResult:
        """Work on *task* across as many sessions as needed, until ``finish`` or a limit.

        Args:
            task: The user's task.
            chat_context: Earlier tasks of the same chat, prepended to each session's first message.
            attachments: Files the user attached, already placed in the workspace. Every
                session's first message lists them and carries the images.
            resume: What an unfinished run of this same task left. The first session then opens like one
                after a handoff: with those notes, that plan and what the user said meanwhile.
        """
        start = time.monotonic()
        self._steps = self._context = self._total = 0
        self._prose_revision_step = 0
        self._cost = 0.0
        self._chapter_revision_step = 0
        self._runs += 1
        self._opening = self._runs == 1 and resume is None and self.mode == "code" and self.role == "main"
        self.max_steps = self._original_max_steps
        self._progress: deque[tuple[int, int, int]] = deque(maxlen=PROGRESS_WINDOW)
        self.checks.last_recovery_step = 0
        if self.mode == "code" and not self.read_only and feature("original-checks"):
            self.checks.baseline.begin(self.workspace.root)  # the files as the agent found them (agent/baseline.py)
        self._plan_step = 0
        self.rules.new_run()
        self._started_over = False  # a session that stalled has gone on as a fresh one (``_may_start_over``)
        self._fresh_after_stall = False  # ...and the next session to open is that one (its opening says so)
        self._remember = []
        self._citations = None
        if self._runs == 1 and self.role == "main" and feature("citations"):
            self._user_urls.update(web_urls(task))
        model = self.resolved.model
        instructions = root_instructions(self.workspace.root) if self.mode not in ("chat", "reader") else []
        self._skills_text = catalogue(self.skills) if self.mode != "reader" else ""
        system_prompt = build_system_prompt(self.workspace.root, self.git_note, self.workspace.venv(),
                                            can_ask="AskUser" in self.tools, can_delegate="Task" in self.tools,
                                            can_browse="WebFetch" in self.tools, can_plan="Plan" in self.tools,
                                            skills=self._skills_text,
                                            mode=self.mode, can_visual="Chart" in self.tools, instructions=instructions,
                                            venv_candidates=self.workspace.venv_candidates())
        self._emit(
            "task_start", task=task, model=model.name, provider=self.resolved.provider.name,
            work_dir=str(self.workspace.root), thinking=self.resolved.thinking, effort=self.effort, vision=model.vision,
            attachments=_attachment_meta(attachments), mode="ask" if self.ask else self.mode, local=self.resolved.provider.is_local(),
            guidance=guidance_of(self.resolved),
            **({"max_steps_hard": self._original_max_steps * 3} if feature("step-extension") else {}),
            **({"max_cost": self.task_budget.limit} if feature("budget") else {}),
            **({"auto_mode": self.auto_mode} if self.auto_mode else {}), **self._limits(),
            harness=runinfo.harness(system_prompt, self.schemas, rules=rules_setting(),
                                    enabled=[rule.name for rule in self.rules.rules
                                             if not rule.opt_in or step_driver_on(self.step_driver)]),
            # The setting is not in harness.rules (FAMILIAR_RULES): said here, so that a record shows it.
            **({"step_driver": True} if step_driver_on(self.step_driver) else {}),
        )
        if feature("scoped-instructions") and instructions and self._runs == 1:
            self._emit("instructions", files=[item.metadata() for item in instructions], at="task_start")
        notes: list[tuple[int, str, str]] = []
        earlier_plan = ""
        if resume is not None:
            if feature("handoff-decisions"):
                self.retained = {key: list(resume.state.get(key, [])) for key in self.retained}
            if resume.notes.strip():
                notes.append((0, resume.notes, "model"))  # session 0: the run this one continues
            earlier_plan = resume.plan
            if feature("task-state"):  # what the plan alone does not say: a dropped check, a step its review reopened
                closure = read_closure(resume.state)
                self._dropped = closure.dropped
                self._reopened = {n: 0 for n in closure.reopened}  # no file written yet here
            if feature("task-state") and resume.state.get("plan"):
                steps = resume.state["plan"]
                checks = [Check(step["check"], None, None, args=resume.page_checks.get(step["check"]))
                          for step in steps if step["by"] == "check"]
                output, count, failed = self.checks.rerun(self.workspace, self.stop_event, checks=checks)
                if count:
                    self._emit("checks_rerun", output=output, count=count, failed=failed, at="resume")
                ran = {check.command: check for check in self.checks.latest()}
                for step in steps:
                    if step["by"] != "check" or step["check"] not in ran:
                        continue
                    check = ran[step["check"]]
                    if check.passed:
                        step["evidence"] = f"`{check.command}` → exit {check.exit_code}"
                    else:
                        step["status"], step["by"] = "pending", ""
                        step.pop("evidence")
                        step["rerun_failure"] = f"`{check.command}` → exit {check.exit_code}"
            if self._plan is None and earlier_plan and "Plan" in self.tools:
                # The plan it stopped with, numbers and checks included, so that an update can name its steps.
                stored = plan_from_text(earlier_plan)
                if stored is not None:
                    if feature("task-state") and resume.state.get("plan"):
                        stored.steps = [Step(s["id"], s["step"], s["status"], s["check"], s["accept"], s["by"])
                                        for s in resume.state["plan"]]
                        earlier_plan = stored.render()
                    elif feature("task-state"):
                        # A legacy checklist has no captured evidence. Keep its opening, but do not promote
                        # its old "passed" labels into this run's program records without a new check.
                        for step in stored.steps:
                            if step.status == "completed":
                                step.by = "self"
                    self._record_plan(stored, announce=False)
            self.steers = [*resume.steers, *self.steers]
            if self.rules.has("memory-from-corrections", self._state()) and "memory_corrections" in resume.state:
                self.memory_corrections = MemoryCorrections(**resume.state["memory_corrections"])
            for change in resume.facts.get("files") or []:  # step 0: changed in the run this one continues
                self._files.setdefault(str(change.get("path")), {"created": bool(change.get("created")), "step": 0})
        session = 0
        end = _SessionEnd("error", "no session ran")
        conversation: Conversation | None = None
        limited_sessions = 0
        chapter_continuation = ""
        while limited_sessions < self.max_sessions:
            session += 1
            if session > 1:
                self._opening = False
            if session > 1 and not chapter_continuation:
                self._emit("continuation", session=session)
            self.workspace.forget_reads()
            conversation = Conversation(system_prompt)
            self._notice_long_summary()
            opening = build_session_message(
                task, chat_context, relevant_notes(notes, self.retained if feature("handoff-decisions") else None),
                continuation=session - 1 + (resume is not None),
                attachments=describe(attachments or [], vision=self.resolved.model.vision),
                # A review's fix pass does not open with the plan of the run before it; a continued task does.
                plan=((self.plan or earlier_plan) if session > 1 else
                      "" if resume is not None and feature("task-state") and resume.state.get("plan") else earlier_plan),
                progress_limit=scaled(MAX_PROGRESS_CHARS, self._window()),
                steers=list(self.steers) if feature("carry-steers") else None,
                record=self._record_for(session, resume),
                chapter_pack=(continuation_package(self.workspace.root)
                              if self.mode == "write" and feature("chapter-pack") else ""),
                started_over=self._fresh_after_stall,
            )
            self._fresh_after_stall = False  # a later handoff of the fresh session is an ordinary one
            if chapter_continuation:
                opening += "\n\n" + chapter_continuation
            conversation.append({"role": "user", "content": user_content(opening, attachments or [])})
            end = self._run_session(conversation)
            if end.kind == "chapter_session":
                chapter_continuation = end.summary
                notes.clear()
                self._emit("chapter_session", chapter=end.chapter, total=end.chapter_total, session=session + 1)
                continue  # program-initiated: never spends max_sessions, independently of H18c
            chapter_continuation = ""
            if end.kind != "handoff":
                break
            notes.append((session, end.summary, end.source))
            # Only passive handoffs spend the session allowance; disabling H18c keeps the old accounting.
            limited_sessions += not feature("step-extension") or end.passive
        else:
            latest = f"\n\nLatest notes:\n\n{notes[-1][1]}" if notes else ""
            end = _SessionEnd(
                "error", f"Stopped after {self.max_sessions} session(s) without finishing.{latest}",
                reason="sessions_exhausted",
            )
        result = AgentResult(
            success=end.success, summary=end.summary, reason=end.reason or end.kind, steps=self._steps,
            sessions=session, context_tokens=self._context, total_tokens=self._total,
            elapsed=time.monotonic() - start, cost=self._cost, plan=self.plan,
            remember=self._remember if end.reason == "finished" else [],
            notes=self._notes_left(end, notes, conversation),
        )
        if not result.success:
            result.facts = self.facts()
        if (result.success and result.reason == "finished" and self._remembers and self.mode == "code"
                and verifiers_enabled()):
            created = {path for path, change in self._files.items() if change["created"]}
            offered = verifier_proposal(self.workspace, self.checks.latest(), created, task)
            if offered is not None:
                result.remember = [*result.remember, offered]
        if feature("memory-types"):
            if feature("memory-said"):
                result.remember = [self._traced(item, task) for item in result.remember]
            result.memories = [item for item in result.remember if not needs_keep(item, self.memory_auto_keep)]
            result.remember = [item for item in result.remember if needs_keep(item, self.memory_auto_keep)]
        self.judge(result)
        self._emit("finish", success=result.success, summary=result.summary, reason=result.reason,
                   steps=result.steps, sessions=result.sessions, context_tokens=result.context_tokens,
                   total_tokens=result.total_tokens, elapsed=result.elapsed, cost=result.cost,
                   verdict=result.verdict,
                   **({"progress": end.progress} if result.reason == "max_steps" and feature("step-extension") else {}),
                   **({"remember": result.remember} if result.remember else {}),
                   **({"failed_checks": result.failed_checks} if result.failed_checks else {}),
                   **({"stale_checks": result.stale_checks} if result.stale_checks else {}),
                   **({"unrepeatable_checks": result.unrepeatable_checks} if result.unrepeatable_checks else {}),
                   **({"unrepeatable_reasons": result.unrepeatable_reasons} if result.unrepeatable_reasons else {}),
                   **({"citations": result.citations} if result.citations else {}),
                   **({"plan_open": result.plan_open} if result.plan_open else {}),
                   **({"escape_hatches": result.escape_hatches} if result.escape_hatches else {}),
                   **({"hook_failures": result.hook_failures} if result.hook_failures else {}))
        return result

    def facts(self) -> dict[str, Any]:
        """The files this task changed and its checks as they last ran (``handoff.facts``)."""
        return facts(self._files, self.checks)

    def _record_for(self, session: int, resume: Resume | None) -> str:
        """The program's record a session opens with, after the notes (H19a); ``""`` for a task's very first.

        A continued task's first session has the record its earlier run stored; the checks in it ran then.
        """
        stopped = (render_task_state(resume.state, resume.interrupted, resume.changed)
                   if session == 1 and resume is not None and feature("task-state") and resume.state.get("plan") else "")
        if self.mode not in ("code", "research") or not feature("handoff-facts"):
            return stopped
        if session > 1:
            return render_facts(self.facts())
        if stopped:
            current = self.facts()["checks"]
            commands = {check["command"] for check in current}
            found = {"files": resume.facts.get("files", []),
                     "checks": [{**check, "stale": True} for check in resume.facts.get("checks", [])
                                if check["command"] not in commands] + current}
            return "\n\n".join(part for part in (render_facts(found), stopped) if part)
        return render_facts(resume.facts, earlier=True) if resume is not None else ""

    def _digest(self, conversation: Conversation, why: str) -> str:
        return session_digest(conversation.messages(), why,
                              self.facts() if self.mode in ("code", "research") and feature("handoff-facts") else None)

    def _notes_left(self, end: _SessionEnd, notes: list[tuple[int, str, str]], conversation: Conversation | None) -> str:
        """What a run that did not finish leaves to continue from: complete, however long (H18a).

        The step limit wrote notes; a run out of sessions has its last handoff's. A stop or an error wrote
        none, so the latest notes are followed by the mechanical record of the session that was cut short.
        """
        if end.kind == "finished":
            return ""
        if end.kind in ("max_steps", "rework_limit", "stalled", "budget"):
            return end.notes
        parts = [text for _, text in relevant_notes(notes)]
        if end.kind in ("stopped", "error") and end.reason != "sessions_exhausted" and conversation is not None \
                and any(m.get("tool_calls") for m in conversation.messages()):
            parts.append(self._digest(conversation, STOPPED if end.kind == "stopped" else FAILED))
        return "\n\n".join(parts)

    def _traced(self, item: MemoryItem, task: str) -> MemoryItem:
        """A new preference or user memory the user's words do not bear out, made a fact proposal (H32).

        Those two are saved without a Keep and carried into every later task as what the user wants, so they
        must be the user's: found in the task they wrote or in what they sent while it ran. A replacement of
        an existing memory is the user's line already and is left alone.
        """
        if item["type"] not in ("preference", "user") or "original" in item or not item["text"].strip():
            return item
        if said_by_user(item["text"], [self.user_task or task, *self.steers]):
            return item
        self._emit("rule", rule="memory-said", action="demoted",
                   detail=f"{item['type']} not found in the user's words, offered for Keep: {item['text'][:120]}")
        return {"type": "fact", "text": item["text"], "scope": "project"}

    def verdict(self) -> str:
        """What the program can vouch for now (agent/checks.py), whatever the model says of its work."""
        if self.mode == "research" and self._citations is not None:
            return self._citations.verdict()
        if self.read_only or self.mode != "code" or not (self.files_written or self.checks.latest()):
            return NOT_APPLICABLE
        verdict = self.checks.verdict()
        # Every check that ran passed, but a step of the plan names one that did not: not all of it is proven.
        return UNVERIFIED if verdict == VERIFIED and self._unproven_steps() else verdict

    def _unproven_steps(self) -> list[str]:
        """The checks the plan's steps name that no passing run on the files as they are covers (H2a, H14)."""
        if self._plan is None or not feature("plan-checks"):
            return []
        root = self.workspace.root
        # A step whose check was dropped as useless and never replaced is no more proven than one whose check failed.
        # Measured: a voxel-scene run's browser step had `test -f tmp/verify.md || true`; dropped, the step would
        # have been the model's word and the task still `verified` on its build and other checks.
        dropped = [self._dropped[step.id][0] for step in self._plan.steps if not step.check and step.id in self._dropped]
        return [step.check for step in self._plan.steps
                if step.check and self.checks.proven(step.check, root) is None] + dropped

    def task_end(self, result: AgentResult) -> None:
        """The task has ended: its ``task_end`` hooks run (H12), told how it ended. Only recorded."""
        state = self._state()
        for rule in self.rules.rules:
            if isinstance(rule, UserHooks) and rule.applies(state):
                rule.task_end(state, success=result.success, verdict=result.verdict, reason=result.reason,
                              summary=result.summary)

    def judge(self, result: AgentResult) -> AgentResult:
        """Put the program's verdict and the checks behind it on *result*, as the task-level state is now."""
        result.verdict = self.verdict()
        result.citations = self._citations.to_result() if self._citations is not None else {}
        result.failed_checks = [c.command for c in self.checks.failing()]
        unrepeatable = [
            c for c in self.checks.latest()
            if self.checks.unrepeatable(c)
            or (c.unrepeatable_reason and (self.checks.stale(c) or c.passed is None))
        ]
        result.unrepeatable_checks = [c.command for c in unrepeatable]
        result.unrepeatable_reasons = {
            c.command: reason for c in unrepeatable if (reason := self.checks.unrepeatable_reason(c))
        }
        result.stale_checks = [] if result.verdict == NOT_APPLICABLE else [
            c.command for c in self.checks.unconfirmed() if c.command not in result.unrepeatable_checks]
        if result.verdict != NOT_APPLICABLE:
            listed = {*result.stale_checks, *result.failed_checks, *result.unrepeatable_checks}
            result.stale_checks += [check for check in dict.fromkeys(self._unproven_steps()) if check not in listed]
        result.plan_open = [step.text for step in self._plan.open()] if self._plan is not None else []
        result.escape_hatches = next((rule.added(self.workspace, self.task_start) for rule in self.rules.rules
                                      if isinstance(rule, EscapeHatches)), [])
        result.hook_failures = next((list(rule.failures.values()) for rule in self.rules.rules
                                     if isinstance(rule, UserHooks)), [])
        return result

    # ----- layer 1: one session ---------------------------------------------

    def _run_session(self, conversation: Conversation) -> _SessionEnd:
        self._loaded_instructions.clear()
        root = self.workspace.root
        editorial = self.mode == "write" and feature("chapter-review") and self.chapter_review != "off"
        chapters_before = ([p for p in (*root.glob("*.md"), *root.glob("*/*.md"))
                            if p.is_file() and chapter_number(p) is not None] if self.chapter_sessions or editorial else [])
        idle = cut_off = step_in_session = 0
        cut_reason = ""  # "length" (the output budget) or "thinking" (the guard), from the last attempt
        cut_thinking = 0  # ...and how many tokens of thinking that attempt managed
        cut_output = 0  # ...and of output in all, as the server counted it
        retry = False  # the last reply called nothing: this is the same step again, not the next one
        self._threshold = None
        self._prev_prompt = 0  # the last request's prompt in this session: the prefix the server has cached
        while self._steps < self.max_steps:
            if self.stop_event.is_set():
                return _SessionEnd("stopped", "Stopped by the user.")
            if self.task_budget.reached():  # checked before each request, so a sub-agent's or review's spending counts
                return self._budget_end(conversation)
            self._drain_model_requests(conversation)
            self._drain_steering(conversation)
            if not retry:  # a step is a tool call; thinking that ran long and got nudged is not one of its own
                if feature("step-extension"):
                    self._progress.append((sum(s.by == "check" for s in self._plan.steps) if self._plan else 0,
                                           len(self.checks.unresolved()), len(self.files_written)))
                self._steps += 1
                self._task_steps += 1
                step_in_session += 1
                self._emit("step_start", step=self._steps)
            retry = False
            try:
                budget, think, quiet = self._step_budget(step_in_session, cut_off, cut_reason, cut_thinking,
                                                         cut_output)
                guard = ThinkingGuard(think)
                thinking = self.resolved.thinking and not quiet
                self._request = {"role": self.role, "session_step": step_in_session, "attempt": cut_off + 1,
                                 "thinking": bool(thinking), "max_tokens": budget, "thinking_bound": think}
                response = self._call_model(conversation, thinking=thinking, max_tokens=budget, guard=guard)
            except Cancelled:
                return _SessionEnd("stopped", "Stopped by the user.")
            except ContextOverflowError:
                self._emit("notice", text="the conversation overflowed the context window; starting a fresh session")
                notes = self._digest(conversation, OUT_OF_CONTEXT)
                self._emit("handoff", source="digest", notes=notes, truncated=False, retried=False, tokens=0,
                           context=self._context, facts=self.facts(), plan_asked=False, plan_line=False,
                           plan_steps=0, corrections={"missing_paths": 0, "failed_checks": 0, "unmentioned_files": 0},
                           clean=False)
                return _SessionEnd("handoff", notes, source="digest")
            except ModelError as e:
                if self._revert_model(conversation, str(e)):
                    continue  # the model this task switched to is unusable; carry on with the original one
                return _SessionEnd("error", f"Model request failed: {e}")
            # A reply stopped mid-stream never reports usage, and a threshold from a zero prompt would
            # hand off at once.
            if self._threshold is None and response.usage.prompt_tokens:
                self._session_start = response.usage.prompt_tokens
                self._update_threshold()
            if guard.reason:
                self._account(response, conversation, reasoning_tokens_estimate=guard.tokens,
                              thinking_cut_reason=guard.reason)
            else:
                self._account(response, conversation)
            conversation.append(_assistant_message(response))
            if response.content.strip() or response.reasoning.strip():
                # The complete text, so stored transcripts can be replayed (deltas are not stored).
                self._emit("assistant", text=response.content, reasoning=response.reasoning)

            if not response.tool_calls:
                idle += 1
                pending = not self._steering.empty()
                if response.finish_reason in ("length", "thinking"):
                    cut_off += 1
                    cut_reason = response.finish_reason
                    cut_thinking = guard.tokens
                    cut_output = response.usage.completion_tokens
                    self._report_cut_off(step_in_session, cut_off, cut_reason, budget, cut_thinking, cut_output,
                                         guard if cut_reason == "thinking" else None,
                                         last=idle > MAX_IDLE_TURNS and not pending)
                action = text_turn("ask" if self.ask else self.mode, response.finish_reason, bool(response.content.strip()),
                                   _looks_like_notes(response), idle, pending)
                if action == TEXT_FINISH_DIRECT:
                    # Measured: a reader writes its notes as its reply and is then nudged into writing all of
                    # them again in finish -- a whole step (minutes of thinking on a local GPU) for nothing.
                    return _SessionEnd("finished", response.content.strip(), success=True, reason="implicit_finish")
                if action == TEXT_FINISH_VIA_GATES:
                    # Ending by not calling a tool is finish(success=true) with the reply as summary: the same gates.
                    summary = response.content.strip()
                    state = self._finish_state(True, summary, conversation, implicit=True)
                    # Ordinary chat replies already end on their first turn of text.
                    refusal = (None if skips_finish_gates("ask" if self.ask else self.mode, response.finish_reason, state.citations is not None)
                               else self.rules.before_finish(True, summary, state))
                    if refusal is None:
                        self._citations = state.citations
                        return _SessionEnd("finished", summary, success=True,
                                           reason="implicit_finish")
                    conversation.append({"role": "user", "content": IMPLICIT_FINISH_REFUSED.format(refusal=refusal)})
                    idle = 0
                    continue
                if action == TEXT_STUCK_ERROR:
                    return _SessionEnd("error", self._stuck_message(cut_off))
                if action == TEXT_NUDGE:
                    conversation.append({"role": "user", "content": self._nudge(response.finish_reason, guard)})
                    retry = True
                # _drain_steering reads a pending message next without a nudge; retry stays False for a new step.
                continue
            idle = cut_off = cut_thinking = cut_output = 0
            cut_reason = ""

            verified_before = {s.id for s in self._plan.steps if s.by == "check"} if self._plan else set()
            checks_before = {c.command: c.runs for c in self.checks.latest()}
            self._opening = False
            finished = self._run_tool_calls(conversation, response.tool_calls)
            complete = []
            if self.chapter_sessions or editorial:
                work, _ = work_folder(root)
                if work is not None:
                    chapter_start = max((chapter_number(p) for p in chapters_before if p.parent == work), default=0)
                    summaries = chapter_summaries(work)
                    complete = [p for p in chapter_files(work)
                                if chapter_number(p) > chapter_start and chapter_number(p) in summaries]
                    should_review = editorial and (self.chapter_review == "on"
                                                    or self.registry.helper_in_cloud("reviewer", self.resolved.model.name))
                    if should_review and self._prose_revision_step == self._steps:
                        if any((work, chapter_number(p)) not in self._chapters_reviewed for p in complete):
                            finished = None
                    elif should_review:
                        for path in complete:
                            number = chapter_number(path)
                            if (work, number) in self._chapters_reviewed:
                                continue
                            self._chapters_reviewed.add((work, number))
                            reviewed = review_chapter(self.registry, self.resolved.model.name, work, path, number,
                                                      self.task_budget, self.stop_event)
                            self._total += reviewed["tokens"]
                            self._cost += reviewed["cost"]
                            self._emit("chapter_review", work=work.relative_to(root).as_posix(), chapter=number, **reviewed)
                            feedback = review_feedback(reviewed)
                            if feedback:
                                conversation.append({"role": "user", "content": feedback})
                                self._chapter_revision_step = self._steps
                                finished = None
            if (self.chapter_sessions and finished is None and self._steps < self.max_steps
                    and self._prose_revision_step != self._steps and self._chapter_revision_step != self._steps
                    and complete):
                number = max(chapter_number(p) for p in complete)
                return _SessionEnd("chapter_session", CHAPTER_CONTINUE.format(number=number),
                                   chapter=number, chapter_total=chapter_progress(root)["total"])
            if finished is not None:
                return _SessionEnd("finished", finished[1], success=finished[0], reason="finished")
            if self.rules.ending:
                reason = self.rules.end_reason
                if reason == "stalled" and self._may_start_over():
                    self._started_over = self._fresh_after_stall = True
                    self.rules.start_over()
                    self.retained["decisions"] = []  # decided on the course being left; what not to retry stays
                    notes, source = self._handoff_notes(conversation, START_OVER_NOTICE)
                    return _SessionEnd("handoff", notes, source=source, passive=False)
                notice = {"rework_limit": REWORK_LIMIT_NOTICE, "stalled": STALLED_NOTICE}[reason]
                notes, _ = self._handoff_notes(conversation, notice)
                return _SessionEnd(reason, f"Stopped: {self.rules.ending}. Where it got to:\n\n{notes}",
                                   notes=notes)
            requested = self._handoff_requested.is_set()
            if self._steps == self.max_steps and feature("step-extension"):
                self._handoff_requested.clear()
                break  # decide extension with this session's context, before an ordinary handoff
            clean = (bool(self._plan and any(s.by == "check" and s.id not in verified_before for s in self._plan.steps))
                     or any(c.passed and c.runs > checks_before.get(c.command, 0) and c.writes == self.checks.writes
                            for c in self.checks.latest()))
            reached = self._threshold is not None and self._context >= self._threshold
            if reached and feature("handoff-clean"):
                hard = min(self._threshold + int(self._window() * .1), int(HARD_CONTEXT_LIMIT * self._window()))
                reached = clean or self._context >= hard
            if requested or reached:
                self._handoff_requested.clear()
                notes, source = self._handoff_notes(conversation, HANDOFF_REQUESTED if requested else HANDOFF_NOTICE,
                                                    clean=clean and not requested and feature("handoff-clean"))
                return _SessionEnd("handoff", notes, source=source, passive=not requested)
        if self.task_budget.reached():  # the step limit and the cost limit at once: no extension (H10a)
            return self._budget_end(conversation)
        # The task is unfinished but the work is real: the notes are what the user continues from.
        progress = self._progress_summary() if feature("step-extension") else ""
        if progress and self.max_steps < self._original_max_steps * 3:
            extra = min(max(1, self._original_max_steps // 2), self._original_max_steps * 3 - self.max_steps)
            question = f"Used {self._steps} steps; {progress}. Allow {extra} more?"
            answer = (self.extension_approver(question, EXTEND_REASON, kind="extend")
                      if self.extension_approver else None)
            if self.stop_event.is_set():
                return _SessionEnd("stopped", "Stopped by the user.")
            if answer is False:
                self._emit("rule", rule="step-extension", action="refused", detail=question)
            elif answer is True or self.step_extension == "auto":
                self.max_steps += extra
                detail = f"Step limit extended to {self.max_steps}; {progress}"
                self._emit("rule", rule="step-extension", action="forced", detail=detail)
                notes, source = self._handoff_notes(conversation, EXTENSION_NOTICE)
                return _SessionEnd("handoff", notes, source=source, passive=False)
        stalled = ""
        if feature("step-extension") and not progress and self.read_only:
            # A reviewer or a read-only sub-agent writes nothing and passes no new check by design.
            stalled = "It used every step without reaching a conclusion. "
        elif feature("step-extension") and not progress:
            stalled = f"No visible progress in the last {min(PROGRESS_WINDOW, self._steps)} steps."
            current = self._plan.current() if self._plan else None
            if current:
                stalled += f" Current plan step {current.id}: {current.text}."
            failing = self.checks.unresolved()
            if failing:
                last = failing[-1]
                stalled += f" Last failed check: `{last.command}` (exit code {last.exit_code})."
            stalled += " "
        if self.last_word:
            self._emit("notice", text="the step limit was reached; asking for a last word instead of notes")
            conversation.append({"role": "user", "content": self.last_word})
            response = self._notes_reply(conversation)
            said = response.content.strip() if response is not None else ""
            return _SessionEnd("max_steps", f"Stopped after reaching the step limit ({self.max_steps}). "
                                            f"{stalled}Its last word:\n\n{said}", notes=said, progress=progress)
        notes, _ = self._handoff_notes(conversation, STEP_LIMIT_NOTICE)
        return _SessionEnd("max_steps", f"Stopped after reaching the step limit ({self.max_steps}). "
                                        f"{stalled}Where it got to:\n\n{notes}", notes=notes, progress=progress)

    def _may_start_over(self) -> bool:
        """Whether a task that stalls goes on in a fresh session, with notes for a change of course, instead of
        stopping: once a run, for the main agent at work. What the user's Continue does, without waiting for it.

        Measured on three palace runs (2026-12-11): each stopped once as stalled, and each finished once continued.
        """
        return (feature("stall-restart") and self.mode == "code" and self.role == "main" and not self.read_only
                and not self._started_over and self._steps < self.max_steps)

    def _budget_end(self, conversation: Conversation) -> _SessionEnd:
        """Stop at the task's cost limit as at the step limit: notes to continue from (H10a).

        The notes request is paid too, so the task ends a little past its limit. A run that has not taken a
        step (a sub-agent, review or fix pass started past the limit) has nothing to note.
        """
        budget = self.task_budget
        self._emit("rule", rule="budget", action="forced",
                   detail=f"spent {dollars(budget.spent)} of the {dollars(budget.limit)} cost limit")
        if not self._steps:
            return _SessionEnd("budget", f"Not started: the task had already reached its cost limit "
                                         f"({dollars(budget.limit)}).")
        notes, _ = self._handoff_notes(conversation, BUDGET_NOTICE)
        return _SessionEnd("budget", f"Stopped after reaching the cost limit ({dollars(budget.limit)}). "
                                     f"Where it got to:\n\n{notes}", notes=notes)

    def _progress_summary(self) -> str:
        """Visible progress in the last window, from the existing plan, check log and written paths."""
        verified = sum(s.by == "check" for s in self._plan.steps) if self._plan else 0
        parts = []
        counts = [before[0] for before in self._progress] + [verified]
        gained = sum(max(0, after - before) for before, after in zip(counts, counts[1:]))
        if gained:
            parts.append(f"plan {verified}/{len(self._plan.steps)} verified" if verified else
                         f"{gained} plan steps verified recently")
        recovered = self.checks.last_recovery_step > max(0, self._steps - PROGRESS_WINDOW)
        fewer = self._progress[0][1] - len(self.checks.unresolved())
        if recovered:
            parts.append("checks now pass after failing")
        elif fewer > 0:
            parts.append(f"{fewer} fewer failing checks")
        files = len(self.files_written) - self._progress[0][2]
        if files:
            parts.append(f"{files} file{'s' if files > 1 else ''} changed")
        return "; ".join(parts)

    def _run_tool_calls(self, conversation: Conversation, calls: list[ToolCall]) -> tuple[bool, str] | None:
        """Execute one turn's calls, append their results, and return finish's arguments if it succeeded.

        Images a tool returned (Read of an image file) follow the results as a
        user message, because tool messages can only hold text.
        """
        finished: tuple[bool, str] | None = None
        results: list[tuple[ToolCall, str]] = []
        images: list[tuple[str, str]] = []
        done_early = self._run_subtasks_in_parallel(calls)
        for call in calls:
            if call.name != "finish":
                output, shown = done_early.pop(call.id) if call.id in done_early else self._execute(call)
                output += self._observe_check(call, output)
                output += self._after_tool(call, output)
                if shown and not self.resolved.model.vision:
                    output += self._described(call, shown)
                elif shown:
                    output += " It is shown in the next message."
                    images += [(f"[image returned by {call.name} {self._describe_args(call)}]", url) for url in shown]
                results.append((call, output))
            else:
                remember = None
                memory_notices = []
                try:
                    finishing = _finish_arguments(call)
                    if self._remembers:
                        remember = clean_proposals(call.parsed_arguments().get("remember"), self.memory_root,
                                                   report=memory_notices.append)
                        # A verifier is the program's proposal (H24b), never one the model wrote.
                        remember = [i for i in remember if not isinstance(i, dict) or i["type"] != VERIFIER]
                except ValueError as e:
                    if self._steering.empty():
                        results.append((call, f"Error: {e}. Call finish(success, summary) again."))
                        continue
                    finishing = (True, "")  # unread steering refuses it first, whatever its arguments
                state = self._finish_state(*finishing, conversation)
                state.remember = remember if feature("memory-types") else None
                refusal = self.rules.before_finish(*finishing, state)
                if refusal is not None:
                    results.append((call, refusal))
                    continue
                finished = finishing
                self._citations = state.citations
                if self._remembers:
                    self._remember = remember
                if memory_notices:
                    self._emit("notice", text="\n".join(memory_notices))
                results.append((call, "Task finished." + ("\n" + "\n".join(memory_notices) if memory_notices else "")))
        status = f"[step {self._steps}/{self.max_steps} · context {self._context:,}/{self._window():,} tokens"
        if self._plan is not None:  # measured: a plan nobody is shown again is never updated
            status += f" · plan {self._plan.completed()}/{len(self._plan.steps)} done"
        progress = chapter_progress(self.workspace.root) if self.mode == "write" else None
        if progress is not None:
            status += f" · chapters {progress['written']}/{progress['total']}"
        if self.task_budget.near():  # past REMIND_AT of the cost limit: the model wraps up (H10a)
            status += f" · budget {dollars(self.task_budget.spent)}/{dollars(self.task_budget.limit)}"
        state = self._state(conversation)
        state.tool_calls = calls
        state.finishing = finished is not None
        status += "]" + self.rules.turn_end(state)
        if self._program_said:  # what the program's own runs of step checks found this turn (H25)
            status += "".join(self._program_said)
            self._program_said = []
        for index, (call, output) in enumerate(results):
            content = f"{output}\n\n{status}" if index == len(results) - 1 else output
            conversation.append({"role": "tool", "tool_call_id": call.id, "content": content})
        if images:
            parts: list[dict[str, Any]] = []
            for label, url in images:
                parts += [{"type": "text", "text": label}, {"type": "image_url", "image_url": {"url": url}}]
            conversation.append({"role": "user", "content": parts})
        return finished

    def _state(self, conversation: Conversation | None = None, implicit: bool = False) -> RunState:
        """What the rules see now (agent/rules.py)."""
        return RunState(
            mode=self.mode, guidance=guidance_of(self.resolved), read_only=self.read_only,
            subagent=self.role != "main", step=self._steps, plan=self._plan, checks=self.checks,
            files_written=self.files_written, steering_pending=not self._steering.empty(),
            tainted=self.task_taint.active, taint_origin=f"{self.task_taint.tool} ({self.task_taint.source})",
            approver=self.approver,
            wrote_visible_text=conversation is not None and _wrote_visible_text(conversation), implicit=implicit,
            max_steps=self.max_steps, workspace=self.workspace, fix_pass=self._runs > 1, task_start=self.task_start,
            plan_step=self._plan_step, written_since_plan=self._written_since_plan,
            edit_diagnostics=self.edit_diagnostics, extendable=self._extendable(),
            steps_before=self._task_steps - self._steps,
            escalate=self._review_step if self.step_reviewer is not None else None,
            run_check=(self._program_check if feature("program-checks") and not self.read_only
                       and not check_only_at_finish() else None),
            loaded_instructions=self._loaded_instructions,
            steers=self.steers, memory_corrections=self.memory_corrections, project_root=self.memory_root,
            step_driver=self.step_driver,
            created=frozenset(path for path, change in self._files.items() if change["created"]),
            deferred=self._deferred,
        )

    def _extendable(self) -> bool:
        """Whether reaching the step limit now would likely extend it (H18c): progress is visible, the hard cap
        is not reached, and the setting extends or someone can be asked. The wrap-up marks of ``step-reserve``
        and ``step-rework`` then wait: measured, a model told to wrap up three steps before an extension was
        given more steps right after."""
        return (feature("step-extension") and self.max_steps < self._original_max_steps * 3
                and (self.step_extension == "auto" or self.extension_approver is not None)
                and bool(self._progress) and bool(self._progress_summary()))

    def _finish_state(self, success: bool, summary: str, conversation: Conversation, implicit: bool = False) -> RunState:
        """The state a finish is judged on, after the program ran the out-of-date checks again (H14).

        Only for a finish that claims success, and not while the user's message waits to be read: that
        refuses the finish whatever the checks say.
        """
        state = self._state(conversation, implicit)
        started = time.monotonic()
        if success and not state.steering_pending and self.rules.has("stale-checks", state):
            steps = tuple(s.check for s in self._plan.steps if s.check) if self._plan is not None else ()
            with KeptFiles(self.workspace.root) as kept:
                ran = self.checks.refresh(self.workspace, self.stop_event, first=steps, step=self._steps)
                if (check_only_at_finish() and feature("plan-checks") and feature("program-checks")
                        and not self.read_only and self._plan is not None):
                    ran += self._run_unproven_plan_checks(max(0, MAX_RERUNS - len(ran)))
            if kept.note():
                self._emit("notice", text=kept.note())
            if ran:
                state.rerun_failed = [c for c in ran if not c.passed]
                self._emit("checks_rerun", output=rerun_report(ran), count=len(ran),
                           failed=len(state.rerun_failed), at="finish")
        if success and not state.steering_pending and not self.read_only and feature("original-checks"):
            # A failure the code before the task's changes shares is not the change's (design 2b), within
            # what REFRESH_SECONDS leaves after the reruns above.
            compared = self.checks.compare_with_original(self.workspace, self.stop_event,
                                                         deadline=started + REFRESH_SECONDS)
            if compared:
                self._emit("checks_rerun", output=rerun_report([Check(c.command, None, None, output=c.original_output)
                                                                for c in compared]),
                           count=len(compared), failed=sum(c.original != "passed" for c in compared), at="original",
                           preexisting=[c.command for c in compared if c.preexisting])
                state.rerun_failed = [c for c in state.rerun_failed if not c.preexisting]
        if success and not state.steering_pending:
            self._complete_proven()
        if not state.steering_pending and self.rules.has("citations", state):
            state.citations = self._check_answer(summary, success and not implicit)
        return state

    def _run_unproven_plan_checks(self, budget: int) -> list[Check]:
        """In ``check-only-at-finish`` mode, run unrun plan-step checks at finish within the remaining rerun budget."""
        executed: list[Check] = []
        if self._plan is None or budget <= 0:
            return executed
        for step in self._plan.steps:
            if len(executed) >= budget or self.stop_event.is_set():
                break
            if not step.check or step.check.startswith("ViewPage"):
                continue
            if self.checks.proven(step.check, self.workspace.root) is not None:
                continue
            if any(not self.checks.stale(c) and c.passed is not None
                   and covers(CheckLog.spelled(c), step.check, self.workspace.root) for c in self.checks.latest()):
                continue
            key = (" ".join(step.check.split()), self.checks.writes)
            if key in self._program_ran:
                continue
            if always_passes(step.check) or not_a_command(step.check, self.workspace.root):
                continue
            self._program_ran.add(key)
            started = time.monotonic()
            ran, why = self.checks.run_now(step.check, self.workspace, self.stop_event, self.task_taint.active)
            seconds = round(time.monotonic() - started, 1)
            self._emit("step_check", step=step.id, command=step.check, at="finish", seconds=seconds,
                       ran=ran is not None, passed=ran.passed if ran is not None else None,
                       exit_code=ran.exit_code if ran is not None else None,
                       **({"why": why} if ran is None else {"strength": check_strength(step.check)}))
            if ran is not None:
                executed.append(ran)
        return executed

    def _check_answer(self, summary: str, review: bool) -> CitationReport | None:
        research = self.mode == "research"
        reports = report_texts(self.workspace, self.files_written) if research else {}
        texts = [summary, *reports.values()]
        web_read, web_cited, web_unread = self.task_sources.check(texts, self._user_urls)
        if not research and not web_read:
            return None
        report = CitationReport(reports=list(reports), web_read=web_read, web_cited=web_cited, web_unread=web_unread)
        if research:
            texts = [without_code_blocks(text) for text in texts]
            documents, read_pages = cited_documents(self.workspace, texts, self._document_cache, self._read_pages)
            for text in texts:
                check = check_answer(text, documents, read_pages)
                report.citations += check.citations
                report.documents.extend(check.documents)
                report.problems.extend(check.problems)
                report.unread_pages.extend(check.unread_pages)
                report.numbers_unmatched.extend(check.numbers_unmatched)
            names = {name.lower(): name for name in reversed(report.documents)}
            report.documents = list(reversed(names.values()))
            report.problems = list(dict.fromkeys(report.problems))[:MAX_CITATION_FINDINGS]
            report.unread_pages = list(dict.fromkeys(report.unread_pages))
            report.numbers_unmatched = list(dict.fromkeys(report.numbers_unmatched))[:MAX_CITATION_FINDINGS]
            report.review = self._review_answer(texts, documents, review)
        return report

    def _review_answer(self, texts: list[str], documents: dict[str, list[Page] | str], success: bool) -> dict | None:
        if self._citation_reviewed:
            review = self._citation_review
            return review.to_result(citation_samples(texts, documents)) if review is not None else None
        model = self.resolved.model.name
        if not success or not feature("citation-review") or not self.registry.helper_in_cloud("reviewer", model):
            return None
        self._citation_reviewed = True
        samples = citation_samples(texts, documents)
        if not samples:
            return None
        review = self._citation_review = review_citations(
            self.registry, model, samples, self.task_budget, self.stop_event)
        self._total += review.tokens
        self._cost += review.cost
        self._emit("citation_review", model=review.model, checked=review.checked, skipped=review.skipped,
                   unsupported=len(review.findings), unclear=review.unclear, cost=review.cost)
        return review.to_result(samples)

    def _after_tool(self, call: ToolCall, output: str) -> str:
        try:
            args = call.parsed_arguments()
        except ValueError:
            return ""
        state = self._state()
        added = self.rules.after_tool(call, args, output, output.startswith("Error:"), state)
        if state.instructions:
            self._emit("instructions", files=state.instructions, at="load")
        if state.prose is not None:
            self._emit("prose", **state.prose)
            if state.prose["round"] == "check" and state.prose["reported"]:
                self._prose_revision_step = self._steps
        self._notice_long_summary()
        return added

    def _notice_long_summary(self) -> None:
        if self.mode == "write" and feature("chapter-summary") and not self._summary_noticed:
            advice = summary_advice(self.workspace.root)
            if advice:
                self._emit("notice", text=advice)
                self._summary_noticed = True

    def _described(self, call: ToolCall, images: list[str]) -> str:
        """What a text-only model gets for the images a tool returned: a vision model's description of them.

        The vision model is the ``vision`` role, else the loaded local model when it can see; without
        one the images are only announced, as before.
        """
        if self._eyes is False:
            self._eyes = eyes.find_eyes(self.registry)
        model = self.resolved.model.name
        if self._eyes is None or self._eyes.model.name == model:
            return " The current model cannot view images, so it is not shown."
        try:
            args = call.parsed_arguments()
        except ValueError:
            args = {}
        where = str(args.get("file_path", "")).strip()
        if args.get("page_number"):
            where += f", page {args['page_number']}"
        texts = []
        for number, url in enumerate(images, 1):
            key = hashlib.sha256(url.encode()).hexdigest()
            if key in self._descriptions:
                # Measured: a reader that wanted a value the description did not give read the page again,
                # four times, and got a new (and longer) description each time.
                texts.append(self._descriptions[key] + "\n\n(The same image was described before; this is that "
                             "description. Looking again will not tell you more: work with it.)")
                continue
            label = f"The image {call.name} returned for {where or 'the agent'}" + (
                f" ({number} of {len(images)})" if len(images) > 1 else "") + "."
            try:
                found = eyes.describe(self._eyes, label, url, self.stop_event)
            except (eyes.ModelError, eyes.Cancelled) as e:
                self._emit("notice", text=f"{self._eyes.model.name} could not describe the image: {e}")
                return " The current model cannot view images, so it is not shown."
            self._emit("notice", text=f"{found.model} described the image for {model}, which cannot see it "
                                      f"({len(found.text):,} characters, {found.elapsed:.0f} s)")
            texts.append(found.text or "(the description came back empty)")
            self._descriptions[key] = texts[-1]
        return (f" {model} cannot view images, so {self._eyes.model.name} looked at it and describes it:\n\n"
                + "\n\n".join(texts))

    def _observe_check(self, call: ToolCall, output: str) -> str:
        """Log the outcome of a Bash or RunTests call that checks something (agent/checks.py).

        Returns a note for the model when the exit code it saw was not the check's own (``| tail``).
        """
        if call.name not in ("Bash", "RunTests", "ViewPage"):
            return ""
        if call.name == "ViewPage" and not self.rules.has("page-checks", self._state()):
            return ""  # as before H14b: a look at the page, whatever it compared
        try:
            args = call.parsed_arguments()
        except ValueError:
            return ""
        before = {c.command: c for c in self.checks.latest()}
        check = self.checks.observe(call.name, args, output, output.startswith("Error:"), step=self._steps,
                                    ws=self.workspace)
        if check_only_at_finish():
            return ""
        # A command that ran no test (design 2a) is not logged: the model is told so, beside whatever else it ran.
        note = self.checks.note
        if check is not None and check.passed:
            return self._tick(check) + note
        # Checks this call logged with their outcome hidden: by a pipe, or by commands after them (H25c).
        hidden = [c for c in self.checks.latest() if c.passed is None and before.get(c.command) is not c]
        if call.name == "Bash" and hidden and feature("program-checks") and not self.read_only:
            said = self._settle_hidden(hidden, str(args.get("command", "")))
            if said is not None:
                return said + note
        return (hidden_note(check) if check is not None and check.passed is None else "") + note

    # ----- the program runs the plan's checks itself (docs/harness-plan-appendix.md H25) --------

    def _program_check(self, step: Step, at: str) -> tuple[str, str]:
        """Run *step*'s check for the program now, and complete the step when it passes.

        Called by ``plan-stale`` before it would remind (H25a) and by ``step-evidence`` before it would refuse
        (H25b). Once per command on the same files: after a write, a new run is due. A page check runs only
        when it looks without clicking or typing (as invariant 63's out-of-date reruns); a command only when
        it needs no approval (``CheckLog.run_now``). ``(outcome, detail)``: "ticked" (it passed: the step is
        completed, or will be when the Plan call is merged), "failed", "open" (not run now, but the step is known
        not to be done: these files were tried already, or its review reopened it), "invalid" (a check that cannot
        fail or is no command: replace it), "shared" (other steps name it too, H48), "not_run" (why).
        """
        key = (" ".join(step.check.split()), self.checks.writes)
        if not step.check or key in self._program_ran:
            return ("open", "the program already ran it on these files") if step.check else ("not_run", "")
        if not step.check.startswith("ViewPage"):  # a step of a Plan call not recorded yet still has its check
            cannot_fail = always_passes(step.check)
            if cannot_fail:
                return "invalid", f"it cannot fail: {cannot_fail}"
            prose = not_a_command(step.check, self.workspace.root)
            if prose:
                return "invalid", f"it is not a command: {prose}"
        if step.id in self._reopened:  # the same check passing again would overrule the review
            return "open", "a step review reopened this step: run its check yourself once the findings are fixed"
        if step.id in self._shared:  # a pass would not complete it (H48): nothing to run it for
            return "shared", ", ".join(str(n) for n in self._shared[step.id] if n != step.id)
        self._program_ran.add(key)
        started = time.monotonic()
        if step.check.startswith("ViewPage"):
            logged = next((c for c in reversed(self.checks.latest()) if c.args is not None
                           and covers(CheckLog.spelled(c), step.check, self.workspace.root)), None)
            acts = logged is not None and any(step_kind(s)[0] in ACTIONS for s in logged.args.get("steps") or [])
            ran = logged if logged is not None and not acts and self.checks.again(logged, self.workspace) else None
            why = "" if ran is not None else "a page check that clicks or types is tried by the model, not the program"
        else:
            ran, why = self.checks.run_now(step.check, self.workspace, self.stop_event, self.task_taint.active)
        seconds = round(time.monotonic() - started, 1)
        strength = check_strength(step.check)
        # A check that did not run has no strength to show: it proved nothing either way.
        self._emit("step_check", step=step.id, command=step.check, at=at, seconds=seconds,
                   ran=ran is not None, passed=ran.passed if ran is not None else None,
                   exit_code=ran.exit_code if ran is not None else None,
                   **({"why": why} if ran is None else {"strength": strength}))
        if ran is None:
            return "not_run", why
        if not ran.passed:
            tail = "\n".join(ran.output.rstrip().splitlines()[-PROGRAM_TAIL_LINES:])
            return "failed", f"`{step.check}` exit code {ran.exit_code}:\n{tail}"
        # The rule may hold a copy (the plan a Plan call would make): the step of the plan itself is ticked. A step
        # the call adds has no such step yet; the passing run in the log proves it when the call is merged.
        own = next((s for s in self._plan.steps if s.id == step.id), None) if self._plan is not None else None
        # A Plan call that gives the step a new check and marks it: the plan still has the old check, which this
        # run does not prove. The run is logged; the step is completed (and reviewed) when the call is merged.
        if own is not None and own.status != "completed" and " ".join(own.check.split()) == key[0]:
            # A tick by the program is reviewed like one by the model. Measured: a run whose 7 steps were all
            # ticked this way had the step review on and never reviewed a step.
            after, reviewed = self._complete_by_run(own)
            self._program_said.append(PROGRAM_TICKED.format(id=step.id, check=step.check, after=after).rstrip("]")
                                      + (PROGRAM_TICKED_WEAK if strength == "weak" else "") + "]" + reviewed)
        return "ticked", ""

    def _settle_hidden(self, hidden: list[Check], command: str) -> str | None:
        """Run on their own, now, the checks a command logged with their outcome hidden (H25c).

        Only a check whose context is plain: nothing before it in the command changed the directory, the
        environment or the shell (``cd``, ``export``, ``source``, ``VAR=``), which a run on its own would lose.
        ``None`` when none could run: the model is told to run it itself, as before.
        """
        said = []
        for check in hidden[:2]:
            prefix = command[:command.find(check.command)] if check.command in command else command
            if CONTEXT.search(prefix) or (check.command, self.checks.writes) in self._program_ran:
                continue
            self._program_ran.add((check.command, self.checks.writes))
            started = time.monotonic()
            ran, why = self.checks.run_now(check.command, self.workspace, self.stop_event, self.task_taint.active)
            self._emit("step_check", step=None, command=check.command, at="hidden", ran=ran is not None,
                       seconds=round(time.monotonic() - started, 1), passed=ran.passed if ran is not None else None,
                       exit_code=ran.exit_code if ran is not None else None,
                       **({"why": why} if ran is None else {"strength": check_strength(check.command)}))
            if ran is None:
                continue
            tail = "\n".join(ran.output.rstrip().splitlines()[-PROGRAM_TAIL_LINES:])
            said.append(PROGRAM_RAN_HIDDEN.format(check=check.command, said=PROGRAM_HIDDEN_PASSED if ran.passed
                                                  else PROGRAM_HIDDEN_FAILED.format(code=ran.exit_code, tail=tail)))
            if ran.passed:
                said.append(self._tick(ran))
        return "".join(said) if said else None

    # ----- the plan's statuses, by evidence (docs/harness-plan.md H2a) --------

    def _tick(self, check: Check) -> str:
        """A check just passed: complete the step of the plan it proves, and say so after the tool result.

        Only the step being worked on (in progress, or the first not completed), and only when a file was
        written since the step before it was completed: a command that passes anyway (``ls``, a suite that
        was green all along) must not tick steps nobody has started.
        """
        plan = self._plan
        if plan is None or not feature("plan-checks"):
            return ""
        spelled = CheckLog.spelled(check)
        root = self.workspace.root
        # A step the model marked on its own word, whose check has now passed, is verified after all.
        vouched = [s for s in plan.steps if s.status == "completed" and s.by == "self" and s.check
                   and s.id not in self._shared and covers(spelled, s.check, root)]
        for step in vouched:
            step.by = "check"
        if vouched:
            self._emit("plan", id=self._current_call, **plan.to_event())
        if self.checks.writes <= self._step_done_at:
            return ""
        step = next((s for s in plan.candidates() if s.check and s.id not in self._shared
                     and covers(spelled, s.check, root)), None)
        if step is None:
            return ""
        after, reviewed = self._complete_by_run(step)  # a reopened step too: the model ran it again itself
        return PLAN_TICKED.format(id=step.id, check=check.command, after=after) + reviewed

    def _complete_proven(self) -> None:
        """At a finish that claims success: complete the open steps whose check passes on the final files.

        The program has just run the out-of-date checks again (H14), so this is evidence about the files as
        they are; the model is not asked to mark what the program can see for itself.
        Steps completed here go to the task review to avoid the cost of another step review at finish.
        """
        plan = self._plan
        if plan is None or not feature("plan-checks"):
            return
        proven = [s for s in plan.steps if (s.status != "completed" or s.by == "self")  # open, or on the model's word
                  and self._judge_claim(s, "finish") == "check"]
        if proven:
            self._complete(proven)
            if self.step_unreviewed is not None:
                self.step_unreviewed([s.id for s in proven])

    def _unchanged_since_review(self, step: Step) -> bool:
        """Whether a step review reopened *step* and no file has been written since."""
        return step.id in self._reopened and self.checks.writes <= self._reopened[step.id]

    # ----- what a claim that a step is completed comes to: one place for every source ---------------------------

    def _proven(self, step: Step) -> bool:
        """Whether a passing run on the files as they are covers *step*'s check, and the check is its own (H48)."""
        return (feature("plan-checks") and bool(step.check) and step.id not in self._shared
                and self.checks.proven(step.check, self.workspace.root) is not None)

    def _judge_claim(self, step: Step, source: str, hold_unproven: bool = False) -> str:
        """What a claim that *step* is completed comes to: ``"check"``, ``"self"``, or ``""`` (it stays open).

        *source*: ``"plan"`` (the model's Plan call), ``"handoff"`` (the notes' ``PLAN:`` line), ``"finish"`` (the
        program's re-tick at a successful finish). A passing run of the step's check settles it on its own
        (``_complete_by_run``). The rules were spread over each of these paths, and each fix of the step review
        missed one: a step its review reopened stays open until the model changed a file and ran its check again,
        which brings a new review; the finish completes only on evidence; a handoff line does not complete a step
        whose check never passed while ``step-evidence`` holds Plan calls to that (*hold_unproven*).
        """
        if step.id in self._reopened and (source != "plan" or self._unchanged_since_review(step)):
            return ""
        proven = self._proven(step)
        if source == "finish":
            return "check" if proven else ""
        if source == "handoff" and hold_unproven and step.check and step.id not in self._shared and not proven:
            return ""
        return "check" if proven else "self"

    def _mark_completed(self, step: Step, by: str) -> None:
        """*step* is completed now, on *by*'s word; a review that had reopened it is settled."""
        step.status, step.by = "completed", by
        self._reopened.pop(step.id, None)
        self._step_done_at = self.checks.writes

    def _complete_by_run(self, step: Step) -> tuple[str, str]:
        """A passing run of *step*'s check (the model's or the program's) completes it; then the step review.

        Returns ``(what comes next, the review's findings or "")`` for the message that says so.
        """
        self._complete([step])
        reviewed = self._review_step()
        upcoming = self._plan.current()
        after = PLAN_ALL_DONE if upcoming is None else PLAN_NEXT.format(
            id=upcoming.id, step=upcoming.text, check=f" (check: `{upcoming.check}`)" if upcoming.check else "")
        return after, reviewed or ""

    def _plan_moved(self) -> None:
        """The plan changed now: the stale-plan reminder counts from here."""
        self._plan_step, self._written_since_plan, self._behind = self._steps, [], False

    def _complete(self, steps: list[Step]) -> None:
        for step in steps:
            self._mark_completed(step, "check")
        self._step_done_at = self.checks.writes
        self._plan_moved()
        if self._plan is not None:
            self._emit("plan", id=self._current_call, **self._plan.to_event())

    def _look_again(self, args: dict[str, Any]) -> str:
        """ViewPage with *args*, for ``CheckLog``: the text of the result (a ``ToolError`` when there is no page)."""
        output = self.tools["ViewPage"].call(args)
        return output.text if isinstance(output, ToolOutput) else str(output)

    @staticmethod
    def _describe_args(call: ToolCall) -> str:
        try:
            args = call.parsed_arguments()
        except ValueError:
            return ""
        return str(args.get("file_path", "")).strip()

    def _drain_steering(self, conversation: Conversation) -> None:
        while not self._steering.empty():
            message, attachments = self._steering.get()
            text = STEERING_TEMPLATE.format(message=message or "(see the attachments)")
            if attachments:
                text += "\n\n" + describe(attachments, heading="# Attached to this message")
            conversation.append({"role": "user", "content": user_content(text, attachments)})
            self._emit("steer", text=message, attachments=_attachment_meta(attachments))
            if feature("citations"):
                self._user_urls.update(web_urls(message))
            files = ", ".join(p.path for p in attachments)
            self.steers.append((message or "(see the attachments)") + (f" (attached: {files})" if files else ""))

    # ----- switching models -------------------------------------------------

    def _client_for(self, resolved: Resolved) -> OpenAICompatClient:
        client = self._clients.get(resolved.model.name)
        if client is None:
            window = min(self.context_limit, resolved.model.context_length)  # 0: no smaller window than the model's
            client = self._clients[resolved.model.name] = make_client(resolved, window)
        return client

    def _set_model_tool(self, allow_cloud: bool) -> Tool | None:
        """The set_model tool, when there is a model to switch to (the task's own model is always offered back)."""
        targets = self.registry.switch_targets(allow_cloud)
        current = self.resolved.model
        if current.name not in [m.name for m in targets]:
            targets = [current, *targets]
        if len(targets) < 2:
            return None
        lines = [
            model_line(m.name, self.registry.providers[m.provider].is_local(), m.context_length, m.vision, m.notes)
            for m in targets
        ]
        allowed = [m.name for m in targets]
        schema = set_model_tool(lines, allowed)["function"]

        def set_model(model: str, reason: str = "") -> str:
            if model not in allowed:
                raise ToolError(f"unknown model {model!r}; choose one of: {', '.join(allowed)}")
            return self._switch_model(model, by="agent", reason=reason)

        return Tool("set_model", schema["description"], schema["parameters"], set_model)

    def _drain_model_requests(self, conversation: Conversation) -> None:
        while not self._model_requests.empty():
            name = self._model_requests.get()
            try:
                result = self._switch_model(name, by="user")
            except ToolError as e:
                self._emit("notice", text=f"cannot switch to {name}: {e}")
                continue
            if len(conversation) > 2:  # tell the new model; before the first step there is nothing to carry over
                conversation.append({"role": "user", "content": f"[The user moved this task to another model] {result}"})

    def _switch_model(self, name: str, *, by: str, reason: str = "") -> str:
        """Continue the task on model *name*; raise ``ToolError`` when it cannot take over."""
        if name == self.resolved.model.name:
            return f"Already using {name}."
        try:
            resolved = self.registry.resolve(model=name)
        except Exception as e:
            raise ToolError(str(e)) from None
        target = resolved.model
        if self._context > SWITCH_FIT * target.context_length:
            raise ToolError(
                f"the conversation already holds about {self._context:,} tokens, too many for {name}'s "
                f"{target.context_length:,}-token window."
            )
        self.effort = closest_effort(target, self._effort_preference)
        resolved.thinking = self.effort != "off"
        previous = self.resolved.model.name
        self.resolved = resolved
        self.client = self._client_for(resolved)
        self._prev_prompt = 0  # the new model's server has none of this conversation cached
        if self._threshold is not None:
            self._update_threshold()
        local = resolved.provider.is_local()
        self._emit("model_switch", model=name, previous=previous, provider=resolved.provider.name, by=by,
                   reason=reason, local=local, vision=target.vision, thinking=resolved.thinking, effort=self.effort,
                   context_limit=target.context_length)
        where = "local" if local else "cloud"
        sees = "can view images" if target.vision else "text only"
        return (f"Switched from {previous} to {name} ({where}, {target.context_length:,}-token context, {sees}). "
                "The conversation so far carries over.")

    def _revert_model(self, conversation: Conversation, error: str) -> bool:
        """After a failed request on a model the task switched to, go back to the one it started with.

        A cloud model can be unreachable, out of quota or (as seen) reject its
        key; that must not end a task the original model can still finish.
        """
        failed = self.resolved.model.name
        if failed == self._start_model:
            return False
        try:
            self._switch_model(self._start_model, by="fallback", reason=f"{failed} failed: {error}")
        except ToolError:
            return False
        self._emit("notice", text=f"{failed} failed ({error}); continuing with {self._start_model}")
        conversation.append({"role": "user", "content": (
            f"[The request to {failed} failed: {error}. The task is back on {self._start_model}; "
            f"do not switch to {failed} again. Continue with the tools you have.]")})
        return True

    def _window(self) -> int:
        """The context this agent may use: its model's window, or the smaller cap it was given."""
        full = self.resolved.model.context_length
        return min(self.context_limit, full) if self.context_limit else full

    def _helper_in_cloud(self, role: str) -> bool:
        """Whether a sub-agent in *role* runs on a cloud model, sharing no KV pool with this task."""
        return self.registry.helper_in_cloud(role, self.resolved.model.name)

    def _cloud_room(self) -> int:
        """A cloud sub-agent's window: 128K, or more if this model's own setting allows more."""
        return max(CLOUD_SUBTASK_CONTEXT, self.resolved.model.max_subtask_context)

    def _subtask_cap(self, role: str, default: int = 0) -> int:
        """The most a sub-agent gets. One in the cloud gets ``_cloud_room``; otherwise the model's own setting,
        else *default*, else 32K on a local server (one KV pool for both conversations) and 128K in the cloud.
        A local default grows with a window above 100K (models/window.py). Read at each call, so it follows
        a set_model."""
        if self._helper_in_cloud(role):
            return self._cloud_room()
        if self.resolved.model.max_subtask_context:
            return self.resolved.model.max_subtask_context
        if not self.resolved.provider.is_local():
            return default or CLOUD_SUBTASK_CONTEXT
        # A local server's KV pool is as large as the window it was loaded with: a larger one has room for more.
        return scaled(default or MAX_SUBTASK_CONTEXT, self._window())

    def _delegate_budget(self, role: str) -> int:
        """What a sub-agent may use: the rest of the window, minus room for this conversation to go on.

        Both conversations live in the server's shared KV pool at the same time, so this is what
        keeps a sub-task from evicting the caller's cached prefix. Sub-agents running at once split it.
        A sub-agent in the cloud takes nothing from that pool, so the window does not bound it.
        """
        if self._helper_in_cloud(role):
            return self._cloud_room()
        reserve = int(MIN_SESSION_ROOM * self._window())
        return (self._window() - self._context - reserve) // self._parallel_share

    def _run_subtasks_in_parallel(self, calls: list[ToolCall]) -> dict[str, tuple[str, list[str]]]:
        """Run this turn's read-only Task calls at the same time, where the model's server can take it.

        Only for a model with ``max_parallel_subtasks`` above 1 (on the A100 four requests at once
        generate 1.8 times as fast as one, but reading is prefill, which does not parallelize: sub-agents
        that mostly read finished no sooner in a live test, docs/design.md 1.6.2), only read-only sub-agents (two
        writers in one worktree would trip over each other), and only as many as the caller's room
        holds: the budget is split between those running at once, so everything still fits the pool.
        The results are returned by call id and go into the conversation in the calls' own order.
        """
        limit = self.resolved.model.max_parallel_subtasks
        batch = [c for c in calls if c.name in self.tools and _reads_only(c)]
        if limit <= 1 or len(batch) < 2:
            return {}
        roles = {reader_role(self.registry) if c.name == "ReadPaper" else SUBAGENT_ROLE for c in batch}
        room = min(self._delegate_budget(role) for role in roles)
        workers = min(len(batch), limit, room // MIN_SUBTASK_CONTEXT)
        if workers < 2:
            return {}  # not enough room for two: they run one after another as usual
        self._parallel_share = workers
        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="subtask") as pool:
                running = {call.id: pool.submit(self._execute, call) for call in batch}
                return {call_id: future.result() for call_id, future in running.items()}
        finally:
            self._parallel_share = 1

    def _scaled_output(self, cap: int) -> int:
        """An output cap grown with the window. A cloud model's cap is the service's own limit, kept as it is."""
        return scaled(cap, self._window()) if self.resolved.provider.is_local() else cap

    def _limits(self) -> dict[str, Any]:
        """The budgets this window gives, for task_start: the page shows what the agent actually works with."""
        model, window = self.resolved.model, self._window()
        return {"context_limit": window, "window_scale": round(window_scale(window), 2),
                "max_output": self._scaled_output(model.max_output_tokens),
                "max_thinking": scaled(model.max_thinking_tokens, window),
                "handoff_tokens": scaled(HANDOFF_MAX_TOKENS, window)}

    def _update_threshold(self) -> None:
        model = self.resolved.model
        self._threshold = handoff_threshold(self._window(), model.continue_at, self._session_start)

    # ----- layer 2: handoff -------------------------------------------------

    def _stuck(self) -> dict[str, Any] | None:
        """What the plan is stuck on, when that is a script the task wrote itself (H49): the fields of
        ``HANDOFF_REQUEST_STUCK``. Only one ``stuck-test`` asked about, whose latest run failed, with other steps
        waiting."""
        state = self._state()
        current = self._plan.current() if self._plan is not None else None
        waiting = [s for s in self._plan.open() if s.id != current.id] if current is not None else []
        if not self._deferred or len(waiting) < StuckTest.WAITING or not self.rules.has(StuckTest.name, state):
            return None
        failing = (own_script(c.command, self.workspace, state.created) for c in reversed(self.checks.unresolved()))
        script = next((s for s in failing if s in self._deferred), None)
        if script is None:
            return None
        following = next((s for s in waiting if s.id > current.id), waiting[0])
        return {"script": script, "id": current.id, "step": current.text.rstrip("."), "waiting": len(waiting),
                "next": following.id, "next_step": following.text.rstrip(".")}

    def _handoff_notes(self, conversation: Conversation, notice: str = HANDOFF_NOTICE,
                       clean: bool = False) -> tuple[str, str]:
        """Ask for handoff notes inside the same conversation, so its cached prefix is reused.

        Returns ``(notes, source)``, where source is ``"model"``, or ``"digest"``
        when the model's reply was unusable.

        The tool list stays identical (chat templates render tools into the
        prompt prefix, so dropping them would force a full re-prefill); the
        request simply tells the model not to call any.
        """
        self._emit("notice", text=notice)
        self._emit("handoff_start")  # the content deltas that follow are the notes, not a step's reply
        context = self._context  # how full the conversation was when the notes were asked for
        sections = self.mode in ("code", "research") and feature("handoff-facts")
        why = {STEP_LIMIT_NOTICE: HANDOFF_WHY_STEPS, REWORK_LIMIT_NOTICE: HANDOFF_WHY_REWORK,
               STALLED_NOTICE: HANDOFF_WHY_STALLED, BUDGET_NOTICE: HANDOFF_WHY_BUDGET,
               EXTENSION_NOTICE: HANDOFF_WHY_EXTENSION, START_OVER_NOTICE: HANDOFF_WHY_START_OVER}.get(notice, HANDOFF_WHY_CONTEXT)
        request = HANDOFF_REQUEST_SECTIONS.format(why=why) if sections else HANDOFF_REQUEST
        stuck = self._stuck() if sections and self.mode == "code" else None
        if stuck is not None:  # H49: notes for a change of course
            request = HANDOFF_REQUEST_STUCK.format(why=why, **stuck)
            self._emit("rule", rule=StuckTest.name, action="forced",
                       detail=f"handoff notes for a change of course: `{stuck['script']}` kept failing")
        writing_record = (chapter_handoff(self.workspace.root)
                          if self.mode == "write" and feature("write-handoff")
                          and notice in (HANDOFF_NOTICE, HANDOFF_REQUESTED) else "")
        if writing_record:
            request = WRITE_HANDOFF_REQUEST
        # H2f: the plan's statuses as the model sees them now, on a line the program reads back.
        plan_asked = self._plan is not None and bool(self._plan.steps) and feature("plan-handoff")
        if plan_asked:
            request += HANDOFF_PLAN_LINE.format(example=status_line(self._plan),
                                                ids=", ".join(str(step.id) for step in self._plan.steps))
        conversation.append({"role": "user", "content": request})
        mend = feature("handoff-retry")
        notes, source, truncated, retried, tokens = "", "model", False, False, 0
        response = self._notes_reply(conversation)
        if mend and response is not None and response.tool_calls and len(response.content.strip()) < MIN_HANDOFF_CHARS:
            # The system prompt says every reply calls a tool, and a small model may obey that over the request.
            retried = True
            tokens += response.usage.completion_tokens
            self._emit("notice", text="the notes reply called a tool instead; asking once more for text only")
            conversation.append({"role": "assistant", "content": response.content or "(a tool call, which was not run)"})
            conversation.append({"role": "user", "content":
                                 WRITE_HANDOFF_TEXT_ONLY if writing_record else HANDOFF_TEXT_ONLY})
            response = self._notes_reply(conversation)
        if response is not None:
            notes = response.content.strip()
            tokens += response.usage.completion_tokens
            truncated = response.finish_reason == "length" and len(notes) >= MIN_HANDOFF_CHARS
            if truncated and mend:
                self._emit("notice", text="the notes were cut off by the output limit; asking the model to go on")
                conversation.append({"role": "assistant", "content": response.content})
                conversation.append({"role": "user", "content": HANDOFF_GO_ON})
                more = self._notes_reply(conversation)
                if more is not None and more.content.strip():
                    tokens += more.usage.completion_tokens
                    notes = _joined(notes, more.content.strip())
        plan_line, plan_steps = False, 0
        if plan_asked and notes:
            statuses, rest = read_status_line(notes, self._plan)
            if statuses:
                plan_line, notes = True, rest
                plan_steps = self._align_plan(statuses)
        corrections = {"missing_paths": 0, "failed_checks": 0, "unmentioned_files": 0}
        correction_text = ""
        # Not for notes of a change of course: they leave the failing script and its files out on purpose.
        if notes and feature("handoff-corrections") and not writing_record and stuck is None:
            notes, compared = note_comparison(notes, self._files, self.checks)
            found = note_corrections(notes, self.workspace.root, compared)
            corrections = {key: len(entries) for key, entries in found.items()}
            correction_text = render_corrections(found)
            notes += correction_text
        if len(notes) - len(correction_text) < MIN_HANDOFF_CHARS:
            notes, source = self._digest(conversation, OUT_OF_CONTEXT), "digest"
            corrections = dict.fromkeys(corrections, 0)
        if source == "model" and feature("handoff-decisions"):
            if stuck is not None:  # what earlier sessions kept is about the course being left
                self.retained = {key: [] for key in self.retained}
            accumulate_notes(notes, self.retained)
        if writing_record:
            notes += "\n\n" + writing_record
        self._emit("handoff", source=source, notes=notes, truncated=truncated, retried=retried, tokens=tokens,
                   context=context, facts=None if writing_record else self.facts(),
                   plan_asked=plan_asked, plan_line=plan_line,
                   plan_steps=plan_steps, corrections=corrections, clean=clean)
        return notes, source

    def _align_plan(self, statuses: dict[int, str]) -> int:
        """Set the plan's statuses to those the notes' ``PLAN:`` line gives (H2f); how many steps changed.

        A step the program completed on a passing check stays completed: the line is the model's word. A
        step it newly calls completed is ``check`` when a passing run on the files as they are covers its
        check, else ``self``. This is not the model's Plan call, so nothing is said back to it.

        With ``step-evidence`` on (H3a), a step the line newly calls done whose check has not passed is held
        in progress instead: the rule only sees Plan calls, and measured, a handoff's line completed four
        steps whose inline checks never ran. The next session sees the step open with its check.

        Every step the line calls done is submitted for acceptance, as by a Plan call (H3d, ``step-rework``).
        """
        plan = self._plan
        state = self._state()
        self.rules.submitted([n for n, said in statuses.items() if said == "completed"], state)
        hold = feature("plan-checks") and state.guidance != "light" and self.rules.has("step-evidence", state)
        changed = 0
        for step in plan.steps if plan is not None else []:
            status = statuses.get(step.id)
            if status is None or (step.status == "completed" and step.by == "check"):
                continue
            by = self._judge_claim(step, "handoff", hold_unproven=step.status != "completed" and hold) \
                if status == "completed" else ""
            if status == "completed" and not by:
                status = "in_progress"
            if status == step.status:
                continue
            if by:
                self._mark_completed(step, by)
            else:
                step.status, step.by = status, ""
            changed += 1
        if changed:
            self._plan_moved()
            self._emit("plan", id="", **plan.to_event())
        return changed

    def _request_messages(self, conversation: Conversation) -> list[dict[str, Any]]:
        """Adapt only the outgoing copy, including notes requests and every model-switch path."""
        messages = conversation.messages()
        if self.memory is not None and not self.resolved.provider.is_local():
            content = messages[1]["content"]
            if isinstance(content, str):
                messages[1]["content"] = self.memory.for_cloud(content)
            else:
                content[0]["text"] = self.memory.for_cloud(content[0]["text"])
        return messages

    def _notes_reply(self, conversation: Conversation) -> ChatResponse | None:
        """One request for notes in the conversation as it is; ``None`` when it failed or was stopped."""
        try:
            response = self.client.chat(
                self._request_messages(conversation), self.schemas, thinking=False, mode=self.mode,
                max_tokens=scaled(HANDOFF_MAX_TOKENS, self._window()),
                on_delta=self._on_delta, stop_event=self.stop_event,
            )
        except (ModelError, Cancelled) as e:
            logger.info("handoff notes request failed: %s", e)
            return None
        self._account(response, conversation, handoff=True)  # its tokens and cost are the task's, like any step's
        return response

    # ----- model and tool plumbing ------------------------------------------

    def _emit(self, kind: str, **data: Any) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event({"type": kind, **data})
        except Exception:
            logger.exception("event sink failed")

    def _record_plan(self, plan: Plan, announce: bool = True) -> str:
        """Keep the plan the model recorded, noting for each step it newly completed who vouches for it.

        ``check``: a passing run on the files as they are covers the step's check. ``self``: the model's word.
        """
        first = self._plan is None
        earlier = {s.id for s in self._plan.steps if s.status == "completed"} if self._plan is not None else set()
        ticking = feature("plan-checks")
        unproven: list[Step] = []
        forced = ""  # checks that cannot fail, or are no command at all: not kept, and the model is told why
        for step in plan.steps:
            if not ticking or not step.check:
                continue
            page = step.check.startswith("ViewPage")
            passes = "" if page else always_passes(step.check)
            prose = (not_a_page(step.check, self.workspace.root) if page
                     else "" if passes else not_a_command(step.check, self.workspace.root))
            if passes or prose:
                said = PLAN_CHECK_ALWAYS_PASSES if passes else PLAN_CHECK_NOT_A_COMMAND
                forced += said.format(id=step.id, check=step.check, why=passes or prose)
                self._dropped[step.id] = (step.check, passes or prose)
                step.check = ""
            else:
                self._dropped.pop(step.id, None)  # a check that can say something replaced the dropped one
        before, self._shared = self._shared, (shared_checks(plan.steps, self.workspace.root) if ticking else {})
        if announce and self._shared and set(self._shared) != set(before):  # said when the sharing changes
            named = {s.id: s.check for s in plan.steps}
            for ids in sorted({tuple(ids) for ids in self._shared.values()}):
                forced += PLAN_CHECK_SHARED.format(ids=", ".join(map(str, ids)), check=named[ids[0]])
        held = []  # newly marked, but its review reopened it and no file has changed since
        for step in plan.steps:
            if step.status != "completed":
                step.by = ""
            elif step.id not in earlier and announce:
                by = self._judge_claim(step, "plan")
                if not by:
                    step.status, step.by = "in_progress", ""
                    held.append(step.id)
                    continue
                self._mark_completed(step, by)
                if ticking and step.check and by == "self" and step.id not in self._shared:
                    unproven.append(step)
        self._plan = plan
        self._plan_moved()
        self.checks.declared = {" ".join(step.check.split()) for step in plan.steps if step.check} if ticking else set()
        if announce:
            self._emit("plan", id=self._current_call, **plan.to_event())
        confirmed = self._confirm_plan(plan) if announce and first else ""
        if check_only_at_finish():
            if announce and self.step_unreviewed is not None:
                newly = [s.id for s in plan.steps if s.status == "completed" and s.id not in earlier]
                if newly:
                    self.step_unreviewed(newly)
            forced += "".join(PLAN_REOPENED_UNCHANGED.format(id=n) for n in held)
            return confirmed + forced
        reviewed = self._review_step() if announce else ""
        forced += "".join(PLAN_REOPENED_UNCHANGED.format(id=n) for n in held)
        if not unproven:
            return confirmed + forced + (reviewed or "")
        # Said where it can be acted on: the step is taken on the model's word, and one command would prove it.
        listed = "\n".join(f"{s.id}. `{s.check}`" for s in unproven[:PLAN_UNPROVEN_SHOWN])
        return confirmed + forced + PLAN_UNPROVEN.format(count=len(unproven), checks=listed) + (reviewed or "")

    def _confirm_plan(self, plan: Plan) -> str:
        """The task's first plan, put to the user once (H2h): approved, no answer, or changes sent as steering.

        Asked through AskUser's channel, so only when someone can answer; a sub-agent never asks. The plan is
        recorded either way: a change request reaches the model as the user's message on its next turn.
        """
        if (not self.plan_approval or self._asker is None or self.role != "main" or not plan.steps
                or not feature("plan-approval")):
            return ""
        answer = (self._asker(PLAN_APPROVAL_QUESTION.format(plan=plan.render()), [PLAN_APPROVAL_GO]) or "").strip()
        if not answer:
            self._emit("rule", rule="plan-approval", action="reminded", detail="plan not confirmed: no answer")
            return PLAN_APPROVAL_NONE
        if answer.casefold() == PLAN_APPROVAL_GO.casefold():
            self._emit("rule", rule="plan-approval", action="reminded", detail="plan approved by the user")
            return PLAN_APPROVAL_OK
        self.steer(answer)
        self._emit("rule", rule="plan-approval", action="reminded", detail="plan changes asked by the user")
        return PLAN_APPROVAL_CHANGE

    def _review_step(self, escalation: int | None = None) -> str | None:
        """The session owns checkpoints and review; the agent owns plan rollback and tool-result text."""
        if self.step_reviewer is None:
            return None
        result = self.step_reviewer(escalation)
        if result is None:
            return None
        if result.clean is not False:
            return ""
        self.memory_corrections.review(result.findings)
        if escalation is None:
            reopened = [s for s in self._plan.steps if s.id in result.rounds and result.rounds[s.id] == 1]
            for step in reopened:
                step.status, step.by = "in_progress", ""
                self._reopened[step.id] = self.checks.writes  # its check passed and the review disagreed
            if reopened:
                self._plan_moved()
                self._emit("plan", id=self._current_call, **self._plan.to_event())
        return "".join(f"\n\nReview of step {n} found: {result.findings}. Fix this before moving on."
                       for n in result.rounds)

    def _on_tool_output(self, text: str) -> None:
        self._emit("tool_output", id=self._current_call, text=text)

    def _on_delta(self, kind: str, text: str) -> None:
        self._emit(f"{kind}_delta", text=text)

    def _on_wait(self) -> None:
        self._emit("notice", text="waiting for a free model slot")

    def _account(self, response: ChatResponse, conversation: Conversation | None = None, handoff: bool = False, *,
                 reasoning_tokens_estimate: int = 0, thinking_cut_reason: str = "") -> None:
        model, usage = self.resolved.model, response.usage
        local = self.resolved.provider.is_local()
        self._context = usage.total or self._context
        self._total += usage.total
        # A server that does not say what it took from its cache (LM Studio) still has it: the conversation
        # only grows, so the last request of this session is a prefix of this one. Marked as an estimate.
        cached, estimated = min(usage.cached_tokens, usage.prompt_tokens), False
        if local and not usage.cached_reported and self._prev_prompt:
            cached, estimated = min(self._prev_prompt, usage.prompt_tokens), True
        # ...except at a session's start, where the system prompt may be cached from an earlier task or not.
        known = usage.cached_reported or estimated
        self._prev_prompt = usage.prompt_tokens
        # Priced on the model that actually ran this step, so a task that switched models adds up.
        # Cached input has a price of its own where one is set (DeepSeek: 1/50 of a miss), and DeepSeek
        # charges half outside its peak hours.
        reported_cached = min(usage.cached_tokens, usage.prompt_tokens)
        step_cost = ((usage.prompt_tokens - reported_cached) * model.price_input
                     + reported_cached * (model.price_cached or model.price_input)
                     + usage.completion_tokens * model.price_output) / 1_000_000
        step_cost *= price_factor(self.resolved.provider)
        self._cost += step_cost
        reminded = self.task_budget.add(step_cost)
        progress = chapter_progress(self.workspace.root) if self.mode == "write" else None
        parts = (self._parts.measure(conversation, self.schemas, self._skills_text, usage.prompt_tokens)
                 if conversation is not None else {})
        self._emit(
            "usage", step=self._steps, prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            reasoning_tokens=usage.reasoning_tokens, cached_tokens=cached, cache_estimated=estimated, cache_known=known,
            context_tokens=self._context, context_limit=self._window(), ttft=response.ttft,
            elapsed=response.elapsed, tokens_per_second=response.tokens_per_second,
            prefill_tokens_per_second=_prefill_rate(response, cached, not known),
            draft_tokens=usage.draft_tokens, draft_accepted=usage.draft_accepted,
            cost=step_cost, total_cost=self.task_budget.spent, model=model.name, local=local,
            handoff_at=self._threshold, total_tokens=self._total, **({"handoff": True} if handoff else {}),
            **({"context_parts": parts} if parts else {}),
            # What was asked for (H: who spends the time): a handoff or last-word request is the role's, thinking off.
            **({"role": self.role, "thinking": False} if handoff else self._request),
            **({"reasoning_tokens_estimate": reasoning_tokens_estimate, "thinking_cut_reason": thinking_cut_reason}
               if thinking_cut_reason else {}),
            **({"chapters": progress} if progress is not None else {}),
        )
        if reminded:
            budget = self.task_budget
            self._emit("rule", rule="budget", action="reminded",
                       detail=f"spent {dollars(budget.spent)} of the {dollars(budget.limit)} cost limit")
            self._emit("notice", text=f"past {REMIND_AT:.0%} of the cost limit: the model sees the budget in its "
                                      "status line from now on, to wrap up")

    def _step_budget(self, step_in_session: int, cut_off: int, reason: str = "",
                     thought: int = 0, output: int = 0) -> tuple[int, int, bool]:
        """``(output cap, thinking bound, thinking off)`` for the next attempt at a step.

        The first step of a session reads the task and plans the whole job, which is where a thinking model
        legitimately thinks longest, so a model may give it a larger cap (``max_output_tokens_first``).

        After a step that produced no tool call, the same step is tried again with half the thinking it was
        allowed, and -- when it was the output budget that ran out, not the thinking bound -- half of that
        too. A model with no bound of its own gets one for the retry: half of the *thought* tokens the
        stopped reply managed, so every rung is tighter than the last. A model with no output cap of its own
        (0: the service's applies) that still ran out gets half of the *output* the stopped reply generated.
        Only a second failure takes thinking away, because a step without it is a worse step.
        """
        model = self.resolved.model
        cap = model.max_output_tokens
        if step_in_session == 1 and model.max_output_tokens_first:
            cap = model.max_output_tokens_first
        cap = self._scaled_output(cap)
        thinking_base = (model.opening_thinking_tokens if self._opening and model.opening_thinking_tokens > 0
                         else model.max_thinking_tokens)
        think = scaled(thinking_base, self._window())
        if cut_off == 0:
            return cap, think, False
        if reason == "length":  # the whole output went somewhere; the thinking bound was not the one hit
            cap = max(MIN_RETRY_TOKENS, (cap or output) // 2)
        elif not think:
            think = thought  # bounded below by MIN_RETRY_THINKING, like a configured bound
        if think:
            think = max(MIN_RETRY_THINKING, think // 2)
        return cap, think, cut_off > 1 and model.thinking == "toggle"

    def _report_cut_off(self, step_in_session: int, cut_off: int, reason: str, cut_cap: int, thought: int = 0,
                        output: int = 0, guard: ThinkingGuard | None = None, last: bool = False) -> None:
        """Say why this step produced nothing: the page would otherwise just show a wall of thinking.

        ``cut_cap`` is the output cap the stopped reply was sent with (0: none, the service's own applied).
        *last*: no attempt follows, so none is announced (measured: a run's last notice said it would try with
        thinking off, and the task ended there).
        """
        model = self.resolved.model
        budget, think, quiet = self._step_budget(step_in_session, cut_off, reason, thought, output)
        if last:
            again = " No attempt is left for this step."
        elif quiet:
            again = " Trying this step again with thinking off."
        elif reason == "length":
            again = f" Trying this step again with half that budget ({budget:,} tokens)."
        else:
            again = f" Trying this step again on half the thinking ({think:,} tokens)."
        if guard is not None:
            circles = "went in circles while thinking: " if guard.reason == "circles" else ""
            what = f"{model.name} {circles}{guard.detail}, so the reply was stopped there"
        else:
            limit = f"output limit of {cut_cap:,} tokens" if cut_cap else f"service's output limit ({output:,} tokens)"
            what = f"the reply hit {model.name}'s {limit} while still thinking, so it called no tool"
        self._emit("notice", text=what + "." + again)

    def _nudge(self, finish_reason: str | None, guard: ThinkingGuard) -> str:
        """What to tell a model whose reply called no tool, by why it stopped."""
        if finish_reason not in ("length", "thinking"):
            return NUDGE
        if finish_reason == "length":
            nudge = CUT_OFF_NUDGE
        else:
            nudge = LOOP_NUDGE if guard.reason == "circles" else LONG_NUDGE
        if "Plan" in self.tools:
            return nudge + PLAN_HINT
        return nudge + FILE_HINT if nudge is LONG_NUDGE else nudge

    def _stuck_message(self, cut_off: int) -> str:
        if cut_off == 0:
            return "The model stopped calling tools without a result."
        model = self.resolved.model
        return (f"{model.name} kept thinking instead of calling a tool, on a shorter budget and with "
                "thinking off as well. Raise max_thinking_tokens (or max_output_tokens) in the model "
                "settings, or use a model that keeps its reasoning shorter.")

    def _call_model(self, conversation: Conversation, thinking: bool | None = None,
                    max_tokens: int | None = None, guard: ThinkingGuard | None = None) -> ChatResponse:
        retries = MAX_RETRIES_LOCAL if self.resolved.provider.is_local() else MAX_RETRIES
        for attempt in range(1, retries + 1):
            try:
                if guard is not None:
                    guard.reset()  # a retry is a new reply; what the failed one said is not a repeat
                return self.client.chat(
                    self._request_messages(conversation), self.schemas,
                    thinking=self.resolved.thinking if thinking is None else thinking, max_tokens=max_tokens,
                    effort=select_effort(self.resolved.model, thinking=False) if thinking is False else self.effort,
                    mode=self.mode, on_delta=self._on_delta, on_wait=self._on_wait, stop_event=self.stop_event, guard=guard,
                )
            except ContextOverflowError:
                raise
            except ModelError as e:
                if not e.retryable or attempt == retries:
                    raise
                delay = min(2 ** attempt, MAX_RETRY_DELAY)
                self._emit("retry", attempt=attempt, error=str(e), delay=delay)
                if self.stop_event.wait(delay):
                    raise Cancelled() from e
        raise AssertionError("unreachable")

    def _execute(self, call: ToolCall) -> tuple[str, list[str]]:
        """Run one tool call; return its text and any images (``data:`` URLs) it produced."""
        tool = self.tools.get(call.name)
        if tool is None:
            names = ", ".join([*self.tools, "finish"])
            return f"Error: unknown tool {call.name!r}. Available tools: {names}.", []
        try:
            args = call.parsed_arguments()
        except ValueError as e:
            return f"Error: the arguments are not a valid JSON object ({e}). Expected {tool.signature()}.", []
        self._current_call = call.id
        self._emit("tool_call", id=call.id, name=call.name, args=args)
        start = time.monotonic()
        state = self._state()
        self._bash_preapproved = False
        refusal = self.rules.before_tool(call, args, state)
        if refusal is not None:
            self._emit("tool_result", id=call.id, name=call.name, output=refusal, is_error=True,
                       elapsed=time.monotonic() - start, images=0)
            return refusal, []
        images: list[str] = []
        files: list[str] = []  # pictures the tool saved for the user, shown with the call (not sent to the model)
        caption = ""
        source = ""
        existed = True
        if call.name in ("Write", "Edit") and isinstance(args.get("file_path"), str):
            try:
                target = self.workspace.resolve(args["file_path"])
                existed = target.exists()
                self.checks.baseline.keep(target)  # its bytes before the task's first write to it
            except (ToolError, OSError, ValueError):
                pass  # the tool itself reports a path it will not take
        try:
            self._bash_preapproved = state.command_approved
            output, is_error = tool.call(args), False
            if isinstance(output, ToolOutput):
                output, images, files, caption, source = (
                    output.text, output.images, output.files, output.caption, output.source,
                )
        except ToolError as e:
            output, is_error = f"Error: {e}", True
        except Exception as e:  # a tool bug must not kill the task; the model sees it and adapts
            logger.exception("tool %s crashed", call.name)
            output, is_error = f"Error: {type(e).__name__}: {e}", True
        finally:
            self._bash_preapproved = False
        if not is_error and output:
            taint = feature("tainted-egress")
            if call.name in ("WebFetch", "WebSearch"):
                if taint:
                    self.task_taint.mark(call.name, str(args["query" if call.name == "WebSearch" else "url"]))
                if call.name == "WebFetch" and feature("citations"):
                    self.task_sources.read(args["url"].strip(), fetched_url(output))
            elif call.name == "ViewPage":
                url = str(args["url"])
                if urlsplit(url).scheme in ("http", "https") and not is_local(url):
                    if taint:
                        self.task_taint.mark(call.name, url)
                    if feature("citations"):
                        self.task_sources.read(url)
            elif call.name == "Read" and self.mode == "research" and self.role == "main" and feature("citations"):
                self._remember_read_pages(args, output)
        if call.name in ("Write", "Edit") and not is_error and isinstance(args.get("file_path"), str):
            written = self.workspace.display(self.workspace.resolve(args["file_path"]))
            if written not in self.files_written:
                self.files_written.append(written)
            created = self._files[written]["created"] if written in self._files else not existed
            self._files[written] = {"created": created, "step": self._steps}
            if written not in self._written_since_plan:
                self._written_since_plan.append(written)
            if not self._behind:  # the plan fell behind the work here
                self._behind, self._plan_step = True, self._steps
            self.checks.wrote(written)  # every check so far ran on files that have changed since
        previews = images if sum(len(i) for i in images) <= MAX_PREVIEW_CHARS else []
        self._emit("tool_result", id=call.id, name=call.name, output=output, is_error=is_error,
                   elapsed=time.monotonic() - start, images=len(images), **({"previews": previews} if previews else {}),
                   **({"files": files, "root": str(self.workspace.root)} if files else {}),
                   **({"caption": caption} if caption else {}),
                   **({"source": source} if source else {}))
        return output, images

    def _remember_read_pages(self, args: dict[str, Any], output: str) -> None:
        if number := args.get("page_number"):
            path = self.workspace.display(self.workspace.resolve(args["file_path"]))
            if output.startswith(f"{path} page {number} of "):
                self._read_pages.setdefault(path, set()).add(number)
        elif args.get("pages"):
            header, _, text = output.partition("\n")
            if "; text extracted from a " in header:
                pages = re.findall(r"^ *\d+\t--- page (\d+) ---", text, re.MULTILINE)
                path = self.workspace.display(self.workspace.resolve(args["file_path"]))
                self._read_pages.setdefault(path, set()).update(map(int, pages))
