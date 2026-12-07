"""The plan's two gates (docs/harness-plan.md H2b, H2e): no spreading out without a plan, no finish over open steps."""

import shlex
import sys
from io import StringIO
from pathlib import Path

from rich.console import Console

from conftest import rules_except

from familiar.agent import Agent
from familiar.cli.render import TerminalRenderer

PYTHON = shlex.quote(Path(sys.executable).as_posix())
FINISH = ("finish", {"success": True, "summary": "done"})
INSIST = ("finish", {"success": True, "summary": "done; step 3 was left out: it needs a server this machine lacks"})
THREE = ("Plan", {"steps": [{"step": "models", "status": "completed"}, {"step": "store", "status": "in_progress"},
                            {"step": "report", "status": "pending"}]})
ALL_DONE = ("Plan", {"update": [{"id": 2, "status": "completed"}, {"id": 3, "status": "completed"}]})


def allow(*_args, **_kwargs) -> bool:
    return True


def write(name: str) -> tuple[str, dict]:
    return ("Write", {"file_path": name, "content": "x = 1\n"})


def run(llm, registry, project, script, **kwargs):
    for call in script:
        llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=allow, **kwargs)
    result = agent.run("t")
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    return result, events, results, agent


def rules(events) -> list[tuple[str, str]]:
    return [(e["rule"], e["action"]) for e in events if e["type"] == "rule"]


def test_the_fourth_file_without_a_plan_is_refused_once(llm, registry, project):
    """H2b. Measured: 6 of 9 honest small jobs without a plan wrote exactly three files, so the fourth is the mark."""
    _, events, results, _ = run(llm, registry, project, [
        write("a.py"), write("b.py"), write("tmp/scratch.py"), write("c.py"), ("Read", {"file_path": "a.py"}),
        ("Edit", {"file_path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}),  # not a new file
        write("d.py"),  # the fourth, scratch not counted
        ("Plan", {"steps": [{"step": "five modules", "status": "completed"}]}),
        write("d.py"), write("e.py"), FINISH])
    assert all(not r.startswith("Error") for r in results[:6])
    assert results[6].startswith("Error: not written yet. d.py would be the 4th source file this task changes, and there is "
                                 "no plan. Record one with Plan first")
    assert not results[8].startswith("Error") and not results[9].startswith("Error")
    assert (project / "d.py").is_file() and rules(events) == [("plan-required", "refused")]


def test_configuration_dotfiles_and_docs_are_not_counted(llm, registry, project):
    """Measured: a module and its test were refused at .gitignore, the fourth file after pyproject.toml."""
    _, events, results, _ = run(llm, registry, project, [
        write("kvstore/__init__.py"), write("tests/test_kvstore.py"), write("pyproject.toml"), write(".gitignore"),
        write("README.md"), write("conftest.py"), write("kvstore/store.py"), FINISH])
    assert not any(r.startswith("Error") for r in results[:6])
    assert results[6].startswith("Error: not written yet. kvstore/store.py would be the 4th source file")
    assert rules(events) == [("plan-required", "refused")]


def test_a_small_job_goes_on_when_the_call_is_sent_again(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        write("a.py"), write("b.py"), write("c.py"), write("d.py"), write("d.py"), write("e.py"), FINISH])
    assert results[3].startswith("Error: not written yet.") and "send the same call again" in results[3]
    assert not results[4].startswith("Error") and not results[5].startswith("Error")
    assert rules(events) == [("plan-required", "refused")]


def test_the_plan_is_not_required_of_a_fix_pass_a_light_model_or_with_the_rule_off(llm, registry, project, monkeypatch):
    names = ["a.py", "b.py", "c.py", "d.py"]
    _, events, results, agent = run(llm, registry, project, [write("first.py"), FINISH])
    for name in names:  # a review's fix pass is a second run of the same agent: it works from the findings
        llm.add_tool_calls([write(name)])
    llm.add_tool_calls([FINISH])
    agent.run("fix what the review found")
    assert all((project / name).is_file() for name in names) and rules(events) == []

    registry.models["test"].guidance = "light"
    _, events, results, _ = run(llm, registry, project, [write(f"l{n}.py") for n in range(4)] + [FINISH])
    assert not results[3].startswith("Error") and "[note: l3.py is the 4th source file this task changes" in results[3]
    assert rules(events) == [("plan-required", "reminded")]

    registry.models["test"].guidance = ""
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    _, events, results, _ = run(llm, registry, project, [write(f"o{n}.py") for n in range(4)] + [FINISH])
    assert not any(r.startswith("Error") for r in results) and rules(events) == []


GLOB = ("Glob", {"pattern": "*"})
ONE = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": "pytest -q"},
                          {"step": "the CLI takes --category", "status": "pending"}]})
DONE = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]})


def told(results) -> list[int]:
    """The steps (1-based) whose result ends with the stale-plan reminder."""
    return [n for n, r in enumerate(results, 1) if "[plan: not updated for" in r]


def test_a_plan_left_alone_while_files_change_is_brought_back_after_the_status_line(llm, registry, project, monkeypatch):
    """H2c: after 4 steps on a local model, with the current step in full; then the count starts again."""
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("program-checks"))  # the reminder alone (H25 aside)
    reads = [("Glob", {"pattern": f"*{index}*"}) for index in range(9)]
    _, events, results, _ = run(llm, registry, project, [ONE, write("report.py"), *reads, DONE, DONE, FINISH])
    assert told(results) == [6, 10]  # four steps after the write, and four after that
    assert results[5].endswith(
        "plan 0/2 done]\n[plan: not updated for 4 steps, and report.py changed since. Current step: 1. the report "
        "groups by category. Its check is `pytest -q`: run it and the program marks the step for you. If it is "
        "done, mark it: Plan with update=[{\"id\": 1, \"status\": \"completed\"}].]")
    assert rules(events) == [("plan-stale", "reminded")] * 2 + [("step-evidence", "refused")]
    assert next(e for e in events if e["type"] == "rule")["detail"] == (
        "plan: not updated for 4 steps, and report.py changed since")


def test_the_reminder_waits_for_a_write_and_starts_over_when_the_plan_moves(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("program-checks"))
    _, _, results, _ = run(llm, registry, project, [
        ONE, *[("Glob", {"pattern": f"*{index}*"}) for index in range(5)],  # no write: the plan is not behind
        write("report.py"), GLOB, GLOB,
        ("Plan", {"update": [{"id": 1, "status": "completed"}]}),  # step 10: H3a requests its check
        ("Plan", {"update": [{"id": 1, "status": "completed"}]}),  # step 11: accepted; the count starts here
        write("cli.py"), *[("Glob", {"pattern": f"*{index}*"}) for index in range(4)], DONE, FINISH])
    assert told(results) == [16] and "cli.py changed since. Current step: 2. the CLI takes --category." in results[15]
    assert "report.py" not in results[15].split("[plan:")[1]


def test_a_cloud_model_is_reminded_later_and_light_or_off_never(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("program-checks"))
    script = [ONE, write("report.py"), *[("Glob", {"pattern": f"*{index}*"}) for index in range(8)], DONE, DONE, FINISH]
    registry.models["test"].guidance = "standard"
    assert told(run(llm, registry, project, script)[2]) == [10]
    registry.models["test"].guidance = "light"
    assert told(run(llm, registry, project, script)[2]) == []
    registry.models["test"].guidance = ""
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    assert told(run(llm, registry, project, script)[2]) == []


def test_finish_over_open_steps_is_refused_once_and_then_recorded(llm, registry, project):
    """H2e: the model may insist, and the result says which steps were left."""
    result, events, results, _ = run(llm, registry, project, [THREE, FINISH, INSIST])
    assert results[1].startswith("Error: finish rejected. The plan still has 2 step(s) not marked completed:\n"
                                 "2. [>] store\n3. [ ] report\n")
    assert result.success and result.summary.startswith("done; step 3") and result.plan_open == ["store", "report"]
    assert next(e for e in events if e["type"] == "finish")["plan_open"] == ["store", "report"]
    assert rules(events) == [("plan-open", "refused")]


def test_marking_the_steps_lets_finish_through(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [THREE, FINISH, ALL_DONE, FINISH])
    assert results[1].startswith("Error: finish rejected.") and result.success and result.plan_open == []
    assert "plan_open" not in next(e for e in events if e["type"] == "finish")


def test_an_honest_failure_a_light_model_and_the_rule_off_are_not_held(llm, registry, project, monkeypatch):
    result, events, _, _ = run(llm, registry, project, [THREE, ("finish", {"success": False, "summary": "stuck"})])
    assert not result.success and result.steps == 2 and result.plan_open == ["store", "report"] and rules(events) == []

    registry.models["test"].guidance = "light"
    result, events, _, _ = run(llm, registry, project, [THREE, FINISH])
    assert result.success and result.steps == 2 and result.plan_open == ["store", "report"] and rules(events) == []

    registry.models["test"].guidance = ""
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    result, events, _, _ = run(llm, registry, project, [THREE, FINISH])
    assert result.success and result.steps == 2 and result.plan_open == ["store", "report"] and rules(events) == []


def test_a_reply_without_a_tool_call_is_held_to_the_plan_too(llm, registry, project):
    llm.add_tool_calls([THREE])
    for text in ("All done.", "All done.", "Done; the report was left out.", "Done; the report was left out."):
        llm.add_text(text)
    result = Agent(registry, project).run("t")
    refused = llm.requests[3]["messages"][-1]
    assert refused["role"] == "user" and "The plan still has 2 step(s) not marked completed" in refused["content"]
    assert result.reason == "implicit_finish" and result.plan_open == ["store", "report"]


def test_open_steps_and_a_failing_check_are_one_refusal(llm, registry, project):
    (project / "check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    result, events, results, _ = run(llm, registry, project, [
        THREE, ("Bash", {"command": f"{PYTHON} check.py"}), FINISH, INSIST])
    assert results[2].startswith("Error: finish rejected, for 2 reasons:") and "2. [>] store" in results[2]
    assert rules(events) == [("checks-before-finish", "refused"), ("plan-open", "refused")]
    assert result.success and result.verdict == "failing" and result.plan_open == ["store", "report"]


def test_the_terminal_names_the_steps_left_open_and_who_marked_the_others():
    out = StringIO()
    render = TerminalRenderer(Console(file=out, width=200, color_system=None))
    render({"type": "plan", "id": "c1", "notes": "", "steps": [
        {"id": 1, "step": "models", "status": "completed", "check": "pytest -q", "accept": "", "by": "check"},
        {"id": 2, "step": "store", "status": "completed", "check": "", "accept": "", "by": "self"},
        {"id": 3, "step": "report", "status": "pending", "check": "", "accept": "", "by": ""}]})
    render({"type": "finish", "success": True, "summary": "ok", "reason": "finished", "steps": 1, "total_tokens": 10,
            "elapsed": 1.0, "verdict": "unverified", "plan_open": ["report"]})
    text = out.getvalue()
    assert "models (verified by its check)" in text and "store (its own word)" in text
    assert "plan steps not completed when it finished: report" in text
