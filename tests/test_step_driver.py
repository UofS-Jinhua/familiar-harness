"""The step driver: the plan moves one step at a time (docs/harness-plan-appendix.md H48).

Measured on a palace run: 15 stale-plan reminders went unanswered and steps 2-7 were marked in one call at the end.
Opt-in (``FAMILIAR_RULES=all,step-driver``): before a write, a step the work left behind is settled first. Every
test runs a real agent against the scripted model, with real files and commands.
"""

import pytest
from test_plan_rules import rules, run
from test_program_checks import (  # noqa: F401
    BAD,
    CHECK,
    GOOD,
    PYTHON,
    WRITE_CHECKER,
    last_plan,
    program_checks,
    venv,
)

ON = "all,step-driver"
GIVE_UP = ("finish", {"success": False, "summary": "the check still fails"})
CLI = ("Write", {"file_path": "cli.py", "content": "import sys\n"})
CHECK2 = f"{PYTHON} check2.py"
MISSING = "no-such-program-here --verify"
PLAN = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": CHECK,
                            "accept": "rows come out grouped"},
                           {"step": "the CLI takes --category", "status": "pending", "check": CHECK2}]})


def globs(count: int) -> list[tuple[str, dict]]:
    return [("Glob", {"pattern": f"*{index}*"}) for index in range(count)]


def test_off_by_default_the_write_goes_through_and_plan_stale_speaks(llm, registry, project, monkeypatch):
    monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)
    _, events, results, _ = run(llm, registry, project, [PLAN, WRITE_CHECKER, BAD, *globs(2), CLI, GIVE_UP])
    assert not results[5].startswith("Error")
    assert not any(name == "step-driver" for name, _ in rules(events))
    assert ("plan-stale", "reminded") in rules(events)


def test_a_passing_check_ticks_the_step_and_the_write_goes_through(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", ON)
    _, events, results, _ = run(llm, registry, project, [PLAN, WRITE_CHECKER, GOOD, *globs(2), CLI, GIVE_UP])
    [ran] = program_checks(events)
    assert (ran["step"], ran["at"], ran["passed"]) == (1, "step-driver", True)
    assert not results[5].startswith("Error") and (project / "cli.py").is_file()
    assert "the program ran step 1's check" in results[5]
    assert last_plan(events)[0]["by"] == "check"
    assert not rules(events)  # neither a refusal nor a plan-stale reminder


def test_a_failing_check_means_the_step_is_in_work_and_never_holds_a_write(llm, registry, project, monkeypatch):
    """Measured: 15 of one run's 17 holds stopped a model fixing the very step it was asked to settle."""
    monkeypatch.setenv("FAMILIAR_RULES", ON)
    x = ("Write", {"file_path": "x.py", "content": ""})
    _, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_CHECKER, BAD, *globs(2), CLI, *globs(4), x, GIVE_UP])
    assert not any(r.startswith("Error") for r in results)
    assert (project / "cli.py").is_file() and (project / "x.py").is_file()
    # The program still tries the check at every due point: it ticks the step once the work is done.
    assert [(e["at"], e["passed"]) for e in program_checks(events)] == [("step-driver", False)] * 2
    assert not rules(events)  # and nobody nags: no refusal, no plan-stale reminder


def test_a_step_left_behind_holds_the_write_twice_at_most(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", ON)
    x = ("Write", {"file_path": "x.py", "content": ""})
    y = ("Write", {"file_path": "y.py", "content": ""})
    plan = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress",
                                "check": MISSING, "accept": "rows come out grouped"},
                               {"step": "the CLI takes --category", "status": "pending"}]})
    _, events, results, _ = run(llm, registry, project, [
        plan, WRITE_CHECKER, BAD, *globs(2), CLI, CLI, *globs(4), x, x, *globs(4), y, GIVE_UP])
    held = results[5]
    assert held.startswith("Error: not written yet. The plan moves one step at a time: step 1 of 2 has been the "
                           "current step for 4 steps")
    assert "Step 1: the report groups by category. Done when: rows come out grouped." in held
    assert f"Its check: `{MISSING}`; it cannot prove the step (it is no command found here): replace it" in held
    assert "send the same call again and it is written" in held
    assert not results[6].startswith("Error") and (project / "cli.py").is_file()  # sent again: written
    assert results[11].startswith("Error: not written yet.")  # the next due point: held a second time
    assert not results[12].startswith("Error") and (project / "x.py").is_file()
    assert not results[17].startswith("Error") and (project / "y.py").is_file()  # twice per step at most
    assert [r for r in rules(events) if r[0] == "step-driver"] == [("step-driver", "refused")] * 2
    assert not any(name == "plan-stale" for name, _ in rules(events))  # the driver takes its place


def test_a_later_step_already_passing_is_named(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", ON)
    _, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_CHECKER, BAD, ("Write", {"file_path": "check2.py", "content": "print('ok')\n"}),
        ("Bash", {"command": CHECK2}), CLI, GIVE_UP])
    # The current step's check fails, and still the write waits: a later step that passes shows the work moved on.
    assert results[5].startswith("Error: not written yet.") and "it failed:" in results[5]
    assert "Already passing on the current files: the check of step 2." in results[5]
    assert [s["status"] for s in last_plan(events)] == ["in_progress", "pending"]  # only the current step is ticked


def test_a_step_without_a_check_is_for_the_model_to_mark(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", ON)
    plan = ("Plan", {"steps": [{"step": "the scene", "status": "in_progress"}, {"step": "the README"}]})
    _, events, results, _ = run(llm, registry, project, [
        plan, ("Write", {"file_path": "a.py", "content": ""}), *globs(3), CLI,
        ("Plan", {"update": [{"id": 1, "status": "completed"}]}), CLI, GIVE_UP])
    assert "Step 1: the scene. It has no check, so only you can say when it is done." in results[5]
    assert not program_checks(events)
    assert not results[7].startswith("Error") and last_plan(events)[0]["by"] == "self"


@pytest.mark.parametrize("setting", ["all", "all,-step-driver", "step-driver,-step-driver"])
def test_only_an_explicit_name_turns_it_on(llm, registry, project, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    _, events, results, _ = run(llm, registry, project, [PLAN, WRITE_CHECKER, BAD, *globs(2), CLI, GIVE_UP])
    assert not results[5].startswith("Error") and not any(n == "step-driver" for n, _ in rules(events))
