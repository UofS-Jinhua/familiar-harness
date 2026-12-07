"""H2f: at a handoff the notes give the plan's real statuses on one line, and the next session starts from them."""

import sys
from pathlib import Path

import pytest

from familiar import audit
from familiar.agent import Agent
from familiar.agent.prompts import HANDOFF_REQUEST
from familiar.store import Store
from familiar.tools.plan import parse_plan, read_status_line, status_line

PYTHON = Path(sys.executable).as_posix()
STEP_CHECK = f"{PYTHON} check.py"
OTHER_CHECK = f"{PYTHON} other.py"
STEPS = [{"step": "the model module", "status": "in_progress"}, {"step": "the cli", "status": "pending"},
         {"step": "the report", "status": "pending"}]
NOTES = ("## Next\nWrite the report in report.py.\n\n## Do not retry\nNone\n\n## Decisions\nCLI in cli.py.\n\n"
         "## Done\nThe model module and the cli.")
CORRECTIONS = "\n\n## Program corrections\n\nWorkspace paths that do not exist:\n- `report.py`\n- `cli.py`"


def allow(*_args, **_kwargs) -> bool:
    return True  # the venv's python is outside the project, which asks for approval


@pytest.fixture
def plan():
    return parse_plan([{"step": "a", "status": "completed"}, {"step": "b", "status": "in_progress"}, {"step": "c"}])


def test_the_line_is_written_from_the_plan_and_read_the_ways_models_write_it(plan):
    assert status_line(plan) == "1=done 2=doing 3=todo"
    every = {1: "completed", 2: "in_progress", 3: "pending"}
    for text in ("PLAN: 1=done 2=doing 3=todo", "PLAN: 1=done, 2=doing, 3=todo.", "**PLAN:** 1=done 2=in progress 3=todo",
                 "**PLAN: 1=done 2=doing 3=todo**", "`PLAN: 1: done; 2: in-progress; 3: not started`",
                 "plan: #1=completed #2=doing #3=pending", "PLAN: 1=done (tests pass) 2=doing 3=todo"):
        assert read_status_line(text + "\n## Next\nx", plan) == (every, "## Next\nx"), text
    # Numbers the plan does not have and words that are not a status are left out; the rest counts.
    assert read_status_line("PLAN: 1=done 7=done 2=blocked\r\n## Next", plan) == ({1: "completed"}, "## Next")
    # A line further down is found and cut out; a "Plan:" remark before it is not the line.
    assert read_status_line("Plan: keep going\nPLAN: 3=done\n## Next", plan) == (
        {3: "completed"}, "Plan: keep going\n## Next")


def test_a_reply_without_a_readable_line_is_left_as_it_was(plan):
    for text in ("## Next\nno line here", "PLAN: 1=blocked 9=done\n## Next", "PLAN = 1=done", "PLAN:\n1=done"):
        assert read_status_line(text, plan) == ({}, text)


def hand_off(llm, registry, project, script, notes, *, finishes=2, **kwargs):
    """A run whose last call of *script* fills the context, whose notes reply is *notes*, then finishes."""
    registry.models["test"].context_length = 1000  # hands off past the 750-token hard threshold
    for name in ("check.py", "other.py"):
        (project / name).write_text("print('checked')\n", encoding="utf-8")
    for n, call in enumerate(script):
        llm.add_tool_calls([call], prompt_tokens=800 if n == len(script) - 1 else 100)
    llm.add_text(notes)
    for _ in range(finishes):  # steps still open: the first finish is refused (H2e)
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow, **kwargs).run("build the inventory")
    request = llm.requests[len(script)]["messages"][-1]["content"]
    opening = llm.requests[len(script) + 1]["messages"][1]["content"]
    [handoff] = [e for e in events if e["type"] == "handoff"]
    return result, events, request, opening, handoff


def test_the_next_session_starts_from_the_statuses_the_notes_give(llm, registry, project):
    result, events, request, opening, handoff = hand_off(
        llm, registry, project, [("Plan", {"steps": STEPS}), ("Glob", {"pattern": "*"})],
        f"PLAN: 1=done 2=doing 3=todo\n{NOTES}")

    assert request.endswith("on the first line of your reply, give the status of every step of the plan as it "
                            "really is now, in exactly this form:\nPLAN: 1=doing 2=todo 3=todo\nUse done, doing or "
                            "todo for each of the step numbers 1, 2, 3. The program updates the plan from that line.")
    assert "1. [x] the model module\n2. [>] the cli\n3. [ ] the report" in opening
    assert "## Next\nWrite the report in report.py." in opening
    assert "## Done\nThe model module and the cli." in opening
    assert "## Decisions (kept by the program from every session)\nCLI in cli.py." in opening
    assert "PLAN: 1=done" not in opening  # the line went into the plan, not into the notes
    assert handoff["notes"] == NOTES + CORRECTIONS
    assert (handoff["plan_asked"], handoff["plan_line"], handoff["plan_steps"]) == (True, True, 2)
    plans = [e for e in events if e["type"] == "plan"]
    assert plans[-1]["id"] == "" and events.index(plans[-1]) < events.index(handoff)
    assert [(s["status"], s["by"]) for s in plans[-1]["steps"]] == [
        ("completed", "self"), ("in_progress", ""), ("pending", "")]  # on the model's word: no check names it
    assert result.success and result.plan.startswith("1. [x] the model module\n2. [>] the cli")


def test_a_reply_without_the_line_changes_nothing(llm, registry, project):
    _, events, request, opening, handoff = hand_off(
        llm, registry, project, [("Plan", {"steps": STEPS}), ("Glob", {"pattern": "*"})], NOTES)
    assert "PLAN: 1=doing 2=todo 3=todo" in request
    assert "1. [>] the model module\n2. [ ] the cli" in opening and handoff["notes"] == NOTES + CORRECTIONS
    assert (handoff["plan_asked"], handoff["plan_line"], handoff["plan_steps"]) == (True, False, 0)
    assert all(e["id"] for e in events if e["type"] == "plan")  # only the Plan call's own


def test_an_unreadable_line_stays_in_the_notes(llm, registry, project):
    notes = f"PLAN: 1=finished-ish 4=done\n{NOTES}"
    _, _, _, opening, handoff = hand_off(
        llm, registry, project, [("Plan", {"steps": STEPS}), ("Glob", {"pattern": "*"})], notes)
    assert "1. [>] the model module" in opening and handoff["notes"] == notes + CORRECTIONS
    assert (handoff["plan_line"], handoff["plan_steps"]) == (False, 0)


def test_a_step_the_program_completed_on_a_check_stays_completed(llm, registry, project):
    steps = [{"step": "first", "status": "in_progress", "check": STEP_CHECK},
             {"step": "second", "status": "pending", "check": OTHER_CHECK}, {"step": "third", "status": "pending"}]
    _, events, _, opening, handoff = hand_off(llm, registry, project, [
        ("Plan", {"steps": steps}),
        ("Write", {"file_path": "a.txt", "content": "x\n"}),
        ("Bash", {"command": STEP_CHECK}),  # ticks the first step
        ("Bash", {"command": OTHER_CHECK}),  # passes, but nothing was written since: no tick of its own
    ], f"PLAN: 1=todo 2=done 3=doing\n{NOTES}")
    last = [e for e in events if e["type"] == "plan"][-1]["steps"]
    # The first stays the program's; the second is proven by the run on the files as they are; the third moved.
    assert [(s["status"], s["by"]) for s in last] == [("completed", "check"), ("completed", "check"),
                                                      ("in_progress", "")]
    assert handoff["plan_steps"] == 2
    assert f"1. [x] first (check: `{STEP_CHECK}`, passed)\n2. [x] second (check: `{OTHER_CHECK}`, passed)" in opening


@pytest.mark.parametrize("rules", ["", "plan-checks,plan-handoff"])
def test_a_step_the_line_calls_done_whose_check_never_ran_stays_open(llm, registry, project, monkeypatch, rules):
    """H3a at a handoff: measured, a PLAN: line completed four steps whose inline checks never ran."""
    if rules:
        monkeypatch.setenv("FAMILIAR_RULES", rules)  # without step-evidence: the line is taken as before
    steps = [{"step": "first", "status": "in_progress", "check": STEP_CHECK},
             {"step": "second", "status": "pending"}, {"step": "third", "status": "pending", "check": OTHER_CHECK}]
    _, events, _, opening, handoff = hand_off(llm, registry, project, [
        ("Plan", {"steps": steps}),
        ("Write", {"file_path": "a.txt", "content": "x\n"}),
        ("Plan", {"update": [{"id": 3, "status": "completed"}]}),  # refused once by step-evidence when it is on
        ("Glob", {"pattern": "*"}),
    ], f"PLAN: 1=done 2=done 3=done\n{NOTES}", finishes=3)
    after = next(e for e in events if e["type"] == "handoff")
    first = [e for e in events if e["type"] == "plan" and events.index(e) < events.index(after)][-1]["steps"]
    if rules:
        assert [(s["status"], s["by"]) for s in first] == [("completed", "self")] * 3
    else:  # the checked steps stay open for the next session; the one without a check is taken on its word
        assert [(s["status"], s["by"]) for s in first] == [("in_progress", ""), ("completed", "self"),
                                                           ("in_progress", "")]
        assert handoff["plan_steps"] == 2  # the first was in progress already
        assert f"1. [>] first (check: `{STEP_CHECK}`)" in opening and "2. [x] second" in opening


def test_the_notes_at_the_step_limit_align_the_plan_too(llm, registry, project):
    llm.add_tool_calls([("Plan", {"steps": STEPS})])
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text(f"PLAN: 1=done 2=done 3=doing\n{NOTES}")
    events = []
    result = Agent(registry, project, on_event=events.append, max_steps=2).run("build the inventory")
    assert result.reason == "max_steps" and "PLAN: 1=doing 2=todo 3=todo" in llm.requests[-1]["messages"][-1]["content"]
    assert result.plan.startswith("1. [x] the model module\n2. [x] the cli\n3. [>] the report")
    assert result.notes == NOTES + CORRECTIONS and result.plan_open == ["the report"]


def test_rules_off_send_the_request_of_before(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    notes = f"PLAN: 1=done 2=doing 3=todo\n{NOTES}"
    _, events, request, opening, handoff = hand_off(
        llm, registry, project, [("Plan", {"steps": STEPS}), ("Glob", {"pattern": "*"})], notes, finishes=1)
    assert request == HANDOFF_REQUEST
    assert "1. [>] the model module" in opening and handoff["notes"] == notes
    assert (handoff["plan_asked"], handoff["plan_line"], handoff["plan_steps"]) == (False, False, 0)


def test_without_a_plan_nothing_is_asked(llm, registry, project):
    _, _, request, _, handoff = hand_off(llm, registry, project, [("Glob", {"pattern": "*"}), ("Glob", {"pattern": "*"})],
                                         NOTES, finishes=1)
    assert "PLAN:" not in request and handoff["plan_asked"] is False


def test_the_audit_counts_the_lines_asked_for_and_read(project, tmp_path):
    store = Store(tmp_path / "audit.db")
    chat = store.new_chat(project)
    task_id = store.add_task(chat, "t", "m", project, mode="code")
    for event in ({"type": "handoff", "source": "model", "notes": "n", "plan_asked": True, "plan_line": True,
                   "plan_steps": 2},
                  {"type": "continuation", "session": 2},
                  {"type": "handoff", "source": "model", "notes": "n", "plan_asked": True, "plan_line": False,
                   "plan_steps": 0},
                  {"type": "continuation", "session": 3},
                  {"type": "handoff", "source": "digest", "notes": "n"}):  # from before H2f: not asked
        store.record_event(task_id, event)
    store.finish_task(task_id, success=True, result="r", reason="finished")
    [found] = audit.collect(store)
    store.close()
    assert (found.handoffs, found.handoff_plan_asked, found.handoff_plan_line) == (3, 2, 1)
    summary = audit.summarize([found])
    assert summary["handoff_plan_asked"] == 2 and summary["handoff_plan_line_rate"] == 0.5
