"""The Plan tool: the agent's plan for a larger piece of work, kept where the next step can see it.

Measured on the 27B models (docs/architecture.md, invariant 42): given a new project, the first reply
designed the whole thing in thinking -- 50,000 to 100,000 characters of algorithms and even whole
source files -- and then called ``ls``. Thinking is not sent back to the model, so the next step could
not see any of it and designed it all again, step after step. A plan passed to a tool is part of the
conversation instead: later steps read it, a fresh session gets it with its first message, and a task
that stopped hands it to the next task of the chat.

Measured as well: a plan recorded once is not kept current (7 steps recorded, 18 steps of work, the count
at 0 of 7 throughout). So the statuses are not left to the model's memory (docs/harness-plan.md H2a):

* every step has a number that never changes, so one step can be updated without sending the list again
  (``update=[{"id": 3, "status": "completed"}]``), and a list sent again keeps the numbers of the steps
  it repeats;
* a step may name the command that proves it (``check``). When that command passes, the agent marks the
  step completed itself (``Agent._tick``) and records who marked it (``by``: ``check``, or ``self`` for
  the model's own word);
* every result names the next step in full, which puts it back at the end of the context.

The tool itself only checks and records; the agent keeps the latest plan (see ``Agent._record_plan``).
"""

import copy
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from familiar.tools.base import Tool, ToolError
from familiar.tools.shell_syntax import check_strength

STATUSES = ("pending", "in_progress", "completed")
_SAME = {"done": "completed", "complete": "completed", "finished": "completed", "ok": "completed",
         "in-progress": "in_progress", "in progress": "in_progress", "active": "in_progress",
         "doing": "in_progress", "current": "in_progress", "todo": "pending", "not_started": "pending"}
_TEXT_KEYS = ("step", "content", "title", "description", "task", "text")  # TodoWrite and others say "content"
_CHECK_KEYS = ("check", "verify", "command", "test")
_ACCEPT_KEYS = ("accept", "done_when", "acceptance")
MARKS = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}
_MARKED = {"[x]": "completed", "[X]": "completed", "[>]": "in_progress", "[ ]": "pending"}
# A line as ``render`` writes it: "3. [x] the step (done when: ...; check: `command`, passed)".
_RENDERED = re.compile(r"^(\d+)\.\s*(\[[ xX>]\])\s*(.*)$")
_DETAILS = re.compile(r"\s*\((?:done when: (?P<accept>.*?))?(?:; )?(?:check: `(?P<check>.*)`(?P<passed>, passed)?)?\)$")
NO_CHECKS = ("\nNo step names a check. Where a command can prove a step, add it "
             '(update=[{"id": 1, "check": "<the command>"}]): the program then marks the step completed for you '
             "when that command passes.")

DESCRIPTION = (
    "Record your plan for a new project or for work spanning several files, and keep it current. "
    "List the steps in order. A step is an outcome that can be checked (\"the add command takes "
    "--category\"), not an action (\"read cli.py\"). Give each step the command that proves it in check: "
    "the exact command you will run with Bash, or RunTests. When that command passes after you changed "
    "files, the program marks the step completed for you. Put the decisions later steps rely on (file "
    "layout, names, algorithms, parameters) in notes. A plan holds parts and decisions, not code: code "
    "goes into Write. Your thinking is discarded after each step, but the plan stays in the conversation "
    "and is carried over to later sessions, so work from it instead of working the design out again. "
    "Steps are numbered. To mark a step yourself, send only update=[{\"id\": 2, \"status\": \"completed\"}]; "
    "send steps again only when the plan itself changes. Skip the plan for small single-file work."
)


@dataclass
class Step:
    """One step: an outcome, its status, and what proves it."""

    id: int  # given once, in order from 1, and never reused (0: not numbered yet)
    text: str
    status: str = "pending"
    check: str = ""  # the command that proves the step, as the model will run it
    accept: str = ""  # one sentence on when the step counts as done, for the reviewer and the user
    by: str = ""  # who marked it completed: "check" (the program, on a passing check) or "self" (the model)


@dataclass
class Plan:
    """The steps in order and the decisions that go with them."""

    steps: list[Step] = field(default_factory=list)
    notes: str = ""
    last_id: int = 0  # the highest number given so far: a removed step's number is not given again

    def completed(self) -> int:
        return sum(1 for step in self.steps if step.status == "completed")

    def open(self) -> list[Step]:
        """The steps not completed, in order."""
        return [step for step in self.steps if step.status != "completed"]

    def current(self) -> Step | None:
        """The step in progress, else the first one not yet completed."""
        for wanted in ("in_progress", "pending"):
            for step in self.steps:
                if step.status == wanted:
                    return step
        return None

    def candidates(self) -> list[Step]:
        """The steps a passing check may complete: those in progress, and the first one not completed."""
        found = [step for step in self.steps if step.status == "in_progress"]
        first = next(iter(self.open()), None)
        return found if first is None or first in found else [*found, first]

    def render(self) -> str:
        """The plan as a numbered checklist, for the model's messages: ``[x]`` completed, ``[>]`` in progress."""
        lines = []
        for step in self.steps:
            details = [f"done when: {step.accept}"] if step.accept else []
            if step.check:
                details.append(f"check: `{step.check}`" + (", passed" if step.by == "check" else ""))
            lines.append(f"{step.id}. {MARKS[step.status]} {step.text}" + (f" ({'; '.join(details)})" if details else ""))
        if self.notes:
            lines.append(f"\nNotes:\n{self.notes}")
        return "\n".join(lines)

    def to_event(self) -> dict[str, Any]:
        # A step the program completed says how much its check proves (H25): a weak one only ran.
        return {"steps": [{"id": s.id, "step": s.text, "status": s.status, "check": s.check, "accept": s.accept,
                           "by": s.by, **({"strength": check_strength(s.check)} if s.by == "check" else {})}
                          for s in self.steps], "notes": self.notes}


def _status(value: Any) -> str:
    text = str(value or "pending").strip().lower()
    text = _SAME.get(text, text.replace("-", "_").replace(" ", "_"))
    return text if text in STATUSES else "pending"


def _number(value: Any) -> int:
    """A step number as a model writes it (3, "3", "#3"), or 0."""
    try:
        return max(0, int(str(value).strip().lstrip("#")))
    except (TypeError, ValueError):
        return 0


def _first(item: dict, keys: tuple[str, ...]) -> str:
    return next((str(item[k]).strip() for k in keys if isinstance(item.get(k), str) and item[k].strip()), "")


def _step(item: Any) -> Step | None:
    if isinstance(item, dict):
        text = _first(item, _TEXT_KEYS)
        if not text:
            return None
        return Step(_number(item.get("id")), text, _status(item.get("status")),
                    _first(item, _CHECK_KEYS).strip("`"), _first(item, _ACCEPT_KEYS))
    text = str(item).strip()
    rendered = _RENDERED.match(text)
    if rendered:  # a line of render(): its number, and the check it carries
        body, check, accept, by = rendered[3].strip(), "", "", ""
        details = _DETAILS.search(body)
        if details and (details["check"] or details["accept"]):
            body, check, accept = body[:details.start()], details["check"] or "", details["accept"] or ""
            by = "check" if details["passed"] else ""
        status = _MARKED[rendered[2]]
        return Step(int(rendered[1]), body, status, check, accept, by if status == "completed" else "") if body else None
    for mark, status in _MARKED.items():
        if text.lstrip("-* ").startswith(mark):  # a checklist line
            return Step(0, text.lstrip("-* ")[len(mark):].strip(), status)
    return Step(0, text.lstrip("-* ").strip()) if text.strip("-* ") else None


def _items(value: Any, what: str) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = value.splitlines()
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ToolError(f"{what} must be a list of objects")
    return value


def parse_plan(steps: Any, notes: Any = "", previous: Plan | None = None) -> Plan:
    """Build a plan from what a model passed, accepting the usual near-misses.

    *steps* may be a list of ``{"step", "status", "check", "accept"}`` objects (or TodoWrite's ``content``),
    a list of strings, a JSON string of either, or a checklist with one step per line. Numbers: a step
    that names the ``id`` of a step of *previous*, or repeats its text exactly, keeps that number (and the
    check it had, unless it gives another); every other step gets the next number never used.
    """
    parsed = [s for s in (_step(item) for item in _items(steps, "steps")) if s is not None]
    if not parsed:
        raise ToolError("the plan has no steps; list them in order, each with a status")
    earlier = {step.id: step for step in previous.steps} if previous else {}
    last = previous.last_id if previous else 0
    first_plan = previous is None and all(s.id for s in parsed) and len({s.id for s in parsed}) == len(parsed)
    kept: set[int] = set()
    for step in parsed:  # the numbers a list names itself come first, so a repeated text does not take one
        if step.id in earlier and step.id not in kept:
            kept.add(step.id)
        elif not first_plan:  # a stored plan read back keeps its numbers; a model's own numbering is not trusted
            step.id = 0
    for step in parsed:
        if not step.id:
            same = next((s for s in earlier.values() if s.id not in kept and s.text.strip() == step.text), None)
            if same is not None:
                step.id = same.id
                kept.add(same.id)
            else:
                last += 1
                step.id = last
        old = earlier.get(step.id)
        if old is not None:
            step.check, step.accept = step.check or old.check, step.accept or old.accept
            step.by = old.by if step.status == old.status == "completed" else ""
    last = max([last, *(s.id for s in parsed)])
    return Plan(parsed, str(notes or "").strip() or (previous.notes if previous else ""), last)


def plan_from_text(text: str) -> Plan | None:
    """A plan read back from ``Plan.render``'s text (a stored task's), with its numbers; ``None`` when it holds none."""
    body, _, notes = text.partition("\nNotes:\n")
    try:
        return parse_plan(body.splitlines(), notes)
    except ToolError:
        return None


def apply_update(plan: Plan, update: Any) -> Plan:
    """A copy of *plan* with the changes of *update*: ``[{"id", "status"}]``, optionally ``check`` / ``accept`` / ``step``."""
    changed = copy.deepcopy(plan)
    known = {step.id: step for step in changed.steps}
    for item in _items(update, "update"):
        if not isinstance(item, dict):
            raise ToolError('each update is an object such as {"id": 2, "status": "completed"}')
        number = _number(item.get("id", item.get("step") if not isinstance(item.get("step"), str) else None))
        step = known.get(number)
        if step is None:
            raise ToolError(f"the plan has no step {item.get('id')!r}; its steps are numbered "
                            f"{', '.join(str(n) for n in known)}")
        text, check, accept = _first(item, _TEXT_KEYS), _first(item, _CHECK_KEYS).strip("`"), _first(item, _ACCEPT_KEYS)
        if "status" not in item and not (text or check or accept):
            raise ToolError(f"the update of step {number} changes nothing: give it a status ({', '.join(STATUSES)})")
        if "status" in item:
            status = _status(item["status"])
            if status != step.status:
                step.status, step.by = status, ""
        step.text, step.check, step.accept = text or step.text, check or step.check, accept or step.accept
    return changed


# The line a handoff asks for (H2f), as models write it: "PLAN: 1=done 2=doing", "**PLAN:** 1: done, 2: in
# progress", "`PLAN: 1=done`". A pair's status runs up to the next "<number>=" or the end of the line; a
# remark in brackets after it ("1=done (tests pass)") is passed over.
_STATUS_LINE = re.compile(r"^[ \t>*#`_-]*PLAN[ \t*_`]*:(.*)$", re.IGNORECASE | re.MULTILINE)
_STATUS_PAIR = re.compile(r"#?(\d+)[ \t]*[=:][ \t]*([A-Za-z][A-Za-z_ -]*?)(?:[ \t]*\([^()]*\))?"
                          r"(?=[\s,;|]+#?\d+[ \t]*[=:]|[\s,;.*`|]*$)")
_LINE_WORDS = {"done": "completed", "doing": "in_progress", "todo": "pending"}


def status_line(plan: Plan) -> str:
    """The plan's statuses as the one line a handoff asks for: ``1=done 2=doing 3=todo``."""
    words = {status: word for word, status in _LINE_WORDS.items()}
    return " ".join(f"{step.id}={words[step.status]}" for step in plan.steps)


def _line_status(word: str) -> str:
    """A status as written on the line (done, doing, todo, or a status's usual names); ``""`` when it is none."""
    word = " ".join(word.lower().split())
    normal = word.replace("-", "_").replace(" ", "_")
    return _LINE_WORDS.get(word) or _SAME.get(word) or _SAME.get(normal) or (normal if normal in STATUSES else "")


def read_status_line(text: str, plan: Plan) -> tuple[dict[int, str], str]:
    """The statuses a reply gives on its ``PLAN:`` line, by step number, and the reply without that line.

    The first such line that gives a readable status for a step the plan has counts; numbers the plan does
    not have and words that are not a status are skipped. A reply without such a line gives ``{}`` and the
    text as it was.
    """
    known = {step.id for step in plan.steps}
    for found in _STATUS_LINE.finditer(text):
        statuses = {}
        for number, word in _STATUS_PAIR.findall(found[1]):
            status = _line_status(word)
            if int(number) in known and status:
                statuses[int(number)] = status
        if statuses:
            end = found.end() + (text[found.end():found.end() + 1] == "\n")
            return statuses, (text[:found.start()] + text[end:]).strip()
    return {}, text


def describe(plan: Plan) -> str:
    """What a Plan call answers: the count, the next step in full, and the numbers still open."""
    done, total = plan.completed(), len(plan.steps)
    upcoming = plan.current()
    if upcoming is None:
        return f"Plan recorded: all {total} steps completed."
    check = f" (check: `{upcoming.check}`)" if upcoming.check else ""
    still = ", ".join(str(step.id) for step in plan.open())
    hint = "" if any(step.check for step in plan.steps) else NO_CHECKS
    return (f"Plan recorded: {done} of {total} steps completed. Next: {upcoming.id}. {upcoming.text}{check}\n"
            f"Not completed yet: {still}.{hint}")


def merge_plan(previous: Plan | None, steps: Any = None, notes: str = "", update: Any = None) -> Plan:
    """The plan a call would record, without changing *previous*; invalid model arguments raise ToolError."""
    has_steps, has_update = steps not in (None, "", []), update not in (None, "", [])
    if not has_steps and not has_update:
        raise ToolError('give steps (the whole plan) or update (changes by number, e.g. [{"id": 2, '
                        '"status": "completed"}])')
    if has_steps:
        recorded = parse_plan(steps, notes, previous)
    elif previous is None:
        raise ToolError("there is no plan to update yet: record one first, with steps")
    else:
        recorded = copy.deepcopy(previous)
        recorded.notes = str(notes or "").strip() or previous.notes
    if has_update:
        recorded = apply_update(recorded, update)
    return recorded


def make_plan_tool(on_update: Callable[[Plan], Any], current: Callable[[], Plan | None] = lambda: None) -> Tool:
    """Return the Plan tool; *on_update* receives every plan the model records, *current* gives the latest."""

    def plan(steps: Any = None, notes: str = "", update: Any = None) -> str:
        recorded = merge_plan(current(), steps, notes, update)
        said = on_update(recorded)  # what the agent adds: a step marked on the model's word whose check has not passed
        return describe(recorded) + (said if isinstance(said, str) else "")

    step = {
        "type": "object",
        "properties": {
            "step": {"type": "string", "description": "The outcome, and the files it touches."},
            "status": {"type": "string", "enum": list(STATUSES)},
            "check": {"type": "string",
                      "description": "The command that proves this step: exactly what you will run with Bash "
                                     "(e.g. python -m pytest tests/test_report.py), or RunTests. Leave it out "
                                     "when no command can."},
            "accept": {"type": "string", "description": "Optional: one sentence on when this step counts as done."},
            "id": {"type": "integer", "description": "The step's number, when repeating a step of the recorded plan."},
        },
        "required": ["step", "status"],
    }
    return Tool(
        "Plan",
        DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "steps": {"type": "array", "items": step,
                          "description": "The whole plan in order: for a new plan, or when the plan itself changes."},
                "update": {
                    "type": "array",
                    "description": "Changes to steps of the recorded plan, by number; the other steps stay as they are.",
                    "items": {"type": "object",
                              "properties": {"id": {"type": "integer"},
                                             "status": {"type": "string", "enum": list(STATUSES)},
                                             "check": {"type": "string"}},
                              "required": ["id"]},
                },
                "notes": {
                    "type": "string",
                    "description": "Decisions the later steps depend on: layout, names, algorithms, parameters. No code.",
                },
            },
        },
        plan,
    )
