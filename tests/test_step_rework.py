"""H3d: a step's check that fails after the step was marked done is reworked at most twice, then the run stops."""

import pytest

from familiar.agent import ChatSession
from familiar.agent.checks import CheckLog
from familiar.agent.rules import Rules, RunState, StepRework
from familiar.audit import collect, summarize
from familiar.models.types import ToolCall
from familiar.store import Store
from familiar.tools.plan import parse_plan
from familiar.tools.workspace import Workspace
from familiar.worktree import git
from tests.test_plan_rules import PYTHON, run

CHECK = f"{PYTHON} check.py"
ONE = {"step": "make it pass", "status": "pending", "check": CHECK}
PLAN = ("Plan", {"steps": [ONE]})
DONE = ("Plan", {"update": [{"id": 1, "status": "completed"}]})
RUN = ("Bash", {"command": CHECK})
GIVE_UP = ("finish", {"success": False, "summary": "the check still fails"})
NOTES = "## Next\nMake check.py pass: state.txt must hold 0, then run the check again.\n\n## Done\nWrote state.txt."


def state(code: int) -> tuple[str, dict]:
    """Write the exit code check.py will give."""
    return ("Write", {"file_path": "state.txt", "content": f"{code}\n"})


@pytest.fixture(autouse=True)
def checker(project):
    (project / "check.py").write_text(
        'import sys\nfrom pathlib import Path\nsys.exit(int(Path("state.txt").read_text(encoding="utf-8")))\n',
        encoding="utf-8")


def reworks(events) -> list[tuple[str, str]]:
    return [(e["action"], e["detail"]) for e in events if e["type"] == "rule" and e["rule"] == "step-rework"]


def said(results) -> list[str]:
    """The step-rework line each tool result carries, or ``""``."""
    return [next((line for line in r.splitlines() if line.startswith(("[step 1,", "[step 1:"))), "") for r in results]


def test_a_failure_before_the_step_is_submitted_is_debugging_and_not_counted(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        PLAN, state(1), RUN, RUN, RUN, state(0), RUN, ("finish", {"success": True, "summary": "done"})])
    assert not reworks(events) and not any(said(results))
    assert "[plan: step 1 is verified" in results[6]


def test_two_reworks_are_said_with_their_count_and_a_pass_ends_the_counting(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [
        PLAN, state(1), DONE, RUN, RUN, state(0), RUN, state(1), RUN, RUN, GIVE_UP])
    assert results[2].startswith("Error: Plan update rejected")  # refused by step-evidence, still submitted
    first, second = said(results)[3], said(results)[4]
    assert first.startswith("[step 1, rework 1/2: its check failed after the step was marked done:")
    assert f"`{CHECK}` (exit code 1)" in first and "run this check again" in first
    assert second.startswith("[step 1, rework 2/2:") and "the next failure stops the run" in second
    assert reworks(events) == [("reminded", first), ("reminded", second)]
    assert "[plan: step 1 is verified" in results[6]
    # Ticked by the program: later failures of its check are not reworks of it.
    assert not said(results)[8] and not said(results)[9]
    assert result.reason == "finished" and result.plan.startswith("1. [x]")


def test_the_third_failure_stops_the_run_with_notes_and_it_can_be_continued(llm, registry, project, tmp_path):
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    git.git("config", "user.email", "test@example.com", cwd=project)
    git.git("add", ".", cwd=project)
    git.git("commit", "-qm", "initial", cwd=project)
    store = Store(tmp_path / "state.db")
    events = []
    chat = ChatSession(registry, project, store=store, model_commit_messages=False, approver=lambda *_: True,
                       subtasks=False, isolate=False, on_event=events.append)
    for call in (PLAN, state(1), DONE, RUN, RUN, RUN):
        llm.add_tool_calls([call])
    llm.add_text(NOTES)
    result = chat.run("make check.py pass")
    assert result.success is False and result.reason == "rework_limit"
    assert result.summary.startswith(f"Stopped: step 1 (make it pass) failed its check 3 times after it was marked "
                                      f"done; the last run was `{CHECK}` (exit code 1). Where it got to:")
    assert NOTES in result.summary
    assert [action for action, _ in reworks(events)] == ["reminded", "reminded", "forced"]
    assert reworks(events)[-1][1] == result.summary.split("Stopped: ", 1)[1].split(". Where", 1)[0]
    tools = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert len(tools) == 6 and "after 2 reworks" in tools[-1] and "The run stops here" in tools[-1]
    assert "kept failing after it was reworked twice" in llm.requests[-1]["messages"][-1]["content"]
    record = store.tasks(chat.chat_id)[-1]
    assert record.reason == "rework_limit" and record.state["notes"] == NOTES

    for call in (("Read", {"file_path": "state.txt"}), state(0), RUN,
                 ("finish", {"success": True, "summary": "check.py passes"})):
        llm.add_tool_calls([call])
    resumed = ChatSession(registry, project, store=store, model_commit_messages=False, approver=lambda *_: True,
                          subtasks=False, isolate=False, chat_id=chat.chat_id)
    again = resumed.run("", continues=record.id)
    assert again.success and again.reason == "finished"
    assert NOTES in llm.requests[-4]["messages"][1]["content"]
    store.close()


@pytest.mark.parametrize("line,counted", [("PLAN: 1=done", True), ("PLAN: 1=doing", False)])
def test_a_handoff_plan_line_that_calls_the_step_done_submits_it(llm, registry, project, line, counted):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([PLAN], prompt_tokens=100)
    llm.add_tool_calls([state(1)], prompt_tokens=800)  # past the handoff mark
    llm.add_text(f"{line}\n{NOTES}")
    _, events, results, _ = run(llm, registry, project, [RUN, GIVE_UP])
    assert [e["type"] for e in events].count("handoff") == 1
    assert said(results)[0].startswith("[step 1, rework 1/2:") == counted
    assert len(reworks(events)) == counted


def test_while_an_extension_is_coming_the_last_steps_still_count(llm, registry, project):
    """H18c: the task is making progress (it wrote files), so the limit of 8 would move; no wrap-up yet."""
    result, _, results, _ = run(llm, registry, project, [PLAN, state(1), DONE, RUN, RUN, RUN], max_steps=8)
    assert said(results)[4].startswith("[step 1, rework 2/2:")  # step 5: 3 steps left, counted
    assert result.reason == "rework_limit"


def test_in_the_last_steps_a_failure_is_not_counted_and_asks_to_wrap_up(llm, registry, project):
    # Without an extension coming (H18c): with one, the limit is about to move and the counting goes on.
    result, events, results, _ = run(llm, registry, project, [
        PLAN, state(1), DONE, *[("Bash", {**RUN[1], "timeout": 30 + index}) for index in range(4)],
        GIVE_UP], max_steps=8, step_extension="off")  # rework reserve, without stall's identical-call signal
    assert said(results)[3].startswith("[step 1, rework 1/2:")  # step 4: 4 steps left
    for text in said(results)[4:7]:  # steps 5-7: 3, 2 and 1 left
        assert text.startswith("[step 1, no steps left to rework it:")
        assert "say in finish's summary that step 1 did not pass" in text
    assert result.reason == "finished"
    assert [action for action, _ in reworks(events)] == ["reminded"] * 4


def test_light_guidance_is_told_without_a_count_and_never_stopped(llm, registry, project):
    registry.models["test"].guidance = "light"
    result, events, results, _ = run(llm, registry, project, [PLAN, state(1), DONE, RUN, RUN, RUN, RUN, GIVE_UP])
    assert not results[2].startswith("Error")  # step-evidence does not hold light guidance
    for text in said(results)[3:7]:
        assert text.startswith("[step 1, rework: its check failed") and "/2" not in text
    assert result.reason == "finished" and len(reworks(events)) == 4


@pytest.mark.parametrize("setting", ["plan-checks,step-evidence", "off"])
def test_switched_off_the_run_goes_on_as_before(llm, registry, project, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    result, events, results, _ = run(llm, registry, project, [PLAN, state(1), DONE, DONE, RUN, RUN, RUN, RUN, GIVE_UP])
    assert result.reason == "finished" and result.steps == 9
    assert not reworks(events) and not any("rework" in r for r in results)


def test_audit_counts_reworks_stops_and_the_share_passed_after_rework(llm, registry, project, tmp_path):
    store = Store(tmp_path / "state.db")
    second = tmp_path / "second"
    second.mkdir()
    (second / "check.py").write_bytes((project / "check.py").read_bytes())
    for root, script in ((project, [PLAN, state(1), DONE, RUN, state(0), RUN,
                                    ("finish", {"success": True, "summary": "done"})]),
                         (second, [PLAN, state(1), DONE, RUN, RUN, RUN])):
        for call in script:
            llm.add_tool_calls([call])
        if root == second:
            llm.add_text(NOTES)
        chat = ChatSession(registry, root, store=store, model_commit_messages=False,
                           approver=lambda *_: True, subtasks=False, isolate=False)
        chat.run("make check.py pass")
    passed, stopped = collect(store)
    assert (passed.step_reworks, passed.reworked_steps, passed.reworked_passed) == (1, 1, 1)
    assert (stopped.step_reworks, stopped.reworked_steps, stopped.reworked_passed) == (2, 1, 0)
    summary = summarize([passed, stopped])
    assert (summary["step_reworks"], summary["rework_limit_tasks"], summary["rework_pass_rate"]) == (3, 1, 0.5)
    store.close()


@pytest.mark.parametrize("mode,read_only,subagent,told", [
    ("code", False, False, True), ("code", False, True, True),
    ("code", True, True, False), ("research", False, False, False), ("write", False, False, False),
])
def test_scope_and_a_call_that_ran_no_check_adds_nothing(project, mode, read_only, subagent, told):
    state = RunState(mode, "standard", read_only, subagent, 1, parse_plan([ONE]), CheckLog(), max_steps=100,
                     workspace=Workspace(project))
    rules = Rules([StepRework()], lambda kind, **data: None)
    assert rules.before_tool(ToolCall("p", "Plan", "{}"), DONE[1], state) is None
    state.checks.observe("Bash", RUN[1], "[exit code 1]", False)
    text = rules.after_tool(ToolCall("b", "Bash", "{}"), RUN[1], "[exit code 1]", False, state)
    assert text.startswith("\n[step 1, rework 1/2:") == told
    listing = {"command": "ls"}
    assert rules.after_tool(ToolCall("l", "Bash", "{}"), listing, "check.py\n[exit code 0]", False, state) == ""
