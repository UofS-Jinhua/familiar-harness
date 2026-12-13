"""The rules layer: the harness's gates in one place, so a new rule does not touch the main loop.

Measured on local models (docs/harness-plan.md §1, invariant 42): what a rule says in the system prompt is
kept unreliably, and the mechanisms that work are the program refusing something and the program doing it
itself. A rule here sees the run's state (``RunState``) at four moments and may only add, never change:

* ``before_tool``: a string refuses the call; the string is the call's result (it starts with ``Error:``).
* ``after_tool``: a string is appended to the call's result. Setting ``ending`` as well ends the session
  after this round of tool calls, with notes as at the step limit (``Rules.ending`` / ``end_reason``).
* ``before_finish``: a string refuses finish. The gates are asked at once and the refusals are merged into
  one message, so a model is not made to hit five gates one step at a time; finish is refused at most
  ``MAX_FINISH_REFUSALS`` times a run (a pending steering message aside), then accepted as it is. Once those
  gates let it through, ``memory-from-corrections`` may give the task's single extra reminder.
* ``turn_end``: a string is appended after the status line of the turn's last tool result; it may also set ``ending``.

A rule never edits a message, the system prompt or the tool list (invariants 1 and 2), and refuses at most
``max_refusals`` times a run (``None``: every time). A refusal or reminder sends a ``rule`` event (``rule``,
``action``: refused / reminded / forced, ``detail``), which ``fam audit`` counts and the page shows as a
notice. A turn-end reminder withheld from the model records ``suppressed``. A command approved by
``tainted-egress`` records only its existing approval, not a ``rule`` event.

``FAMILIAR_RULES`` is for controlled comparisons (H13): ``off`` keeps only the builtin rules, a comma-separated
list keeps those plus the named ones, and ``all,-name`` keeps everything except the named non-builtin rule
or feature. Unset, everything is on. Harness behaviour controlled through ``feature`` uses the same setting.
"""

import json
import re
import subprocess
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar

from familiar.agent.research import MAX_CITATION_FINDINGS, CitationReport

from familiar.agent.checks import (
    CODE_SUFFIXES,
    PACKAGE_MANAGERS,
    REFUSAL_OUTPUT_CHARS,
    Check,
    CheckLog,
    canonical,
    check_of,
    covers,
    crashed,
    failed_over,
    lint_for,
    outcome,
    rerun_report,
    shared_checks,
)
from familiar.agent import escapes
from familiar.agent.escapes import TaskStart
from familiar.agent.writing import chapter_summaries, outline_parts, work_folder
from familiar.agent.prose_check import KINDS, MAX_FINDINGS, counts_text, findings
from familiar.prose import analyze_chapter, chapter_files, chapter_number, dice
from familiar.agent.prompts import (
    BASH_EDIT_REFUSED,
    BASH_VIEW_REFUSED,
    CHECKS_BLOCK_FINISH,
    DIAGNOSTICS_FOUND,
    DIAGNOSTICS_SAME,
    ESCAPE_HATCHES_FOUND,
    EXCLUDED_INSTRUCTION_DIRS,
    LINT_BLOCKS_FINISH,
    MAX_SCOPED_INSTRUCTION_TOKENS,
    MEMORY_CHECKS_AFTER_PREFERENCE,
    MEMORY_CHECKS_FROM_CORRECTIONS,
    MEMORY_FROM_CORRECTIONS,
    ORIGINAL_PASSES,
    PAGE_EXPECT_HINT,
    PAGE_GONE,
    PAGE_REPLAY,
    PLAN_OPEN_BLOCKS_FINISH,
    PLAN_REQUIRED,
    PLAN_REQUIRED_NOTE,
    PLAN_STALE,
    PLAN_STALE_BLOCKED,
    PLAN_STALE_CHECK,
    PLAN_STALE_FILES,
    PLAN_STALE_MISSING,
    PLAN_STALE_RAN,
    POINTER_BLOCKS_FINISH,
    RERUN_BLOCKS_FINISH,
    REWORK,
    REWORK_LIGHT,
    REWORK_LIMIT,
    REWORK_RESERVE,
    REWORK_STOP,
    STALL_REMINDER,
    STALL_STOP,
    STEERING_BLOCKS_FINISH,
    STEPS_LEFT_EARLY,
    STEPS_LEFT_LAST,
    STEP_EVIDENCE_CHECKS,
    STEP_EVIDENCE_FAILURES,
    STEP_EVIDENCE_MISSING,
    STEP_EVIDENCE_NOT_RUN,
    STEP_EVIDENCE_RAN,
    STEP_EVIDENCE_REPLACE,
    STEP_EVIDENCE_REFUSED,
    STEP_DRIVER_ACCEPT,
    STEP_DRIVER_CHECK,
    STEP_DRIVER_FAILED,
    STEP_DRIVER_HOLD,
    STEP_DRIVER_INVALID,
    STEP_DRIVER_LATER,
    STEP_DRIVER_NO_CHECK,
    STEP_DRIVER_NOT_RUN,
    STEP_DRIVER_SHARED,
    STUCK_TEST_HOLD,
    PLAN_STALE_SHARED,
    instruction_sources,
    truncate_instruction,
)
from familiar import hooks
from familiar.config import env, home_dir
from familiar.memory import CHECK, MemoryItem, checks_enabled
from familiar.models.registry import Resolved
from familiar.models.types import ToolCall
from familiar.tools import diagnostics
from familiar.tools.base import ToolError
from familiar.tools.browser import ACTIONS, step_kind
from familiar.tools.plan import MARKS, Plan, Step, merge_plan
from familiar.tools.shell import Approver, egress_reason, guard_command
from familiar.tools.shell_syntax import command_name, file_tool_substitute, shell_commands
from familiar.tools.workspace import Workspace
from familiar.worktree import git

RULES_ENV = "FAMILIAR_RULES"
MAX_FINISH_REFUSALS = 2  # per run; a steering message waiting to be read refuses finish regardless
ALL_MODES = ("code", "research", "write", "chat", "reader")
REFUSED_PREFIX = "Error: finish rejected. "
# Phrases that send the reader to a reply other than the summary. Only these: "如下" or "as follows" are
# followed by the content itself, so they are not pointers.
POINTERS = ("详见", "见上文", "见下文", "见正文", "回复正文", "正文中", "见上方", "见下方", "如上所述", "上面的回复",
            "see above", "see below", "see the reply", "see my reply", "in my reply", "reply body",
            "details above", "detailed above", "answer above", "as described above")
POINTER_SUMMARY_CHARS = 800  # a summary longer than this carries its content, whatever it also says


def points_elsewhere(summary: str) -> str | None:
    """The phrase with which a short summary refers the user to a reply that is not the summary, if any."""
    if len(summary) > POINTER_SUMMARY_CHARS:
        return None
    lowered = summary.lower()
    return next((phrase for phrase in POINTERS if phrase in lowered), None)


def guidance_of(resolved: Resolved) -> str:
    """How firmly the harness holds this model (docs/harness-plan.md §3): its ``guidance``, else by where it runs.

    A local model gets ``strict``, a cloud one ``standard``; ``light`` is only ever the user's choice. The
    level changes what the harness does, never the system prompt's text (invariant 2).
    """
    return resolved.model.guidance or ("strict" if resolved.provider.is_local() else "standard")


@dataclass
class MemoryCorrections:
    """Task-level review count and the one memory reminder, retained across sessions and fix passes."""

    review_issues: int = 0
    reminded: bool = False

    def review(self, findings: str) -> None:
        # Reviewers are asked for a numbered list; an unnumbered negative verdict is one finding.
        self.review_issues += len(re.findall(r"^\s*\d+[.)]\s+", findings, re.MULTILINE)) or 1


@dataclass
class RunState:
    """What rules may look at. Rules never see or touch the conversation itself."""

    mode: str
    guidance: str  # strict / standard / light (docs/harness-plan.md §3)
    read_only: bool
    subagent: bool
    step: int
    plan: Plan | None
    checks: CheckLog
    tainted: bool = False
    taint_origin: str = ""
    approver: Approver | None = None
    command_approved: bool = False  # this call only: the merged Bash approval already succeeded
    files_written: list[str] = field(default_factory=list)  # task-level: distinct paths Write / Edit changed
    created: frozenset[str] = frozenset()  # of those, the ones the task itself made (Continues included)
    steering_pending: bool = False
    wrote_visible_text: bool = False  # some reply of this session has text the user sees (not only thinking)
    implicit: bool = False  # before_finish for a reply that called no tool, not for a finish call
    rerun_failed: list[Check] = field(default_factory=list)  # checks the program just ran again that failed
    citations: CitationReport | None = None
    max_steps: int = 0  # the run's step limit (0: unknown)
    fix_pass: bool = False  # a later run of the same task: a review's fix pass, which works from the findings
    # The run's step of the first write after the plan last changed (a Plan call, or a tick by the program):
    # where the plan fell behind the work. Meaningful while ``written_since_plan`` is not empty.
    plan_step: int = 0
    written_since_plan: list[str] = field(default_factory=list)  # distinct files written since then
    workspace: Workspace | None = None  # to look at the project's files and configuration; rules run nothing in it
    # Where to count escape hatches from (H42). None: compare each file with itself before this run first wrote it.
    task_start: TaskStart | None = None
    edit_diagnostics: bool = True  # the user's edit_diagnostics setting (H4); FAMILIAR_DIAGNOSTICS=off as well
    extendable: bool = False  # reaching the step limit now would likely extend it (H18c): no wrap-up marks yet
    tool_calls: list[ToolCall] = field(default_factory=list)  # this turn, in task call order (including refused calls)
    steps_before: int = 0  # steps used by earlier runs of this task (review fix passes)
    # H25: the agent runs a step's check for the program and ticks the step when it passes; rules call it as they
    # call ``escalate`` and run nothing themselves. ``(outcome, detail)``: "ticked", "failed" (detail: the command,
    # its exit code and the end of its output), "open" (not run now, and known not to be done) or "not_run",
    # "invalid", "shared" (it cannot tell; detail: why). None when the program does not run them.
    run_check: Callable[[Step, str], tuple[str, str]] | None = None
    finishing: bool = False  # this turn already accepted finish: no further reminder or early stop
    escalate: Callable[[int], str | None] | None = None
    loaded_instructions: set[Path] = field(default_factory=set)  # this agent's current conversation
    instructions: list[dict] = field(default_factory=list)  # files discovered by this call, for its event
    prose: dict | None = None  # this call's chapter check, for its event
    steers: list[str] = field(default_factory=list)
    step_driver: bool = False  # the user's step_driver setting (H48)
    deferred: set[str] = field(default_factory=set)  # the agent's own: scripts it wrote that keep failing (H49)
    memory_corrections: MemoryCorrections = field(default_factory=MemoryCorrections)
    remember: list[MemoryItem] | None = None  # cleaned proposals of an explicit main-agent finish; None: no parameter
    project_root: Path | None = None  # the user's folder (the worktree's original); its .familiar/hooks.yaml (H12)


class Rule:
    """One gate. Override the hooks it needs; the others do nothing."""

    name = ""
    after_action = "reminded"
    max_refusals: int | None = 1  # per run; None: no limit
    modes: tuple[str, ...] = ("code",)
    read_only = False  # applies to agents that cannot write
    subagents = True  # applies to sub-agents
    builtin = False  # predates the rules layer: FAMILIAR_RULES=off keeps it
    opt_in = False  # on only when FAMILIAR_RULES names it (``opted_in``), not under ``all``
    capped = True  # its finish refusals count toward MAX_FINISH_REFUSALS
    text_switch = ""  # -name in FAMILIAR_RULES withholds the reminder from the model while the rule still runs
    # Set by a rule whose turn_end or after_tool speaks rarely: each time is then recorded as a ``reminded``
    # event with this detail ({said}: the first sentence of what turn_end added, the first line of after_tool's
    # own content). A rule that adds to every turn records nothing.
    reminds = ""
    # Set by after_tool or turn_end to end the session after this round of tool calls, as the step limit does: the
    # sentence the result gives as the reason. ``Rules`` takes it over (``Rules.ending``) and records it.
    ending = ""
    end_reason = ""

    def applies(self, state: RunState) -> bool:
        return (state.mode in self.modes and (self.read_only or not state.read_only)
                and (self.subagents or not state.subagent))

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        return None

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        return ""

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        """``(message to the model, detail for the event)`` to refuse finish, or ``None``."""
        return None

    def turn_end(self, state: RunState) -> str:
        return ""

    def start_over(self) -> None:
        """The session this rule ended goes on as a fresh one: what it counted starts again."""

    def reminder_detail(self, text: str) -> str:
        return self.reminds.format(said=text.strip().strip("[]").split(". ")[0])

    def refusal_detail(self, text: str) -> str:
        return text.splitlines()[0]


class ChapterSummary(Rule):
    """Hold each new chapter once for missing earlier summaries, and finish once for changed chapters."""

    name = "chapter-summary"
    modes = ("write",)
    max_refusals = None  # separate one-shot gates per new chapter and for finish

    def __init__(self):
        self.blocked: set[tuple[Path, int]] = set()
        self.finish_refused = False

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        if call.name != "Write" or not isinstance(args.get("file_path"), str):
            return None
        work, _ = work_folder(state.workspace.root)
        path = state.workspace.resolve(args["file_path"])
        number = chapter_number(path)
        if work is None or path.parent != work or number is None or (work, number) in self.blocked:
            return None
        files = chapter_files(work)
        if files and number > chapter_number(files[-1]):
            missing = sorted({chapter_number(p) for p in files} - chapter_summaries(work).keys())
            if missing:
                self.blocked.add((work, number))
                return (f"Error: summary.md is missing chapter section(s) {', '.join(map(str, missing))}. "
                        "Append their four-line summaries before starting the next chapter.")
        return None

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if is_error or call.name != "Write" or not isinstance(args.get("file_path"), str):
            return ""
        work, _ = work_folder(state.workspace.root)
        path = state.workspace.resolve(args["file_path"])
        number = chapter_number(path)
        if work is None or path.parent != work or number is None:
            return ""
        return (f"\n\nAppend chapter {number}'s four-line section to summary.md; "
                "update characters.md only if characters changed.")

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        if not success or self.finish_refused:
            return None
        work, _ = work_folder(state.workspace.root)
        if work is None:
            return None
        changed = {state.workspace.resolve(p) for p in state.files_written}
        missing = sorted({chapter_number(p) for p in chapter_files(work) if p in changed} - chapter_summaries(work).keys())
        if not missing:
            return None
        self.finish_refused = True
        detail = f"summary.md is missing chapter section(s) {', '.join(map(str, missing))} for chapters changed in this task"
        return f"Error: finish rejected. {detail}. Append their four-line summaries, then finish again.", detail


class ProseCheck(Rule):
    """Offer one revision per work/chapter in a task; later writes only measure what remains."""

    name = "prose-check"
    modes = ("write", "chat")

    def __init__(self):
        self.requested: set[tuple[Path, int]] = set()

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if is_error or call.name not in ("Write", "Edit") or not isinstance(args.get("file_path"), str):
            return ""
        work, _ = work_folder(state.workspace.root)
        path = state.workspace.resolve(args["file_path"])
        number = chapter_number(path)
        if work is None or path.parent != work or number is None:
            return ""
        found = findings(analyze_chapter(path, [p for p in chapter_files(work) if p != path]))
        counts = {kind: sum(k == kind for k, _ in found) for kind in KINDS}
        key = work, number
        revision = key in self.requested
        state.prose = {"work": work.relative_to(state.workspace.root).as_posix(), "chapter": number,
                       "round": "revision" if revision else "check", "counts": counts,
                       "reported": 0 if revision else min(len(found), MAX_FINDINGS)}
        if revision:
            return f"\n\nafter revision: {counts_text(counts)}"
        if not found:
            return ""
        self.requested.add(key)
        return ("\n\nProse check:\n" + "\n".join(text for _, text in found[:MAX_FINDINGS])
                + "\nUse Edit only on these passages; do not rewrite the whole chapter, which can bring the same issues back. "
                "Reasonable choices may stay (for example, a character's catchphrase); no explanation is needed.")


CARD_FIELDS = (("What changes", "这一章要改变什么"), ("New", "新出现的东西"), ("Picks up from", "从哪接"),
               ("Ends on", "落在哪"))
SIMILAR_CARDS = 0.6  # Dice of two cards' "what changes": at or above, they set out to do the same thing
MAX_SIMILAR_CARDS = 3


def _card_field(card: str, names: tuple[str, ...]) -> str | None:
    """The text after a field name and colon at the start of a line (list marker and bold allowed), or None."""
    pattern = (r"^[ \t>]*(?:[-*+][ \t]+|\d+[.)][ \t]+)?(?:\*\*|__)?[ \t]*(?:"
               + "|".join(map(re.escape, names)) + r")[ \t]*(?:\*\*|__)?[ \t]*[:：](.*)$")
    found = re.search(pattern, card, re.IGNORECASE | re.MULTILINE)
    return found[1].strip(" \t*_") if found else None


class ChapterCards(Rule):
    """After outline.md is written: cards not recognised, fields missing, chapters set to do the same thing."""

    name = "chapter-cards"
    modes = ("write", "chat")
    reminds = "chapter cards: {said}"

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if is_error or call.name not in ("Write", "Edit") or not isinstance(args.get("file_path"), str):
            return ""
        path = state.workspace.resolve(args["file_path"])
        if path.name != "outline.md":
            return ""
        _, cards = outline_parts(path.parent)
        if not cards:
            return ("\n\nChapter cards in outline.md: none recognised.\nGive each chapter a card: a heading "
                    '"## Chapter N: Title" ("## 第 N 章：标题" in Chinese) followed by four lines, each starting with '
                    "its field name and a colon: " + ", ".join(f"{en} ({zh})" for en, zh in CARD_FIELDS) + ".")
        problems = []
        changes = {}
        for number, card in sorted(cards.items()):
            missing = [f"{en} ({zh})" for en, zh in CARD_FIELDS if _card_field(card, (en, zh)) is None]
            if missing:
                problems.append(f"- Chapter {number} is missing: {', '.join(missing)}.")
            changes[number] = _card_field(card, CARD_FIELDS[0]) or ""
        similar = sorted(((dice(changes[a], changes[b]), a, b) for a in changes for b in changes
                          if a < b and changes[a] and changes[b]), key=lambda pair: (-pair[0], pair[1], pair[2]))
        problems.extend(f"- Chapters {a} and {b} set out to do nearly the same thing (What changes)."
                        for score, a, b in similar[:MAX_SIMILAR_CARDS] if score >= SIMILAR_CARDS)
        if not problems:
            return ""
        return f"\n\nChapter cards in outline.md: {len(cards)} recognised.\n" + "\n".join(problems)


class ScopedInstructions(Rule):
    """Append local project rules once per conversation, after a successful file operation."""

    name = "scoped-instructions"
    modes = ALL_MODES
    read_only = True

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if is_error or call.name not in ("Read", "Edit", "Write", "Grep"):
            return ""
        target = str(args.get("path" if call.name == "Grep" else "file_path", ""))
        if not target:
            return ""
        root = state.workspace.root
        lexical = root / target
        path = lexical.resolve()
        if not path.is_relative_to(root) or EXCLUDED_INSTRUCTION_DIRS.intersection(
            part.casefold() for part in lexical.parts + path.parts
        ):
            return ""
        directory = path if path.is_dir() else path.parent
        directories = []
        while directory != root:
            directories.append(directory)
            directory = directory.parent
        added = []
        for directory in reversed(directories):
            for source, text in instruction_sources(directory, root):
                resolved = (root / source).resolve()
                if resolved in state.loaded_instructions:
                    continue
                state.loaded_instructions.add(resolved)
                item = truncate_instruction(source, text, MAX_SCOPED_INSTRUCTION_TOKENS)
                metadata = item.metadata()
                state.instructions.append(metadata)
                if call.name == "Read" and path == resolved:
                    continue
                scope = metadata["scope"]
                block = f"\n\n[Project rules from {source}; they apply to files under {scope}/]\n{item.text}"
                if item.truncated:
                    block += (f"\n[Cut here: {source} goes on from line {item.next_line} (of {item.lines}). "
                              "Read the rest when the task touches what it may cover.]")
                added.append(block)
        return "".join(added)


class TaintedEgress(Rule):
    """After web content, literal data-sending and credential-reading commands need approval."""

    name = "tainted-egress"
    max_refusals = None
    modes = ALL_MODES
    read_only = True

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        if call.name != "Bash" or not state.tainted:
            return None
        command = str(args.get("command", ""))
        reason = egress_reason(command)
        if reason is None:
            return None
        self._detail = reason
        reason += f" and this task has read web content via {state.taint_origin}"
        try:
            guard_command(command, state.workspace, state.approver, reason)
        except ToolError as error:
            return (f"Error: {error} Do not try another spelling or command to bypass this refusal. "
                    "If needed, ask the user to do it themselves in your final reply.")
        state.command_approved = True
        return None

    def refusal_detail(self, text: str) -> str:
        return self._detail


class SteeringBeforeFinish(Rule):
    """The user wrote while the model was finishing: it reads that first (no limit, outside the cap)."""

    name = "steering-before-finish"
    max_refusals = None
    modes = ALL_MODES
    read_only = True
    builtin = True
    capped = False

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        if state.steering_pending and not state.implicit:
            return STEERING_BLOCKS_FINISH, "finish refused: the user sent a message, shown next"
        return None


class PointerFinish(Rule):
    """A summary that only points to a reply drafted in thinking, which the user never sees."""

    name = "pointer-finish"
    modes = ALL_MODES
    read_only = True
    builtin = True

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        # The answer was drafted in thinking, which is not shown (nor sent back, but to DeepSeek), and finish
        # only says where it supposedly is. Once: a model that insists may know better.
        pointer = points_elsewhere(summary)
        if pointer and not state.wrote_visible_text:
            return (POINTER_BLOCKS_FINISH.format(pointer=pointer),
                    f"finish pointed to a reply that does not exist ({pointer!r}); asked again")
        return None


class ChecksBeforeFinish(Rule):
    """finish(success=true) while a check's latest run failed (agent/checks.py, invariant 63)."""

    name = "checks-before-finish"
    modes = ALL_MODES
    builtin = True

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        # A failure the program found by running the check again is the stale-checks rule's to report. Not
        # refused over: a failure the original code shares, nor one of a script deleted since (design 2b, 2c).
        ws = state.workspace
        failing = [c for c in state.checks.unresolved() if c.by == "author" and not c.preexisting
                   and not state.checks.superseded(c) and (ws is None or state.checks.gone(c, ws) is None)]
        if not success or not failing:
            return None
        lines = []
        for c in failing:
            note = ORIGINAL_PASSES if c.original == "passed" else ""
            if state.checks.unrepeatable(c):
                if c.args is not None:
                    note = PAGE_GONE
                else:
                    reason = state.checks.unrepeatable_reason(c)
                    note = (f" -- {reason}; run an equivalent check on the current files, "
                            "or say in the summary why it no longer applies")
            lines.append(f"- `{c.command}` (exit code {c.exit_code}){note}")
        return (CHECKS_BLOCK_FINISH.format(checks="\n".join(lines)),
                f"finish refused once: {len(failing)} check(s) still failing")


class StaleChecks(Rule):
    """finish(success=true) after the program ran the out-of-date checks again and some failed (H14).

    The agent runs them (``CheckLog.refresh``) at every such finish while this rule is on, so a change that
    was not tested again costs the model no step when it is fine; this rule only reports the failures, once.
    """

    name = "stale-checks"

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        failed = [c for c in state.rerun_failed if not c.preexisting]  # the original code fails the same way
        if not success or not failed:
            return None
        listed = ", ".join(f"`{c.command}`" for c in failed)
        replayed = any(state.checks.unrepeatable(c) for c in failed)
        broke = "".join(f"\n\n`{c.command}`{ORIGINAL_PASSES}." for c in failed if c.original == "passed")
        return (RERUN_BLOCKS_FINISH.format(runs=rerun_report(failed, REFUSAL_OUTPUT_CHARS))
                + ("\n\n" + PAGE_REPLAY if replayed else "") + broke,
                f"finish refused once: the program ran the checks again and {listed} failed")


class StepReserve(Rule):
    """Near the step limit, say so after the status line: once with room to finish a step, once at the end (H18b).

    A limit too small for a mark to mean anything has none: the early one needs ``EARLY_FROM`` steps in all,
    the last one ``LAST_FROM``.
    """

    name = "step-reserve"
    max_refusals = 0
    modes = ("code", "research", "write")
    read_only = True  # a reviewer that runs out of steps gives no verdict at all
    reminds = "{said}: the model was told to wrap up"
    EARLY, LAST = 10, 3
    EARLY_FROM, LAST_FROM = 30, 8

    def turn_end(self, state: RunState) -> str:
        if state.extendable:  # the limit is about to move (H18c): the marks come before the hard cap instead
            return ""
        left = state.max_steps - state.step
        if left == self.EARLY and state.max_steps >= self.EARLY_FROM:
            return STEPS_LEFT_EARLY.format(left=left, limit=state.max_steps)
        if left == self.LAST and state.max_steps >= self.LAST_FROM:
            return STEPS_LEFT_LAST.format(left=left, limit=state.max_steps)
        return ""


def project_path(ws: Workspace, command: str, path: str) -> Path | None:
    """Where *path* in *command* points inside the project, or ``None`` when it is outside or cannot be told.

    Relative to the working directory, else to a directory the command ``cd``s into first. A path with a
    variable or a glob in it resolves to nothing that exists, which is the cautious answer here.
    """
    try:
        found = [ws.resolve(path)]
        if not Path(path.strip("'\"")).is_absolute() and not path.startswith(("/", "~")):
            for group in shell_commands(command):
                if command_name(group) == "cd" and len(group) > 1 and not group[1].operator:
                    found.insert(0, ws.resolve(group[1].value) / path)  # a file not there yet is where the cd went
        inside = [p for p in found if ws.contains(p)]
    except (OSError, ValueError, RuntimeError):
        return None
    return next((p for p in inside if p.exists()), inside[0] if inside else None)


class FileTools(Rule):
    """Bash doing the file tools' work: viewing a project file, or writing one (H5).

    Going around Read leaves no record for the read-before-edit check and puts a whole file into the
    context; going around Edit and Write leaves the record stale. What counts is ``file_tool_substitute``'s
    call, narrowed by a look at the disk: a view is refused only of a file that exists in the project, a
    write only inside it. The limits are per task and per kind, kept here (``max_refusals`` is per run and
    per rule): the first ``VIEWS`` views and the first ``EDITS`` shell write are refused, later ones run,
    so a bulk replacement keeps a way through. Nothing more is needed after that: the file changed on
    disk, and ``Workspace.staleness`` asks for a new Read before the next Edit.
    """

    name = "file-tools"
    max_refusals = None
    VIEWS, EDITS = 2, 1

    def __init__(self) -> None:
        self._refused = {"view": 0, "edit": 0}

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        ws = state.workspace
        if call.name != "Bash" or ws is None:
            return None
        command = str(args.get("command") or "")

        def tracked(path: str) -> bool:
            target = project_path(ws, command, path)
            if target is None or not target.is_file():
                return False
            try:  # the only thing run here, and only for a redirect over a file that exists
                return git.succeeds("ls-files", "--error-unmatch", "--", str(target), cwd=target.parent)
            except (OSError, subprocess.SubprocessError):
                return False

        found = file_tool_substitute(command, tracked)
        if found is None:
            return None
        kind, path = found
        target = project_path(ws, command, path)
        if target is None or (kind == "view" and not target.is_file()):
            return None
        if ws.display(target).startswith("tmp/"):  # scratch reached through a cd: `cd tmp && printf x > a.json`
            return None
        if self._refused[kind] >= (self.VIEWS if kind == "view" else self.EDITS):
            return None
        self._refused[kind] += 1
        return (BASH_VIEW_REFUSED if kind == "view" else BASH_EDIT_REFUSED).format(path=ws.display(target))


class EditDiagnostics(Rule):
    """Right after a Write or Edit: what is plainly wrong with that file (tools/diagnostics.py, H4).

    Appended to the result of the edit that caused it, so the error is met in the same step and not at
    finish. A file without a problem adds nothing. The linter's findings are not repeated when the next
    edit of the file leaves them exactly as they were (findings from before the task would otherwise come
    back after every edit); a syntax error is always said again. Not a check of the author's: the check
    log and the verdict do not see it.
    """

    name = "edit-diagnostics"
    max_refusals = 0
    reminds = "{said}"

    def applies(self, state: RunState) -> bool:
        return super().applies(state) and not check_only_at_finish()

    def __init__(self) -> None:
        self._said: dict[Path, str] = {}

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        ws = state.workspace
        if (call.name not in ("Write", "Edit") or is_error or ws is None
                or not diagnostics.enabled(state.edit_diagnostics)):
            return ""
        try:
            path = ws.resolve(str(args.get("file_path") or ""))
        except (OSError, ValueError, RuntimeError):
            return ""
        if not path.is_file():
            return ""
        found = diagnostics.diagnose(ws, path)
        previous, self._said[path] = self._said.get(path), found
        if not found:
            return ""
        if found == previous and found.startswith(diagnostics.RUFF_HEADER):
            return DIAGNOSTICS_SAME.format(path=ws.display(path))
        return DIAGNOSTICS_FOUND.format(path=ws.display(path), found=found)


class LintBeforeFinish(Rule):
    """finish(success=true) on changed code that the project's linter has not seen since (H6).

    Measured in the reference design: 7 of 10 code tasks skipped the lint its prompt asked for. Held to it
    only where it can be done: the project configures a linter for the language that was changed and the
    tool is installed (``checks.lint_for``). A lint run from before the latest change is run again by the
    program at finish with the other out-of-date checks (H14), so this fires only when none ran at all.
    Off at ``light`` guidance.
    """

    name = "lint-before-finish"
    SHOWN = 3  # changed files named in the refusal

    def applies(self, state: RunState) -> bool:
        return super().applies(state) and state.guidance != "light"

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        code = [f for f in state.files_written if f.lower().endswith(CODE_SUFFIXES)]
        if not success or not code or state.workspace is None or state.checks.linted():
            return None
        command = lint_for(state.workspace, code)
        if command is None:
            return None
        more = f" and {len(code) - self.SHOWN} more" if len(code) > self.SHOWN else ""
        return (LINT_BLOCKS_FINISH.format(files=", ".join(code[:self.SHOWN]) + more, command=command),
                f"finish refused once: code was changed and `{command}` has not run since")


class EscapeHatches(Rule):
    """finish(success=true) over lines this task added that silence a check instead of satisfying it (H23).

    A check's exit code says it is green, not how it got there: ``# noqa``, ``@ts-ignore``, a skipped test or an
    ``except: pass`` turn it green too, and the next task copies them (``agent/escapes.py``). With a task start,
    compare against that start, including files changed by earlier runs of a Continue or by Bash; otherwise,
    compare each code file with itself before the current run first wrote it. Asked once a task;
    the model may keep them with a reason. ``light`` guidance only records them (``AgentResult.escape_hatches``).
    """

    name = "escape-hatches"
    # Limited by the rule itself, once a task: a rule out of refusals is not asked before tools, where it counts.
    max_refusals = None
    SHOWN = 5

    def __init__(self) -> None:
        self._before: dict[Path, Counter[tuple[str, str]]] = {}
        self._asked = False

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        if call.name in ("Write", "Edit") and state.workspace is not None:
            try:
                path = state.workspace.resolve(str(args.get("file_path") or ""))
            except (OSError, ValueError, RuntimeError, ToolError):
                return None
            if escapes.covered(path) and path not in self._before:
                self._before[path] = escapes.baseline(path, PurePosixPath(state.workspace.display(path)))
        return None

    def added(self, ws: Workspace, start: TaskStart | None) -> list[str]:
        """The escape hatches this task added, as ``path:line: label: line``."""
        baselines = self._before.copy()
        if start is not None:
            for relative in start.changed():
                path = ws.resolve(relative)
                if not escapes.covered(path) or not ws.contains(path):
                    continue
                count = escapes.start_count(start, relative)
                if count is not None:
                    baselines[path] = count
        found = []
        for path, before in baselines.items():
            relative = ws.display(path)
            found.extend(f"{relative}:{number}: {label}: {line[:120]}"
                         for number, label, line in escapes.added(path, PurePosixPath(relative), before))
        return found

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        if not success or self._asked or state.guidance == "light" or state.workspace is None:
            return None
        found = self.added(state.workspace, state.task_start)
        if not found:
            return None
        self._asked = True
        more = f"\n- ... and {len(found) - self.SHOWN} more" if len(found) > self.SHOWN else ""
        listed = "\n".join(f"- {entry}" for entry in found[:self.SHOWN]) + more
        return (ESCAPE_HATCHES_FOUND.format(count=len(found), listed=listed),
                f"finish refused once: {len(found)} escape hatch(es) added")


class PageChecks(Rule):
    """A ViewPage call that tried the page and read a value back, but named no value to expect (H14b).

    Measured: 11 of 11 looks at a page under test clicked, read a value with ``eval`` and left the judging
    to the model, so the program had nothing to record and the task stayed unverified. The note says, in
    that call's result, how to have the program compare. While this rule is on, a call that does carry an
    ``expect`` is logged as a check (``CheckLog.observe``; the agent asks ``Rules.has``).
    """

    name = "page-checks"
    max_refusals = 0
    reminds = "the page was tried without an expected value: told how to have the result recorded"

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if call.name != "ViewPage" or is_error or check_only_at_finish():
            return ""
        steps = args.get("steps")
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except ValueError:
                return ""
        kinds = [step_kind(step) for step in steps] if isinstance(steps, list) else []
        read = [value for kind, value, _ in kinds if kind == "eval"]
        if not read or any(expects for _, _, expects in kinds) or not any(kind in ACTIONS for kind, _, _ in kinds):
            return ""
        return PAGE_EXPECT_HINT.format(expression=json.dumps(str(read[-1]), ensure_ascii=False))


NOT_SOURCE = (".toml", ".cfg", ".ini", ".json", ".yaml", ".yml", ".lock", ".md", ".rst", ".txt")


def _changed(files: list[str]) -> list[str]:
    """The source files a task changed: not scratch under ``tmp/``, nor configuration, dotfiles and docs.

    Measured: a scaffold of a module and its test was refused at its ``.gitignore``, the fourth file after
    a ``pyproject.toml``. Such files come with any small job and say nothing about how far it spreads.
    """
    kept = []
    for path in files:
        clean = path.replace("\\", "/")
        name = clean.rsplit("/", 1)[-1].lower()
        if not clean.startswith("tmp/") and not name.startswith(".") and not name.endswith(NOT_SOURCE):
            kept.append(path)
    return kept


class PlanRequired(Rule):
    """Writing the ``FILES``-th distinct file of a task that has recorded no plan (H2b).

    Measured over 187 stored code tasks: of the 9 that wrote three or more files without a plan, all
    succeeded and 6 wrote exactly three (a module, its test and a pyproject.toml: honest small jobs), while
    28 of the 31 tasks that reached four files had a plan. So the mark is the fourth file, not the third.
    Refused once a run; the same call sent again is written. ``light`` guidance is only told, after the
    write. Not for a review's fix pass, which works from the findings, nor for a sub-agent, whose task is
    one piece of its caller's plan.
    """

    name = "plan-required"
    subagents = False
    reminds = "a file was written without a plan: the model was told to record one"
    FILES = 4

    def _due(self, call: ToolCall, args: dict[str, Any], state: RunState, written: bool) -> str | None:
        """The path of the write that makes this task a ``FILES``-file one without a plan, or ``None``."""
        ws = state.workspace
        if call.name not in ("Write", "Edit") or state.plan is not None or state.fix_pass or ws is None:
            return None
        try:
            path = ws.display(ws.resolve(str(args.get("file_path") or "")))
        except (OSError, ValueError, RuntimeError):
            return None
        earlier = [f for f in _changed(state.files_written) if f != path]
        new = path not in state.files_written or written
        return path if new and _changed([path]) and len(earlier) == self.FILES - 1 else None

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        path = None if state.guidance == "light" else self._due(call, args, state, written=False)
        return PLAN_REQUIRED.format(path=path, nth=f"{self.FILES}th") if path else None

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if state.guidance != "light" or is_error or self._told:
            return ""
        path = self._due(call, args, state, written=True)
        if path is None:
            return ""
        self._told = True
        return PLAN_REQUIRED_NOTE.format(path=path, nth=f"{self.FILES}th")

    def __init__(self) -> None:
        self._told = False


def merged_plan(args: dict[str, Any], plan: Plan | None) -> Plan | None:
    """The plan a Plan call with *args* would make of *plan*, or ``None`` when the tool will refuse the call."""
    try:
        return merge_plan(plan, args.get("steps"), args.get("notes", ""), args.get("update"))
    except ToolError:
        return None


def newly_completed(args: dict[str, Any], plan: Plan | None) -> list[Step]:
    """The steps a Plan call with *args* would newly complete on *plan* (``merge_plan``), new steps included.

    Nothing for arguments the tool will refuse: those belong to its normal error path, not to a rule.
    """
    merged = merged_plan(args, plan)
    if merged is None:
        return []
    earlier = {s.id for s in plan.steps if s.status == "completed"} if plan is not None else set()
    return [s for s in merged.steps if s.status == "completed" and s.id not in earlier]


class StepRework(Rule):
    """A step's check failed after the step was submitted for acceptance: rework it, at most twice (H3d).

    Submitted: the model marked it completed, by a Plan call (one ``step-evidence`` refuses included) or on
    a handoff's ``PLAN:`` line (``Rules.submitted``). A failed run of a check that covers such a step's
    ``check`` while the step is open or completed on the model's word only is one rework of the first such
    step; a failure before the step was submitted is ordinary debugging and not counted, nor is one after
    the program ticked the step. The first ``MAX_REWORK`` reworks are said after the tool result; the next
    failure ends the session like the step limit (``ending``). In the last ``StepReserve.LAST`` steps the
    model is told to wrap up instead, uncounted; ``light`` guidance is only told, without a count. Only
    with ``plan-checks`` on: without it the program ticks no step, so a pass would not end the counting.

    Listed before ``step-evidence``, whose refusal of a Plan call ends the round of ``before_tool``.
    """

    name = "step-rework"
    end_reason = "rework_limit"
    max_refusals = None  # it never refuses, but must see every Plan call
    reminds = "{said}"
    MAX_REWORK = 2

    def applies(self, state: RunState) -> bool:
        return super().applies(state) and not check_only_at_finish()

    def __init__(self) -> None:
        self.submitted: set[int] = set()
        self._reworks: dict[int, int] = {}
        self._escalated: set[int] = set()
        self._seen: Check | None = None  # the latest check already looked at: a call that ran none adds nothing

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        if call.name == "Plan":
            self.submitted.update(s.id for s in newly_completed(args, state.plan))
        return None

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        self.after_action = "reminded"
        latest = state.checks.latest()
        if (call.name not in ("Bash", "RunTests", "ViewPage") or not latest or latest[-1] is self._seen
                or state.plan is None or not feature("plan-checks")):
            return ""
        check = self._seen = latest[-1]
        if check.passed is not False or check.by != "author":  # a rerun by the program is not the model's run
            return ""
        spelled, root = CheckLog.spelled(check), state.workspace.root
        step = next((s for s in state.plan.steps if s.id in self.submitted and s.check
                     and (s.status != "completed" or s.by == "self") and covers(spelled, s.check, root)), None)
        if step is None:
            return ""
        failed = {"id": step.id, "command": check.command, "code": check.exit_code}
        if state.max_steps - state.step <= StepReserve.LAST and not state.extendable:
            return REWORK_RESERVE.format(**failed)
        if state.guidance == "light":
            return REWORK_LIGHT.format(**failed)
        count = self._reworks[step.id] = self._reworks.get(step.id, 0) + 1
        if count > self.MAX_REWORK:
            if step.id not in self._escalated and state.escalate is not None:
                findings = state.escalate(step.id)
                if findings is not None:
                    self._escalated.add(step.id)
                    self.after_action = "forced"
                    return (f"\n\n[step {step.id}, escalation: a cloud reviewer checked the failing step; "
                            "one more attempt before the run stops.]" + findings)
            self.ending = REWORK_LIMIT.format(**failed, step=step.text, times=count)
            return REWORK_STOP.format(**failed, limit=self.MAX_REWORK)
        return REWORK.format(**failed, count=count, limit=self.MAX_REWORK)


@dataclass
class _Streak:
    """One check's runs that failed in a row, with files changed between them."""

    check: Check
    same: int = 0  # ...of those, the latest that got no further than an earlier one
    tries: int = 0
    seen: list[tuple[bool, frozenset[str]]] = field(default_factory=list)  # (got to its checks, what it failed over)

    def add(self, output: str) -> None:
        """Count one more failure. It got further when some of what each earlier run failed over is gone, and it
        does not fail over more than the best of them (one thing mended, three broken, is no progress).

        Runs that got to their checks and runs that crashed before any (``crashed``: a syntax, import or load
        error) are told apart, whatever runs them (pytest, a JS test runner, a script that prints FAIL lines): a
        run that got to its checks has got further than one that crashed, a crash after runs that got there is no
        progress however short it is, and the number of things failed over is compared within one kind only. A
        run that says nothing (``failed_over`` is empty) is no progress either.
        """
        over, reached = failed_over(output), not crashed(output)
        said = [(kind, old) for kind, old in self.seen if old]
        alike = [old for kind, old in said if kind == reached]
        further = (bool(over) and bool(said) and not any(old <= over for _, old in said)
                   and (reached or not any(kind for kind, _ in said))
                   and (not alike or len(over) <= max(self.FEW, min(map(len, alike)))))
        self.same = 1 if further else self.same + 1
        self.tries += 1
        self.seen.append((reached, over))

    FEW: ClassVar[int] = 3  # a script that stops at its first failure says one thing, in a line or a few


class Stall(Rule):
    """Visible repetition: explain it once, then stop with notes if it recurs soon (H18d).

    A command that fails and then passes (compared by ``canonical``) counts as progress, as when a smoke
    script passes after its service is repaired. A check that fails over something else than before has got
    further (``_Streak``), up to ``TRIES`` times in a row: measured on four stops, in two each run of the task's
    own test had got past what stopped the run before it.
    """

    name = "stall"
    end_reason = "stalled"
    modes = ("code", "research")
    read_only = True
    reminds = "{said}"
    FAILURES, CALLS, QUIET_STEPS, PLAN_STEPS = 3, 3, 15, 25  # initial thresholds
    TRIES = 6
    AGAIN_STEPS = 10  # initial window after a reminder

    def __init__(self) -> None:
        self._calls: deque[tuple[str, str]] = deque(maxlen=self.CALLS)
        self._checks: dict[str, _Streak] = {}
        self._step = 0
        self._failed_commands: set[str] = set()
        self._signals: list[str] = []
        self._writes = 0
        self._last_progress = 0
        self._current = 0
        self._current_since = 0
        self._completed = False  # the current step is the last one of a plan completed on the model's word
        self._reminded = 0
        self._passed_at: dict[str, int] = {}  # each check's latest passing run, by the task's step

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        step = state.steps_before + state.step
        for check in state.checks.latest():
            key = CheckLog.spelled(check)
            streak = self._checks.get(key)
            if streak is not None and check is streak.check:
                continue
            if check.passed:
                self._passed_at[key] = step
            if check.by == "program" and not check.passed:
                # The program's own run of the check (H25) is not a failure of the author's: measured on the H25
                # run, three reruns of a piped `pytest -q` while the model was still writing the tests stopped it.
                continue
            if check.passed and (streak is None or streak.check.passed is not True):
                self._last_progress = step
            if (check.passed is False and streak is not None and streak.check.passed is False
                    and check.writes <= streak.check.writes):
                streak.check = check  # run again on the same files: nothing new tried, nothing counted or forgotten
                continue
            if check.passed is not False or streak is None or streak.check.passed is not False:
                streak = _Streak(check)  # a pass, or a first failure: what came before does not count
            self._checks[key], streak.check = streak, check
            if check.passed is False:
                streak.add(output)
            if check_only_at_finish():
                continue
            if streak.same >= self.FAILURES:
                self._signals.append(f"check `{key}` failed {streak.same} consecutive runs with file changes between "
                                     "each run")
            elif streak.tries >= self.TRIES:
                self._signals.append(f"check `{key}` failed {streak.tries} consecutive runs with file changes between "
                                     "each run, over one thing after another")
        if (call.name == "Bash" and isinstance(command := args.get("command"), str)
                and check_of(command) is None):
            code = outcome(command, output)
            if code is not None:
                key = canonical(command)
                if code != 0:
                    self._failed_commands.add(key)
                elif key in self._failed_commands:
                    self._failed_commands.remove(key)
                    self._last_progress = step
        return ""

    def start_over(self) -> None:
        self._calls.clear()
        self._checks.clear()
        self._signals = []
        self._reminded = 0
        self._last_progress = self._current_since = self._step

    def turn_end(self, state: RunState) -> str:
        step = self._step = state.steps_before + state.step
        signals, self._signals = self._signals, []
        for call in state.tool_calls:
            try:
                arguments = json.dumps(call.parsed_arguments(), sort_keys=True)
            except ValueError:  # the model supplied invalid JSON: compare its original arguments
                arguments = call.arguments
            self._calls.append((call.name, arguments))
            if len(self._calls) == self.CALLS and len(set(self._calls)) == 1:
                signals.append(f"tool call `{call.name} {arguments}` repeated {self.CALLS} consecutive times")
        if state.finishing:
            return ""
        if state.checks.writes != self._writes:
            self._writes = state.checks.writes
            self._last_progress = step
        # After a reminder, the lasting signals (quiet steps, a plan step's steps) count from the reminder and
        # stop the run only if they still hold AGAIN_STEPS later. Measured: counted from before, a task reminded
        # after 15 quiet steps was stopped one step later, with no room to change course.
        again = bool(self._reminded) and step - self._reminded <= self.AGAIN_STEPS
        since = " since the reminder" if again else " since writing began"
        quiet = step - (max(self._last_progress, self._reminded) if again else self._last_progress)
        if (self._writes and state.mode == "code" and not state.read_only
                and quiet >= (self.AGAIN_STEPS if again else self.QUIET_STEPS)):
            signals.append(f"{quiet} steps without a successful Write / Edit or a newly passing check{since}")
        current = state.plan.current() if state.plan and not state.read_only else None
        if state.plan and not state.read_only and not current:
            # The whole plan done on the model's word: its last step keeps counting, but from the step that
            # completed it. Measured: counted from before, a task was stopped as stalled in the very turn it
            # completed its plan, with every test passing.
            current = next((s for s in state.plan.steps if s.id == self._current and s.by != "check"), None)
            if current is not None and not self._completed:
                self._completed, self._current_since = True, step
        elif current is not None:
            self._completed = False
        current_id = current.id if current else 0
        if current_id != self._current:
            self._current, self._current_since = current_id, step
        # A step whose own check passed counts from then, also when a review reopened it right after. Measured on
        # the H27 run: step 1's check passed at step 27, a step review reopened it in the same turn (its findings
        # were about other steps), and the step counted on from step 1: stopped as stalled at 36, 39 tests passing.
        if current is not None and current.check and state.workspace is not None:
            passed = [at for key, at in self._passed_at.items() if covers(key, current.check, state.workspace.root)]
            self._current_since = max([self._current_since, *passed])
        used = step - max(self._current_since, self._reminded)
        # Only a step with a check: one without can never be verified by the program, so its count only says the
        # plan was not updated, which plan-stale says. Measured on the H27 run: a fix pass's step 7 had no check,
        # the model worked on steps 8-11 (tests from 39 to 66 passing) and was stopped as stalled on step 7. So is
        # a check that does not exist on this machine (the plan-stale reminder asks for it to be corrected).
        # After the reminder it stops the task only if the task is not moving either: measured on a voxel-island
        # run, the build and the model's own smoke script passed in the window and the task was stopped anyway.
        progressing = again and quiet < self.AGAIN_STEPS
        if (not check_only_at_finish() and current and current.check
                and current.id not in shared_checks(state.plan.steps, state.workspace.root if state.workspace else None)
                and " ".join(current.check.split()) not in state.checks.missing
                and " ".join(current.check.split()) not in state.checks.blocked and not progressing
                and current.by != "check" and used >= (self.AGAIN_STEPS if again else self.PLAN_STEPS)):
            signals.append(f"plan step {current.id} ({current.text}) used {used} steps without program verification")
        if not signals:
            return ""
        evidence = "; ".join(signals)
        self._evidence = evidence
        if again and state.guidance != "light":
            self.ending = evidence
            return STALL_STOP.format(evidence=evidence)
        self._reminded = step
        return STALL_REMINDER.format(evidence=evidence)

    def reminder_detail(self, text: str) -> str:
        return self._evidence


def own_script(command: str, ws: Workspace, created: frozenset[str] | set[str]) -> str:
    """The script *command* runs that this task wrote itself (*created*), or ``""``.

    Named on the command line (``node tools/smoke.mjs``), or by the ``package.json`` script it runs (``npm run
    smoke``). A project's own suite run whole (``pytest``, ``npm test``) names no file and is not one.
    """
    made = {path.replace("\\", "/") for path in created}
    texts = [command]
    for group in shell_commands(command):
        words = [w.value for w in group if not w.operator]
        if words and command_name(group) in PACKAGE_MANAGERS:
            name = next((w for w in words[1:] if w != "run" and not w.startswith("-")), "")
            try:
                scripts = json.loads((ws.root / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
                texts.append(str(scripts.get(name) or ""))
            except (OSError, ValueError, AttributeError):
                continue
    for text in texts:
        for word in (w for group in shell_commands(text) for w in group if not w.operator):
            if not word.value.lower().endswith(CODE_SUFFIXES):
                continue
            path = project_path(ws, text, word.value)
            shown = ws.display(path).replace("\\", "/") if path is not None else ""
            if shown in made:
                return shown
    return ""


class StuckTest(Rule):
    """A test the task wrote itself keeps failing while the rest of the plan waits: go on without it (H49).

    Counted per script (``own_script``): runs by the model's own commands that failed, with files written between
    them; a pass starts over. A run whose outcome a pipe hid counts too, once the program ran it on its own
    (H25c): the model did run it. At ``AT`` failures, with at least ``WAITING`` other steps of the plan open, the
    next Write / Edit of a file that exists is refused once: go on with the next step and look at the result
    itself, which tells whether the code or the test is wrong; or a simpler approach; or the same call again. A
    new file is let through (the work may already be moving on). Nothing is forgiven: the check stays failed.

    Measured on two palace runs on a local model: one spent 150 steps and three sessions on a smoke test of its
    own voxel mesher, wrote no building and never opened the page (browser 0/5); the other lost two of its three
    sessions the same way (3/5). A run that used the library's instanced mesh instead finished (5/5).

    Asking is all it does, and little: continued with it, the model passed over two of three holds. Taking the
    script away (refusing to run or change it until another step was completed) did worse: the model wrote another
    test of the same thing, and its notes told the next session how to get round the refusal (500 steps, 3/5).
    What the model does follow is its own handoff notes, so those are what changes (``Agent._stuck``): a script
    in ``RunState.deferred``, still failing when a session ends, gets notes for a change of course.
    """

    name = "stuck-test"
    subagents = False
    max_refusals = None  # once at each of AT, per script
    AT = (3, 6)
    WAITING = 2

    def applies(self, state: RunState) -> bool:
        return (super().applies(state) and not check_only_at_finish() and state.guidance != "light"
                and not state.fix_pass)

    def __init__(self) -> None:
        self._before: dict[str, Check] = {}  # the log as it was before this call: what the call ran is new in it
        self._failed: dict[str, tuple[int, int]] = {}  # by script: failures in a row, writes at the latest
        self._due: dict[str, str] = {}  # by script: the check to hold the next change for

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        self._before = {CheckLog.spelled(c): c for c in state.checks.latest()}
        if call.name not in ("Write", "Edit") or not self._due or state.plan is None or state.workspace is None:
            return None
        current = state.plan.current()
        waiting = [s for s in state.plan.open() if current is not None and s.id != current.id]
        try:
            there = state.workspace.resolve(str(args.get("file_path") or "")).is_file()
        except (OSError, ValueError, RuntimeError, ToolError):
            return None
        if not there or len(waiting) < self.WAITING:
            return None
        script, check = self._due.popitem()
        self._due.clear()
        if any(c.passed and c.command == check for c in state.checks.latest()):  # the program ran it since: it passes
            return None
        following = next((s for s in waiting if s.id > current.id), waiting[0])
        return STUCK_TEST_HOLD.format(check=check, count=self._failed[script][0], script=script, id=current.id,
                                      waiting=len(waiting), next=following.id, step=following.text.rstrip("."))

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        if call.name not in ("Bash", "RunTests") or state.workspace is None:
            return ""
        for check in state.checks.latest():
            if check.passed is None or self._before.get(CheckLog.spelled(check)) is check:
                continue
            script = own_script(check.command, state.workspace, state.created)
            if not script:
                continue
            if check.passed:
                self._failed.pop(script, None)
                self._due.pop(script, None)
                state.deferred.discard(script)
                continue
            count, writes = self._failed.get(script, (0, -1))
            if state.checks.writes == writes:  # the same files: nothing new was tried
                continue
            self._failed[script] = count + 1, state.checks.writes
            if count + 1 in self.AT:
                self._due[script] = check.command
                state.deferred.add(script)
        return ""


class StepEvidence(Rule):
    """Before Plan newly completes steps, ask once per unproven step or failing command (H3a)."""

    name = "step-evidence"
    max_refusals = None

    def applies(self, state: RunState) -> bool:
        return super().applies(state) and not check_only_at_finish()

    def __init__(self) -> None:
        self._steps: set[int] = set()
        self._commands: set[str] = set()

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        if call.name != "Plan" or state.guidance == "light":
            return None
        completed = newly_completed(args, state.plan)
        if not completed:
            return None
        # A check another step names too proves neither (H48): such a step is taken on the model's word, as one
        # without a check.
        merged = merged_plan(args, state.plan)
        shared = shared_checks(merged.steps if merged else [], state.workspace.root)
        # Nor does it ask for a script the task was told to leave for now (H49). Measured: a model that went on to the
        # next step, as asked, was told here to fix that script first, and went back to it.
        def left(command: str) -> bool:
            return bool(state.deferred) and own_script(command, state.workspace, state.created) in state.deferred

        unproven = [s for s in completed if s.id not in self._steps and s.check and s.id not in shared and not left(s.check)
                    and state.checks.proven(s.check, state.workspace.root) is None] if feature("plan-checks") else []
        ran: dict[int, str] = {}
        if unproven and state.run_check is not None:  # H25b: the program runs them first; what passes is ticked
            for step in unproven:
                outcome, detail = state.run_check(step, "step-evidence")
                if outcome != "ticked":
                    command = " ".join(step.check.split())
                    # One thing to do per check. Measured on a voxel-island run: the check `dev server + ViewPage
                    # screenshots at day/night` could not run, and the refusal told the model to run it as written.
                    ran[step.id] = (STEP_EVIDENCE_RAN.format(detail=detail) if outcome == "failed"
                                    else STEP_EVIDENCE_REPLACE.format(id=step.id, why=detail) if outcome == "invalid"
                                    else STEP_EVIDENCE_MISSING.format(id=step.id) if command in state.checks.missing
                                    else STEP_EVIDENCE_NOT_RUN.format(detail=detail) if detail else "")
            unproven = [s for s in unproven if s.id in ran]
        failing = [c.command for c in state.checks.unresolved()
                   if c.command not in self._commands and not left(c.command) and not state.checks.superseded(c)]
        if not unproven and not failing:
            return None
        self._steps.update(s.id for s in unproven)
        self._commands.update(failing)
        reasons = []
        if unproven:
            reasons.append("(a) unproven steps " + ", ".join(str(s.id) for s in unproven))
        if failing:
            reasons.append("(b) failing commands " + ", ".join(f"`{c}`" for c in failing))
        checks = STEP_EVIDENCE_CHECKS.format(checks="\n".join(f"{s.id}. `{s.check}`{ran.get(s.id, '')}"
                                                              for s in unproven)) if unproven else ""
        failures = STEP_EVIDENCE_FAILURES.format(commands="\n".join(f"- `{c}`" for c in failing)) if failing else ""
        return STEP_EVIDENCE_REFUSED.format(reasons="; ".join(reasons), checks=checks, failures=failures)


class PlanStale(Rule):
    """Files were changed and the plan has not been touched for ``AFTER`` steps: say so after the status line (H2c).

    The reminder names the current step in full and the files changed since the plan last moved (by the
    model's Plan call or by a tick of the program). ``strict`` models are told after 4 steps, ``standard``
    after 8, ``light`` never; after a reminder the count starts again. Measured before: the count on the
    status line alone changed nothing on a 27B model, so little is expected of this one either; it is kept
    because it is cheap, and the ticks by the program and the gate at finish do the real work.
    """

    name = "plan-stale"
    text_switch = "plan-stale-text"
    max_refusals = 0
    subagents = False
    reminds = "{said}"
    AFTER = {"strict": 4, "standard": 8}

    def applies(self, state: RunState) -> bool:
        # Where the step driver (H48) applies, it takes over both the reminder and its run of the check.
        return super().applies(state) and not check_only_at_finish() and not StepDriver().applies(state)

    def __init__(self) -> None:
        self._told_at = 0  # the step of the latest reminder, in the current run

    def turn_end(self, state: RunState) -> str:
        after = self.AFTER.get(state.guidance)
        current = state.plan.current() if state.plan is not None else None
        if after is None or current is None or not state.written_since_plan:
            return ""
        if state.step < self._told_at:  # a new run counts its steps from 1 again
            self._told_at = 0
        waited = state.step - max(state.plan_step, self._told_at)
        if waited < after:
            return ""
        self._told_at = state.step
        ran = ""
        shared = shared_checks(state.plan.steps, state.workspace.root if state.workspace else None).get(current.id)
        if shared:  # its check cannot mark it (H48): say so instead of asking for a run that changes nothing
            ran = PLAN_STALE_SHARED.format(ids=", ".join(str(n) for n in shared if n != current.id))
        elif current.check and state.run_check is not None:  # H25a: the program runs the check before reminding
            outcome, detail = state.run_check(current, "plan-stale")
            if outcome == "ticked":
                return ""  # the agent says so itself; nothing to remind of
            ran = PLAN_STALE_RAN.format(detail=detail) if outcome == "failed" else ""
            command = " ".join(current.check.split())
            if command in state.checks.missing:
                ran = PLAN_STALE_MISSING.format(id=current.id)
            elif command in state.checks.blocked:
                ran = PLAN_STALE_BLOCKED.format(why=state.checks.blocked[command], id=current.id)
        files = state.written_since_plan
        more = f" and {len(files) - PLAN_STALE_FILES} more" if len(files) > PLAN_STALE_FILES else ""
        check = (f" Its check is `{current.check}`." + ran if shared
                 else PLAN_STALE_CHECK.format(check=current.check) + ran if current.check else "")
        return PLAN_STALE.format(steps=waited, files=", ".join(files[:PLAN_STALE_FILES]) + more, id=current.id,
                                 step=current.text.rstrip(".") + ".", check=check)


class StepDriver(Rule):
    """The plan moves one step at a time: before a write, settle a step the work has left behind (H48).

    Opt-in: the ``step_driver`` setting, or ``FAMILIAR_RULES=all,step-driver`` (``step_driver_on``). Due as
    ``plan-stale`` is (files written, the plan unmoved for ``PlanStale.AFTER`` steps), and replaces it: at the
    next Write / Edit the program first runs the current step's check (H25). A pass ticks the step and the write
    goes through. A failure means the step is not done and the write is work on it: it goes through too, unless a
    later step's check already passes (the work did move on). Otherwise nothing the program runs can tell, and the
    write is refused, ``HOLDS`` times per step, with the step in full and three ways on: mark it, reorder the
    plan, or send the same call again. The driver ticks nothing itself and changes no other gate: completion is
    still judged by the agent (``_judge_claim``), only for the current step.
    Measured on a palace run (docs/harness-plan-appendix.md H48): 15 stale-plan reminders went unanswered; the
    plan moved only when a call was refused.
    """

    name = "step-driver"
    opt_in = True
    subagents = False
    max_refusals = None  # HOLDS per step, counted here
    # Measured on the H48 runs: held once, a step whose check was a description ("each building appears in
    # screenshot") stayed current for 110 steps while the work went on, until stall stopped the task twice.
    # A failing check used to hold the write as well: 15 of the next run's 17 holds stopped a model at work on the
    # very step it was asked to settle.
    HOLDS = 2

    def applies(self, state: RunState) -> bool:
        return (super().applies(state) and step_driver_on(state.step_driver) and not check_only_at_finish()
                and state.guidance != "light" and not state.fix_pass)

    def __init__(self) -> None:
        self._due_at = 0  # the step of the latest due point, in the current run
        self._held: Counter[int] = Counter()  # writes refused, by step, for the task

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        after = PlanStale.AFTER.get(state.guidance)
        current = state.plan.current() if state.plan is not None else None
        if call.name not in ("Write", "Edit") or after is None or current is None or not state.written_since_plan:
            return None
        if state.step < self._due_at:  # a new run counts its steps from 1 again
            self._due_at = 0
        waited = state.step - max(state.plan_step, self._due_at)
        if waited < after:
            return None
        self._due_at = state.step
        ran = ""
        root = state.workspace.root if state.workspace is not None else None
        later = [s.id for s in state.plan.open() if s.id > current.id and s.check and root is not None
                 and state.checks.proven(s.check, root) is not None]
        shared = shared_checks(state.plan.steps, root).get(current.id)
        if shared:  # a pass would not complete it (H48)
            ran = STEP_DRIVER_SHARED.format(ids=", ".join(str(n) for n in shared if n != current.id))
        elif current.check and state.run_check is not None:
            outcome, detail = state.run_check(current, self.name)
            if outcome == "ticked":
                return None  # the agent says so after the result
            command = " ".join(current.check.split())
            runs = command not in state.checks.missing and command not in state.checks.blocked
            if outcome in ("failed", "open") and runs and not later:
                return None  # not done yet: this write is work on it
            ran = (STEP_DRIVER_FAILED.format(detail=detail) if outcome == "failed"
                   else STEP_DRIVER_INVALID.format(detail=detail, id=current.id) if outcome == "invalid"
                   else STEP_DRIVER_INVALID.format(detail="it is no command found here", id=current.id)
                   if command in state.checks.missing
                   else STEP_DRIVER_NOT_RUN.format(detail=detail) if detail else "")
        if self._held[current.id] >= self.HOLDS:
            return None
        self._held[current.id] += 1
        files = state.written_since_plan
        more = f" and {len(files) - PLAN_STALE_FILES} more" if len(files) > PLAN_STALE_FILES else ""
        return STEP_DRIVER_HOLD.format(
            id=current.id, total=len(state.plan.steps), steps=waited,
            files=", ".join(files[:PLAN_STALE_FILES]) + more, step=current.text.rstrip(".") + ".",
            accept=STEP_DRIVER_ACCEPT.format(accept=current.accept.rstrip(".")) if current.accept else "",
            check=STEP_DRIVER_CHECK.format(check=current.check, ran=ran) if current.check else STEP_DRIVER_NO_CHECK,
            later=STEP_DRIVER_LATER.format(ids=", ".join(map(str, later))) if later else "")


class PlanOpen(Rule):
    """finish(success=true) while the plan has steps that are not completed (H2e).

    Asked after the program completed the steps whose checks pass on the final files (``Agent._complete_proven``),
    so what is listed is what nothing vouches for. Refused once: the model marks them, does them, or says
    in the summary which step was left out; then it is believed, and the result names the open steps
    (``AgentResult.plan_open``). Off at ``light`` guidance, where the result alone records them.
    """

    name = "plan-open"

    def applies(self, state: RunState) -> bool:
        return super().applies(state) and state.guidance != "light"

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        still = state.plan.open() if state.plan is not None else []
        if not success or not still:
            return None
        listed = "\n".join(f"{step.id}. {MARKS[step.status]} {step.text}" for step in still)
        return (PLAN_OPEN_BLOCKS_FINISH.format(count=len(still), steps=listed),
                f"finish refused once: {len(still)} step(s) of the plan not completed")


class Citations(Rule):
    """Ask once for corrections to the citations the agent checked before finish."""

    name = "citations"
    modes = ("code", "research", "chat")
    subagents = False
    read_only = True

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        report = state.citations
        if not success or report is None or report.verdict() != "citation problems":
            return None
        files = f" (and {', '.join(report.reports)})" if report.reports else ""
        groups = (
            ("Problems", report.problems),
            ("Pages you cite that no reader noted and you did not read", report.unread_pages),
            ("Web pages you cite that this task did not read (a search result is not reading)", report.web_unread),
            ("Sentences the cited page does not support (a reviewer read the page)", report.unsupported),
        )
        lines = [f"{REFUSED_PREFIX}The program checked the citations in your answer{files}:"]
        for label, entries in groups:
            if entries:
                lines.extend([label + ":", *(f"- {entry}" for entry in entries[:MAX_CITATION_FINDINGS])])
        if report.numbers_unmatched:
            lines.extend(["Numbers not found on the cited page (check them; a number in a figure cannot be found):",
                          *(f"- {number}" for number in report.numbers_unmatched)])
        lines.append('Fix them (Read(file_path, pages="N") shows a page; WebFetch reads a page), or call finish '
                     "again to keep the answer as it is: the user will see these problems.")
        detail = "finish refused once: " + "; ".join(entries[0] for _, entries in groups if entries)
        return "\n".join(lines), detail


class MemoryFromCorrections(Rule):
    """Give the author one chance to remember a lasting preference after corrections (H9d)."""

    name = "memory-from-corrections"
    modes = ("code", "research", "write")
    read_only = True
    subagents = False

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        corrections = state.memory_corrections
        if (not success or state.remember is None or corrections.reminded
                or not (state.steers or corrections.review_issues)):
            return None
        kinds = {item["type"] for item in state.remember}
        checks = checks_enabled()
        # With checks on, a preference alone still gets the question whether a test or check could catch it (H22).
        if CHECK in kinds or ("preference" in kinds and not checks):
            return None
        context = "".join(f"\nUser message: {text[:200]}" for text in state.steers[-3:])
        if corrections.review_issues:
            context += f"\nReview found {corrections.review_issues} issue(s)."
        corrections.reminded = True
        if "preference" in kinds:
            return (MEMORY_CHECKS_AFTER_PREFERENCE.format(context=context),
                    "ask whether a test or check could catch this task's corrections, beside the preference")
        reminder = MEMORY_CHECKS_FROM_CORRECTIONS if checks else MEMORY_FROM_CORRECTIONS
        return (reminder.format(
            context=context, replaces=" If it conflicts with an existing preference, use replaces to update it."
            if feature("memory-replace") else ""),
                "consider remembering a lasting preference from this task's corrections")


HOOKS_REASON = ("project's .familiar/hooks.yaml runs these commands on this machine during tasks, and the file "
                "is new or has changed since you last allowed it")


class UserHooks(Rule):
    """H12: the user's commands from hooks.yaml (``familiar.hooks``); exit code 2 refuses, others are recorded.

    Loaded once per agent, on its first tool call or finish. A project's file runs only when the user allowed
    its exact text (asked once, through the approval channel); with nobody to ask it is skipped and said so.
    """

    name = "user-hooks"
    modes = ALL_MODES
    read_only = True
    max_refusals = None

    def __init__(self) -> None:
        self.hooks: list[hooks.Hook] | None = None
        self._emit: Callable[..., None] | None = None
        self._detail = ""
        # Hooks whose command itself failed in this task, by command: the first failure of each. Shown with the
        # result (``AgentResult.hook_failures``): a note in the timeline alone went unseen (measured, H22).
        self.failures: dict[str, str] = {}

    def bind(self, emit: Callable[..., None]) -> None:
        self._emit = emit

    def _note(self, detail: str) -> None:
        if self._emit is not None:
            self._emit("rule", rule=self.name, action="reminded", detail=detail)

    def _load(self, state: RunState) -> list[hooks.Hook]:
        if self.hooks is not None:
            return self.hooks
        self.hooks = []
        user = home_dir() / hooks.USER_FILE
        if user.is_file():
            try:
                self.hooks += hooks.parse(user.read_text(encoding="utf-8"), "user")
            except (OSError, UnicodeDecodeError, ValueError) as error:
                self._note(f"{user.name}: {error}; its hooks are not run")
        path = (state.project_root or state.workspace.root) / hooks.PROJECT_FILE
        if not path.is_file():
            return self.hooks
        try:
            text = path.read_text(encoding="utf-8")
            found = hooks.parse(text, "project")
        except (OSError, UnicodeDecodeError, ValueError) as error:
            self._note(f"{hooks.PROJECT_FILE.as_posix()}: {error}; its hooks are not run")
            return self.hooks
        if found and not hooks.trusted(path, text):
            listed = "\n".join(f"{h.event}{f' [{h.matcher}]' if h.matcher else ''}: {h.command}" for h in found)
            if state.approver is not None and state.approver(listed, HOOKS_REASON, kind="hooks") is True:
                hooks.trust(path, text)
            else:
                self._note(f"{hooks.PROJECT_FILE.as_posix()} is new or changed and was not allowed: "
                           "its hooks are not run")
                found = []
        self.hooks += found
        return self.hooks

    def _run(self, event: str, state: RunState, tool: str = "", **fields: Any) -> hooks.Outcome | None:
        """Run the event's hooks in order; the first that refuses is returned, the others are recorded."""
        project = state.project_root or state.workspace.root
        for hook in self._load(state):
            if hook.event != event or (tool and not hook.matches(tool)):
                continue
            outcome = hooks.run(hook, hooks.payload(event, state.workspace.root, mode=state.mode, **fields),
                                state.workspace, project)
            if outcome.refused and event != "task_end":
                return outcome
            if outcome.broken:
                self.failures.setdefault(hook.command, outcome.failure())
            if outcome.status != "ok" or outcome.code != 0:
                self._note(outcome.failure() if outcome.broken else outcome.describe())
        return None

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        refused = self._run("before_tool", state, call.name, tool_name=call.name, tool_input=args)
        if refused is None:
            return None
        self._detail = refused.describe()
        return f"Error: a hook refused this call (`{hooks.short(refused.hook.command)}`): {hooks.feedback(refused)}"

    def refusal_detail(self, text: str) -> str:
        return self._detail

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        refused = self._run("after_tool", state, call.name, tool_name=call.name, tool_input=args,
                            tool_response=output[:hooks.MAX_RESPONSE], is_error=is_error)
        if refused is None:
            return ""
        self._note(refused.describe())
        return f"\n\n[hook `{hooks.short(refused.hook.command)}`: {hooks.feedback(refused)}]"

    def before_finish(self, success: bool, summary: str, state: RunState) -> tuple[str, str] | None:
        refused = self._run("before_finish", state, success=success, summary=summary)
        if refused is None:
            return None
        return (f"{REFUSED_PREFIX}A hook (`{hooks.short(refused.hook.command)}`) refused: {hooks.feedback(refused)}",
                refused.describe())

    def task_end(self, state: RunState, **fields: Any) -> None:
        """Once the task has ended (``Agent.task_end``): only recorded, whatever the exit code."""
        self._run("task_end", state, **fields)


def default_rules() -> list[Rule]:
    """Every rule, in the order their refusals are listed. ``tainted-egress`` comes last: it asks the user, so
    it asks only about a call no other rule refuses. ``user-hooks`` comes just before it: the user's own rules
    see a call the built-in ones let through."""
    return [SteeringBeforeFinish(), PointerFinish(), ChecksBeforeFinish(), StaleChecks(), StepReserve(),
            FileTools(), EditDiagnostics(), LintBeforeFinish(), EscapeHatches(), PageChecks(), PlanRequired(), PlanStale(),
            StepDriver(), StuckTest(),
            PlanOpen(), Citations(), MemoryFromCorrections(), StepRework(), StepEvidence(), Stall(), ScopedInstructions(),
            ChapterSummary(), ProseCheck(), ChapterCards(), UserHooks(), TaintedEgress()]


def _parsed(setting: str | None) -> tuple[bool, set[str], set[str], list[str]]:
    setting = env(RULES_ENV) if setting is None else setting
    items = [item for part in setting.split(",") if (item := part.strip().lower())]
    all_on = not items or "on" in items or "all" in items
    named = {item for item in items if not item.startswith("-")
             and item not in {"on", "all", "off", "0", "false", "none"}}
    excluded_names = {item[1:] for item in items if item.startswith("-")}
    return all_on, named, excluded_names, items


def enabled(rules: list[Rule], setting: str | None = None) -> list[Rule]:
    """The rules ``FAMILIAR_RULES`` leaves on, always including the builtin ones."""
    all_on, named, excluded_names, _ = _parsed(setting)
    return [r for r in rules if r.builtin or ((all_on or r.name in named) and r.name not in excluded_names)]


def feature(name: str, setting: str | None = None) -> bool:
    """Whether the harness behaviour *name* is on under ``FAMILIAR_RULES``, read as a rule's name is."""
    all_on, named, excluded_names, _ = _parsed(setting)
    return (all_on or name in named) and name not in excluded_names


def excluded(name: str, setting: str | None = None) -> bool:
    """Only an explicit ``-name`` counts, for behaviour on by default and switched off only for comparisons."""
    _, _, excluded_names, _ = _parsed(setting)
    return name in excluded_names


def opted_in(name: str, setting: str | None = None) -> bool:
    """Only an explicit ``name`` (not negated by ``-name``) counts, for opt-in comparison modes."""
    _, named, excluded_names, _ = _parsed(setting)
    return name in named and name not in excluded_names


def step_driver_on(wanted: bool) -> bool:
    """Whether the step driver (H48) runs: *wanted* is the user's setting, off unless they turn it on.

    ``FAMILIAR_RULES`` has the last word, for controlled comparisons: naming ``step-driver`` turns it on, and
    ``-step-driver``, ``off`` or a list without it keeps it off whatever the setting says.
    """
    return opted_in(StepDriver.name) or (wanted and feature(StepDriver.name))


def check_only_at_finish(setting: str | None = None) -> bool:
    """Comparison mode (``FAMILIAR_RULES=all,check-only-at-finish``): keep identical check eligibility,
    strength, verdict, tools, budget, and finish gates, while deferring program re-verification and
    check-driven feedback from mid-run to finish."""
    return opted_in("check-only-at-finish", setting)


def rules_setting() -> str:
    """The normalized setting for task_start's harness, empty for all-on without modifiers."""
    all_on, named, excluded_names, items = _parsed(None)
    return "" if all_on and not named and not excluded_names else ",".join(items)


def merge_refusals(messages: list[str]) -> str:
    """One finish refusal listing every problem; a single one is sent as it is."""
    if len(messages) == 1:
        return messages[0]
    items = [m.removeprefix(REFUSED_PREFIX).removeprefix("Error: ") for m in messages]
    listed = "\n\n".join(f"{n}. {text}" for n, text in enumerate(items, 1))
    return f"Error: finish rejected, for {len(items)} reasons:\n\n{listed}"


class Rules:
    """The rules of one agent, with how often each has refused in the current run."""

    def __init__(self, rules: list[Rule], emit: Callable[..., None]):
        self.rules = rules
        self._emit = emit
        for rule in rules:
            if isinstance(rule, UserHooks):  # it records what a hook said, beside its refusals
                rule.bind(emit)
        self._refused: dict[str, int] = {}
        self._finish_refusals = 0
        # A rule's request to end the session after this round of tool calls (``Rule.ending``), which the
        # agent reads once the round is done: the reason for the result. ``""``: none.
        self.ending = ""
        self.end_reason = ""

    def new_run(self) -> None:
        """Refusal counts are per run: a review's fix pass may be held again."""
        self._refused = {}
        self._finish_refusals = 0
        self.ending = ""
        self.end_reason = ""

    def start_over(self) -> None:
        """The session a rule asked to end goes on as a fresh one (``Rule.start_over``)."""
        for rule in self.rules:
            if rule.end_reason == self.end_reason:
                rule.start_over()
        self.ending = self.end_reason = ""

    def submitted(self, steps: list[int], state: RunState) -> None:
        """A handoff's ``PLAN:`` line called *steps* done: submitted for acceptance, as by a Plan call (H3d)."""
        for rule in self._active(state):
            if isinstance(rule, StepRework):
                rule.submitted.update(steps)

    def has(self, name: str, state: RunState) -> bool:
        """Whether the rule *name* is on and applies to this agent."""
        return any(r.name == name for r in self._active(state))

    def _active(self, state: RunState) -> list[Rule]:
        return [r for r in self.rules if r.applies(state)]

    def _may_refuse(self, rule: Rule) -> bool:
        return rule.max_refusals is None or self._refused.get(rule.name, 0) < rule.max_refusals

    def _refuse(self, rule: Rule, detail: str) -> None:
        self._refused[rule.name] = self._refused.get(rule.name, 0) + 1
        self._emit("rule", rule=rule.name, action="refused", detail=detail)

    def remind(self, rule: Rule, detail: str) -> None:
        self._emit("rule", rule=rule.name, action="reminded", detail=detail)

    def before_tool(self, call: ToolCall, args: dict[str, Any], state: RunState) -> str | None:
        for rule in self._active(state):
            if self._may_refuse(rule):
                refusal = rule.before_tool(call, args, state)
                if refusal:
                    self._refuse(rule, rule.refusal_detail(refusal))
                    return refusal
        return None

    def after_tool(self, call: ToolCall, args: dict[str, Any], output: str, is_error: bool, state: RunState) -> str:
        said = []
        for rule in self._active(state):
            text = rule.after_tool(call, args, output, is_error, state)
            forced = rule.ending
            if forced:
                self.ending, rule.ending = forced, ""
                self.end_reason = rule.end_reason
                self._emit("rule", rule=rule.name, action="forced", detail=forced)
            if text:
                said.append(text)
                if rule.reminds and not forced:
                    lines = [line for line in text.strip().splitlines() if line.strip()]
                    self._emit("rule", rule=rule.name, action=rule.after_action,
                               detail=rule.reminds.format(said=(lines[0] if rule.after_action == "forced"
                                                               else (lines[1:] or lines)[0]).strip()))
        return "".join(said)

    def before_finish(self, success: bool, summary: str, state: RunState) -> str | None:
        """Merge the gates first, then offer the task's memory reminder; ``None`` lets finish through."""
        found = []
        for rule in self._active(state):
            if not isinstance(rule, MemoryFromCorrections) and self._may_refuse(rule):
                refusal = rule.before_finish(success, summary, state)
                if refusal:
                    found.append((rule, *refusal))
        uncapped = [f for f in found if not f[0].capped]
        if uncapped:  # the user's message comes first; the other problems are asked again after it
            found = uncapped
        elif not found or self._finish_refusals >= MAX_FINISH_REFUSALS:
            found = []
        else:
            self._finish_refusals += 1
        for rule, _, detail in found:
            self._refuse(rule, detail)
        if found:
            return merge_refusals([message for _, message, _ in found])
        # This reminder waits until the other gates let finish through. Its single extra turn belongs to
        # the task, rather than the run's refusal cap, and records a reminder instead of a refusal.
        for rule in self._active(state):
            if isinstance(rule, MemoryFromCorrections):
                refusal = rule.before_finish(success, summary, state)
                if refusal:
                    message, detail = refusal
                    self.remind(rule, detail)
                    return message
        return None

    def turn_end(self, state: RunState) -> str:
        """What the rules add after the status line, recording any suppressed reminders separately."""
        said = []
        for rule in self._active(state):
            text = rule.turn_end(state)
            forced = rule.ending
            if forced:
                self.ending, rule.ending = forced, ""
                self.end_reason = rule.end_reason
                self._emit("rule", rule=rule.name, action="forced", detail=forced)
            if text and rule.text_switch and excluded(rule.text_switch):
                self._emit("rule", rule=rule.name, action="suppressed", detail=rule.reminder_detail(text))
            elif text:
                said.append(text)
                if rule.reminds and not forced:
                    self.remind(rule, rule.reminder_detail(text))
        return "".join(said)
