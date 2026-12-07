"""``fam audit``: how often the harness's rules were kept, counted from the stored task events.

Every harness change (docs/harness-plan.md) is judged by the same numbers before and after it, so they come
from what the program recorded -- tool calls and their results, plan events, finish refusals, notices,
reviews -- never from what the model said about its work. Tasks are grouped by model and by the harness
they ran on (the checkout's commit in task_start's ``harness``, plus the rule set and guidance level once
those are recorded), so two versions of Familiar are never averaged together. Sub-agent runs are counted
apart from the tasks the user gave.

Nothing here runs a command: whether a project has a linter is read from its configuration files as they
are now (``checks.lint_command``), which may differ from when the task ran; a folder that is gone counts as
unknown.
"""

import re
import statistics
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from familiar.agent.checks import CODE_SUFFIXES, CheckLog, check_of, is_lint, lint_command, page_check
from familiar.agent.handoff import note_comparison
from familiar.store import Store, TaskRecord
from familiar.tools.shell_syntax import check_strength, file_tool_substitute

WRITE_TOOLS = ("Write", "Edit")
MULTI_FILE = 3  # a task that wrote this many distinct files should have had a plan (H2b)
# What the notices of a step whose reply was cut off say (loop.py ``_report_cut_off``).
CUT_OFF_MARKS = ("so the reply was stopped there", "while still thinking, so it called no tool")
# The finish refusals from before the rules layer recorded ``rule`` events, by the notice each one sent (a
# refusal for a pending steering message sent none: its ``steer`` event follows).
REWORK_STEPS = 10  # of a session after a handoff: where repeated work shows (H19g)
EDIT_MISS = "old_string was not found"  # Edit's error when the model edits from memory of a file
FILE_TOOLS_REFUSED = "Error: not run. "  # how the file-tools rule's refusals begin (prompts.BASH_*_REFUSED)
# The step-rework rule's events (prompts.REWORK*): a rework ("[step 2, rework 1/2: ...", reminded) or the stop
# after the last one ("step 2 (...) failed its check 3 times ...", forced). Its note in the reserve is neither.
REWORKED = re.compile(r"\[?step (\d+)(?:, rework\b| \()")
LEGACY_REFUSALS = (("finish pointed to a reply that does not exist", "pointer"), ("finish refused once:", "checks"))
# H24a: what a model request was for, by its tool calls. A check is whatever the CheckLog records (tests, builds,
# lint, page checks), plus every RunTests and ViewPage. Handoff notes and Plan are kinds of their own: measured on
# the adherence runs, they were most of what would otherwise be "other" (replies, finish, delegation, web).
WORK = ("verify", "write", "read", "plan", "handoff", "other")
READ_TOOLS = ("Read", "Glob", "Grep")


@dataclass
class TaskAudit:
    """One task's numbers."""

    task_id: str
    chat_id: str
    created: float
    model: str
    mode: str
    subagent: bool
    harness: str  # the commit it ran on, with the rule set and guidance when recorded
    success: bool | None
    reason: str
    steps: int
    sessions: int
    total_tokens: int
    elapsed: float
    cost: float
    files_written: list[str] = field(default_factory=list)
    code_written: bool = False
    plans: int = 0
    plan_done: bool | None = None  # the last plan had every step completed; None without a plan
    # Of the last plan (H2a): its steps, those that name a check, and who marked the completed ones.
    plan_steps: int = 0
    plan_steps_checked: int = 0
    plan_by_check: int = 0  # completed by the program, on a passing check
    plan_by_self: int = 0  # completed on the model's word
    bash_view: int = 0
    bash_edit: int = 0
    bash_refused: int = 0  # the file-tools rule refused the command (H5); such a call is in neither count above
    bash_insisted: int = 0  # ...and the same command was sent again: the shell was wanted, or the refusal was wrong
    lint_configured: bool | None = None  # None: the folder is gone
    lint_ran: bool = False
    refusals: dict[str, int] = field(default_factory=dict)
    cut_offs: int = 0
    cut_tokens: int = 0
    handoffs: int = 0
    tool_calls: int = 0
    review: str = ""  # "", clean, findings, skipped, regression
    verdict: str = ""  # the program's own judgement (agent/checks.py); "" on tasks from before it was kept
    # Handoffs (H19g). The rework numbers are over the first REWORK_STEPS steps of each session after one.
    handoff_digests: int = 0  # the model wrote no usable notes: the mechanical record went instead
    handoff_truncated: int = 0  # the notes hit the output limit
    handoff_retried: int = 0  # the notes reply called a tool and was asked again
    handoff_plan_asked: int = 0  # the request asked for the plan's statuses on a PLAN: line (H2f)
    handoff_plan_line: int = 0  # ...and the reply had one the program could read
    handoff_clean: int = 0
    handoff_corrected: int = 0
    handoff_corrections: dict[str, int] = field(default_factory=lambda: {
        "missing_paths": 0, "failed_checks": 0, "unmentioned_files": 0})
    rework_reruns: int = 0  # a check that had passed before the handoff, run again with no file changed since
    rework_edit_misses: int = 0  # Edit failed because old_string was not in the file
    steps_to_progress: list[int] = field(default_factory=list)  # per handoff: steps to the first write or new check
    notes_coverage: list[float] = field(default_factory=list)  # per model-written notes: share of changed files named
    notes_contradictions: int = 0  # notes that say it passes while a check's latest run had failed
    # ViewPage (H14b): looks at a page, those that named a value to expect, and what the hint did.
    page_views: int = 0
    page_checks: int = 0  # calls with an ``expect``: the program compared, and logged a check
    page_hints: int = 0  # looks that tried the page and read a value without one, and were told how
    page_expect_after_hint: bool = False  # a call after such a hint carried an ``expect``
    # H3d: reworks of steps whose check failed after they were marked done, and how those steps ended.
    step_reworks: int = 0
    step_reviews: int = 0
    step_review_findings: int = 0
    step_review_escalations: int = 0
    step_review_cost: float = 0.0
    # H25: the program's own runs of checks (a stale plan, a refused Plan update, a check a pipe hid), the steps
    # it ticked by them, those it could not run (approval, a server), and the seconds they took.
    program_checks: int = 0
    program_ticks: int = 0
    program_not_run: int = 0
    program_check_seconds: float = 0.0
    plan_by_weak_check: int = 0  # of plan_by_check: completed by a check that only looks at files or imports
    reworked_steps: int = 0  # distinct steps reworked (or stopped at the limit)
    reworked_passed: int = 0  # ...of them, completed by the program on a passing check in the last plan
    step_extensions: int = 0
    stalls: int = 0  # stall judgements, reminders and forced stops alike (H18d)
    budget_reminded: bool = False  # the task's spending passed 80% of its cost limit (H10a)
    scoped_instruction_loads: int = 0
    tainted: bool = False
    max_steps_progress: bool | None = None  # None for tasks without the H18c progress record
    # H24a: where the steps and completion tokens went, by what the calls of each model request did (WORK).
    work_steps: dict[str, float] = field(default_factory=lambda: dict.fromkeys(WORK, 0.0))
    work_tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(WORK, 0))
    # H33: the task this one continues, and once chained, how many tasks the row stands for and how many crashed.
    continues: str = ""
    links: int = 1
    crashes: int = 0


# A chain's row takes these from its last task that has them (the Continue carries the plan on), not the sum.
LAST_PLAN = ("plan_done", "plan_steps", "plan_steps_checked", "plan_by_check", "plan_by_self", "plan_by_weak_check")
LAST = ("success", "reason", "verdict", "lint_configured", "max_steps_progress", "model", "harness", "mode")


def chained(tasks: list[TaskAudit]) -> list[TaskAudit]:
    """*tasks* with each task and the Continues that picked it up merged into one row: one delegation.

    Measured: a task killed in its review's fix pass and finished by a Continue read as one success with no
    plan and no review, the Continue's own numbers; the crash, the plan and the first review were not there.
    The row is the chain's: how it ended (the last task), its last plan, and the sums of everything counted
    (steps, reviews, refusals, crashes) over all of its tasks. Sub-agent runs stay as they are.
    """
    by_id = {t.task_id: t for t in tasks}
    successor = {t.continues: t for t in tasks if t.continues in by_id}
    rows = []
    for head in tasks:
        if head.continues in by_id:
            continue  # counted in the chain it continues
        links = [head]
        while links[-1].task_id in successor:
            links.append(successor[links[-1].task_id])
        rows.append(_merged(links) if len(links) > 1 else head)
    return rows


def _merged(links: list[TaskAudit]) -> TaskAudit:
    row = TaskAudit(**{**asdict(links[0]), "links": len(links)})
    for name, spec in TaskAudit.__dataclass_fields__.items():
        values = [getattr(t, name) for t in links]
        if name in LAST:
            setattr(row, name, values[-1])
        elif name in LAST_PLAN:
            planned = [t for t in links if t.plans]
            setattr(row, name, getattr(planned[-1], name) if planned else values[-1])
        elif name == "review":
            setattr(row, name, next((v for v in reversed(values) if v), ""))
        elif name == "files_written":
            setattr(row, name, list(dict.fromkeys(path for v in values for path in v)))
        elif name in ("task_id", "chat_id", "created", "subagent", "continues", "links"):
            continue
        elif isinstance(values[0], bool):
            setattr(row, name, any(values))
        elif isinstance(values[0], (int, float)):
            setattr(row, name, sum(values))
        elif isinstance(values[0], list):
            setattr(row, name, [x for v in values for x in v])
        elif isinstance(values[0], dict):
            merged: dict[str, Any] = {}
            for v in values:
                for key, n in v.items():
                    merged[key] = merged.get(key, 0) + n
            setattr(row, name, merged)
    return row


def _clean_path(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _harness_key(start: dict[str, Any]) -> str:
    harness = start.get("harness") or {}
    key = harness.get("revision") or harness.get("version") or "?"
    if harness.get("rules"):
        key += f" rules={harness['rules']}"
    if start.get("guidance"):
        key += f" {start['guidance']}"
    return key


def audit_task(record: TaskRecord, events: list[dict[str, Any]], lint_configured: bool | None = None) -> TaskAudit:
    """Count one task's numbers from its stored events."""
    start = next((e for e in events if e.get("type") == "task_start"), {})
    audit = TaskAudit(
        task_id=record.id, chat_id=record.chat_id, created=record.created, model=record.model,
        mode=record.mode or start.get("mode", ""), subagent=bool(record.parent_id), harness=_harness_key(start),
        success=record.success, reason=record.reason, steps=record.steps, sessions=record.sessions,
        total_tokens=record.total_tokens, elapsed=record.elapsed, cost=record.cost, lint_configured=lint_configured,
        continues=record.continues, crashes=int(record.reason == "interrupted"),
    )
    calls: dict[str, dict[str, Any]] = {}
    written: dict[str, None] = {}  # ordered set
    refusals: Counter[str] = Counter()
    legacy: Counter[str] = Counter()
    last_plan: list[dict[str, Any]] | None = None
    last_completion = 0
    reviews: list[dict[str, Any]] = []
    reworked: set[int] = set()
    # Replayed from the tool results, so the handoff numbers do not depend on what a harness version recorded.
    log = CheckLog()
    log.enabled = True
    refused_commands: set[str] = set()  # Bash commands the file-tools rule refused and that were not sent again
    passed_before: set[str] = set()  # checks that had passed when the latest handoff happened
    known_before: set[str] = set()
    after_handoff = False  # in a session that began with handoff notes
    session_steps = 0
    session_wrote = progressed = False
    requests: list[tuple[int, list[str], bool]] = []  # per model request: completion tokens, calls' ids, handoff
    work: dict[str, str] = {}  # call id -> WORK category, from its result

    def progress() -> None:
        nonlocal progressed
        if after_handoff and not progressed:
            progressed = True
            audit.steps_to_progress.append(session_steps)

    for event in events:
        kind = event.get("type")
        if kind == "step_start":
            session_steps += 1
        elif kind == "continuation":
            if after_handoff and not progressed:
                audit.steps_to_progress.append(session_steps)  # a whole session without a write or a new check
            after_handoff, session_steps, session_wrote, progressed = True, 0, False, False
            passed_before = {c.command for c in log.latest() if c.passed}
            known_before = {c.command for c in log.latest()}
        if kind == "usage":  # emitted for each model request, before the tool calls it made (handoff notes too)
            requests.append((int(event.get("completion_tokens") or 0), [], bool(event.get("handoff"))))
        if kind == "tool_call":
            args = event.get("args") if isinstance(event.get("args"), dict) else {}
            calls[str(event.get("id"))] = {"name": event.get("name"), "args": args}
            if requests:
                requests[-1][1].append(str(event.get("id")))
            audit.tool_calls += 1
            if event.get("name") == "Bash" and str(args.get("command") or "") in refused_commands:
                refused_commands.discard(str(args.get("command")))
                audit.bash_insisted += 1
            if event.get("name") == "ViewPage":
                audit.page_views += 1
                if page_check(args) is not None:
                    audit.page_checks += 1
                    audit.page_expect_after_hint = audit.page_expect_after_hint or audit.page_hints > 0
        elif kind == "tool_result":
            call = calls.get(str(event.get("id")), {})
            name, args = event.get("name") or call.get("name"), call.get("args") or {}
            early = after_handoff and session_steps <= REWORK_STEPS
            call_id = str(event.get("id"))
            work[call_id] = ("write" if name in WRITE_TOOLS else "read" if name in READ_TOOLS else "plan"
                             if name == "Plan" else "verify" if name in ("RunTests", "ViewPage") else "other")
            if name == "Bash":  # counted when it ran: a refused command viewed and wrote nothing
                command = str(args.get("command") or "")
                if str(event.get("output") or "").startswith(FILE_TOOLS_REFUSED):
                    audit.bash_refused += 1
                    refused_commands.add(command)
                else:
                    found = file_tool_substitute(command)
                    if found:
                        audit.bash_view += found[0] == "view"
                        audit.bash_edit += found[0] == "edit"
                        work[call_id] = "read" if found[0] == "view" else "write"
            if name in WRITE_TOOLS and not event.get("is_error") and args.get("file_path"):
                written[_clean_path(str(args["file_path"]))] = None
                session_wrote = True
                log.wrote()
                progress()
            elif name == "Edit" and early and EDIT_MISS in str(event.get("output") or ""):
                audit.rework_edit_misses += 1
            elif name == "ViewPage":
                log.observe("ViewPage", args, str(event.get("output") or ""), bool(event.get("is_error")))
            elif name in ("Bash", "RunTests"):
                command = str(args.get("command") or "")
                key = check_of(command) if name == "Bash" else command
                if key and is_lint(key):
                    audit.lint_ran = True
                check = log.observe(str(name), args, str(event.get("output") or ""), bool(event.get("is_error")))
                if check is not None:
                    work[call_id] = "verify"
                if check is not None and after_handoff:
                    if check.command not in known_before:
                        progress()
                    elif early and check.command in passed_before and not session_wrote:
                        audit.rework_reruns += 1
        elif kind == "plan":
            audit.plans += 1
            last_plan = event.get("steps") or []
        elif kind == "step_review":
            audit.step_reviews += 1
            audit.step_review_findings += event["clean"] is False
            audit.step_review_escalations += event["escalation"]
            audit.step_review_cost += event["cost"]
        elif kind == "step_check":
            audit.program_checks += bool(event.get("ran"))
            audit.program_not_run += not event.get("ran")
            audit.program_ticks += bool(event.get("passed")) and event.get("step") is not None
            audit.program_check_seconds += float(event.get("seconds") or 0)
        elif kind == "rule" and event.get("action") == "refused":
            refusals[str(event.get("rule") or "?")] += 1
        elif kind == "rule" and event.get("rule") == "page-checks":
            audit.page_hints += 1
        elif kind == "rule" and event.get("rule") == "step-rework":
            found = REWORKED.match(str(event.get("detail") or ""))
            if found:
                audit.step_reworks += event.get("action") == "reminded"
                reworked.add(int(found[1]))
        elif kind == "rule" and event.get("rule") == "step-extension":
            audit.step_extensions += event.get("action") == "forced"
        elif kind == "rule" and event.get("rule") == "stall":
            audit.stalls += event.get("action") in ("reminded", "forced")
        elif kind == "tainted":
            audit.tainted = True
        elif kind == "instructions" and event["at"] == "load":
            audit.scoped_instruction_loads += len(event["files"])
        elif kind == "rule" and event.get("rule") == "budget":
            audit.budget_reminded |= event.get("action") == "reminded"
        elif kind == "usage" and not event.get("handoff"):
            last_completion = int(event.get("completion_tokens") or 0)
        elif kind == "notice":
            text = str(event.get("text") or "")
            if any(mark in text for mark in CUT_OFF_MARKS):
                audit.cut_offs += 1
                audit.cut_tokens += last_completion
            for mark, label in LEGACY_REFUSALS:
                if text.startswith(mark):
                    legacy[label] += 1
        elif kind == "handoff":
            audit.handoffs += 1
            notes = str(event.get("notes") or "")
            audit.handoff_truncated += bool(event.get("truncated"))
            audit.handoff_retried += bool(event.get("retried"))
            audit.handoff_plan_asked += bool(event.get("plan_asked"))
            audit.handoff_plan_line += bool(event.get("plan_asked") and event.get("plan_line"))
            audit.handoff_clean += bool(event.get("clean"))
            corrections = event.get("corrections", {})
            audit.handoff_corrected += any(corrections.values())
            for key, count in corrections.items():
                audit.handoff_corrections[key] += count
            if event.get("source") == "digest":
                audit.handoff_digests += 1
            else:
                _, compared = note_comparison(notes, written, log)
                if written:
                    named = len(written) - len(compared["unmentioned_files"])
                    audit.notes_coverage.append(round(named / len(written), 3))
                if compared["failed_checks"]:
                    audit.notes_contradictions += 1
        elif kind == "review":
            reviews.append(event)
    finishes = [e for e in events if e.get("type") == "finish"]
    if record.reason == "max_steps" and finishes and "progress" in finishes[-1]:
        audit.max_steps_progress = bool(finishes[-1]["progress"])
    audit.verdict = record.verdict or (str(finishes[-1].get("verdict") or "") if finishes else "")
    if after_handoff and not progressed and audit.handoffs and finishes:
        audit.steps_to_progress.append(session_steps)
    for tokens, ids, handoff in requests:  # a request's step and tokens split evenly over its calls
        kinds = ["handoff"] if handoff else [work.get(i, "other") for i in ids] or ["other"]
        for category in kinds:
            audit.work_steps[category] += 1 / len(kinds)
            audit.work_tokens[category] += tokens // len(kinds)
    audit.work_steps = {k: round(v, 2) for k, v in audit.work_steps.items()}
    audit.files_written = list(written)
    audit.code_written = any(path.lower().endswith(CODE_SUFFIXES) for path in written)
    audit.refusals = dict(refusals or legacy)  # once rules record themselves, their events are the count
    if last_plan is not None:
        audit.plan_done = bool(last_plan) and all(s.get("status") == "completed" for s in last_plan)
        audit.plan_steps = len(last_plan)
        audit.plan_steps_checked = sum(1 for s in last_plan if s.get("check"))
        audit.plan_by_check = sum(1 for s in last_plan if s.get("by") == "check")
        audit.plan_by_self = sum(1 for s in last_plan if s.get("by") == "self")
        # Read from the check itself, so plans recorded before H25 are classed the same way.
        audit.plan_by_weak_check = sum(1 for s in last_plan if s.get("by") == "check"
                                       and check_strength(s.get("check") or "") == "weak")
        audit.reworked_passed = sum(1 for s in last_plan if s.get("id") in reworked and s.get("by") == "check")
    audit.reworked_steps = len(reworked)
    if reviews:
        last = reviews[-1]
        if any(r.get("fix_again") for r in reviews):
            audit.review = "regression"
        elif last.get("skipped"):
            audit.review = "skipped"
        else:
            audit.review = "clean" if reviews[0].get("clean") else "findings"
    return audit


def collect(store: Store, *, since: float = 0.0, work_dir: str | Path | None = None, model: str | None = None,
            mode: str | None = "code") -> list[TaskAudit]:
    """The audited finished tasks, filtered by folder, model and mode (``None``: every mode)."""
    folders: dict[str, str | None] = {}
    lint: dict[str, bool | None] = {}
    found = []
    for record in store.finished_tasks(since, work_dir):
        if model and record.model != model:
            continue
        events = store.events(record.id)
        task_mode = record.mode or next((e.get("mode", "") for e in events if e.get("type") == "task_start"), "")
        if mode and task_mode != mode:
            continue
        if record.chat_id not in folders:
            chat = store.chat(record.chat_id)
            folders[record.chat_id] = chat.work_dir if chat else None
        folder = folders[record.chat_id]
        if folder not in lint:
            lint[folder] = (lint_command(folder) is not None) if folder and Path(folder).is_dir() else None
        found.append(audit_task(record, events, lint[folder]))
    return found


def _rate(hits: int, total: int) -> float | None:
    return round(hits / total, 3) if total else None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def _share_median(tasks: list[TaskAudit], field_name: str) -> float | None:
    """The median, over the tasks that spent any, of the share of ``work_steps`` / ``work_tokens`` on verifying."""
    shares = []
    for t in tasks:
        spent = getattr(t, field_name)
        total = sum(spent.values())
        if total:
            shares.append(spent["verify"] / total)
    return round(statistics.median(shares), 3) if shares else None


def summarize(tasks: list[TaskAudit]) -> dict[str, Any]:
    """The audit's numbers over *tasks* (docs/harness-plan.md, H0)."""
    multi = [t for t in tasks if len(t.files_written) >= MULTI_FILE]
    planned = [t for t in tasks if t.plans]
    succeeded_planned = [t for t in planned if t.success]
    linted = [t for t in tasks if t.lint_configured and t.code_written]
    hinted = [t for t in tasks if t.page_hints]
    refusals: Counter[str] = Counter()
    reviews: Counter[str] = Counter()
    for t in tasks:
        refusals.update(t.refusals)
        reviews[t.review or "none"] += 1
    succeeded = [t for t in tasks if t.success]
    by_handoffs: dict[str, list[TaskAudit]] = {}
    for t in tasks:
        by_handoffs.setdefault(str(t.handoffs) if t.handoffs < 2 else "2+", []).append(t)
    handoffs = sum(t.handoffs for t in tasks)
    coverage = [share for t in tasks for share in t.notes_coverage]
    return {
        "tasks": len(tasks),
        "success_rate": _rate(sum(1 for t in tasks if t.success), len(tasks)),
        # H14: of the tasks the model called done, what the program found.
        "verdicts": dict(Counter(t.verdict for t in succeeded if t.verdict)),
        "false_completion_rate": _rate(sum(1 for t in succeeded if t.verdict == "failing"), len(succeeded)),
        "multi_file_tasks": len(multi),
        "plan_rate_multi_file": _rate(sum(1 for t in multi if t.plans), len(multi)),
        "plan_updates_median": _median([t.plans for t in planned]),
        "plan_done_when_succeeded": _rate(sum(1 for t in succeeded_planned if t.plan_done), len(succeeded_planned)),
        # H2a: how many steps name a check, and who completed the steps (the program on evidence, or the model).
        "plan_steps": sum(t.plan_steps for t in planned),
        "plan_steps_with_check": _rate(sum(t.plan_steps_checked for t in planned), sum(t.plan_steps for t in planned)),
        "plan_completed_by_check": sum(t.plan_by_check for t in planned),
        "plan_completed_by_self": sum(t.plan_by_self for t in planned),
        # H25: of those by a check, how many by a weak one; and the program's own runs of checks.
        "plan_completed_by_weak_check": sum(t.plan_by_weak_check for t in planned),
        "program_checks": sum(t.program_checks for t in tasks),
        "program_ticks": sum(t.program_ticks for t in tasks),
        "program_not_run": sum(t.program_not_run for t in tasks),
        "program_check_seconds": round(sum(t.program_check_seconds for t in tasks), 1),
        "bash_file_use_per_task": round(sum(t.bash_view + t.bash_edit for t in tasks) / len(tasks), 2) if tasks else None,
        "bash_view": sum(t.bash_view for t in tasks),
        "bash_edit": sum(t.bash_edit for t in tasks),
        "bash_refused": sum(t.bash_refused for t in tasks),
        "bash_insisted": sum(t.bash_insisted for t in tasks),
        "lint_tasks": len(linted),
        "lint_rate": _rate(sum(1 for t in linted if t.lint_ran), len(linted)),
        "finish_refusals": dict(refusals),
        # H14b: looks at a page, how many compared a value, and whether the hint was taken up.
        "page_views": sum(t.page_views for t in tasks),
        "page_checks": sum(t.page_checks for t in tasks),
        "page_hinted_tasks": len(hinted),
        "page_expect_after_hint": _rate(sum(1 for t in hinted if t.page_expect_after_hint), len(hinted)),
        "cut_offs": sum(t.cut_offs for t in tasks),
        "cut_tokens": sum(t.cut_tokens for t in tasks),
        "handoffs": handoffs,
        # H19g: how the notes came out, and what the session after them repeated.
        "handoff_digest_rate": _rate(sum(t.handoff_digests for t in tasks), handoffs),
        "handoff_truncated_rate": _rate(sum(t.handoff_truncated for t in tasks), handoffs),
        "handoff_retried_rate": _rate(sum(t.handoff_retried for t in tasks), handoffs),
        "handoff_clean_rate": _rate(sum(t.handoff_clean for t in tasks), handoffs),
        "handoff_corrected": sum(t.handoff_corrected for t in tasks),
        "handoff_corrections": {key: sum(t.handoff_corrections[key] for t in tasks)
                                for key in ("missing_paths", "failed_checks", "unmentioned_files")},
        # H2f: handoffs that asked for the plan's statuses, and how often a readable PLAN: line came back.
        "handoff_plan_asked": sum(t.handoff_plan_asked for t in tasks),
        "handoff_plan_line_rate": _rate(sum(t.handoff_plan_line for t in tasks),
                                        sum(t.handoff_plan_asked for t in tasks)),
        "rework_reruns": sum(t.rework_reruns for t in tasks),
        "rework_edit_misses": sum(t.rework_edit_misses for t in tasks),
        "steps_to_progress_median": _median([n for t in tasks for n in t.steps_to_progress]),
        "notes_file_coverage": round(sum(coverage) / len(coverage), 3) if coverage else None,
        "notes_contradictions": sum(t.notes_contradictions for t in tasks),
        "success_by_handoffs": {key: _rate(sum(1 for t in group if t.success), len(group))
                                for key, group in sorted(by_handoffs.items())},
        # H18: how the tasks that did not succeed ended (max_steps, sessions_exhausted, stopped, error...).
        "ended_unfinished": dict(Counter(t.reason for t in tasks if not t.success)),
        # H33: rows that stand for a task and its Continues, and the runs in them that a crash or kill ended.
        "continued": sum(t.links > 1 for t in tasks),
        "crashes": sum(t.crashes for t in tasks),
        "step_extensions": sum(t.step_extensions for t in tasks),
        "stalls": sum(t.stalls for t in tasks),
        "stalled_tasks": sum(t.reason == "stalled" for t in tasks),
        "stall_verified_tasks": sum(bool(t.stalls) and t.verdict == "verified" for t in tasks),
        # H10a: tasks stopped at the cost limit, and tasks whose spending passed 80% of it.
        "budget_tasks": sum(t.reason == "budget" for t in tasks),
        "budget_reminded_tasks": sum(t.budget_reminded for t in tasks),
        "tainted_tasks": sum(t.tainted for t in tasks),
        "scoped_instruction_loads": sum(t.scoped_instruction_loads for t in tasks),
        "egress_refused": sum(t.refusals.get("tainted-egress", 0) for t in tasks),
        "max_steps_progress": {
            "with_progress": sum(t.max_steps_progress is True for t in tasks),
            "without_progress": sum(t.max_steps_progress is False for t in tasks),
        },
        # H3d: reworks, tasks stopped at the limit, and the share of reworked steps the program ticked in the end.
        "step_reworks": sum(t.step_reworks for t in tasks),
        "step_reviews": sum(t.step_reviews for t in tasks),
        "step_review_findings": sum(t.step_review_findings for t in tasks),
        "step_review_escalations": sum(t.step_review_escalations for t in tasks),
        "step_review_cost": round(sum(t.step_review_cost for t in tasks), 6),
        "rework_limit_tasks": sum(1 for t in tasks if t.reason == "rework_limit"),
        "rework_pass_rate": _rate(sum(t.reworked_passed for t in tasks), sum(t.reworked_steps for t in tasks)),
        # H24a: the share of a task's steps and completion tokens that went into verifying, and by verdict.
        "verify_step_share_median": _share_median(tasks, "work_steps"),
        "verify_token_share_median": _share_median(tasks, "work_tokens"),
        "verify_token_share_by_verdict": {verdict: _share_median([t for t in tasks if t.verdict == verdict],
                                                                 "work_tokens")
                                          for verdict in sorted({t.verdict for t in tasks if t.verdict})},
        "work_token_shares": {k: _rate(sum(t.work_tokens[k] for t in tasks),
                                       sum(sum(t.work_tokens.values()) for t in tasks)) for k in WORK},
        "steps_median": _median([t.steps for t in tasks]),
        "tool_calls_median": _median([t.tool_calls for t in tasks]),
        "elapsed_median": _median([t.elapsed for t in tasks]),
        "cost": round(sum(t.cost for t in tasks), 4),
        "reviews": dict(reviews),
    }


def grouped(tasks: list[TaskAudit]) -> list[dict[str, Any]]:
    """``summarize`` per (model, harness, sub-agent or not), in the order the groups first ran."""
    groups: dict[tuple[str, str, bool], list[TaskAudit]] = {}
    for t in tasks:
        groups.setdefault((t.model, t.harness, t.subagent), []).append(t)
    return [{"model": model, "harness": harness, "subagent": sub, **summarize(members)}
            for (model, harness, sub), members in groups.items()]


def report(tasks: list[TaskAudit]) -> dict[str, Any]:
    """What ``fam audit --json`` prints."""
    return {"groups": grouped(tasks), "tasks": [asdict(t) for t in tasks]}
