"""H3a: Plan completion meets the check log once per unproven step or failing command."""

import pytest

from familiar.agent.checks import CheckLog
from familiar.agent.rules import Rules, RunState, StepEvidence
from familiar.models.types import ToolCall
from familiar.tools.plan import merge_plan, parse_plan
from familiar.tools.workspace import Workspace
from tests.test_plan_rules import FINISH, PYTHON, run, write

CHECK = f'{PYTHON} -c "assert 1 + 1 == 2"'
OTHER = f'{PYTHON} -c "assert 2 + 2 == 4"'
ONE = {"step": "the result is correct", "status": "pending", "check": CHECK}
TWO = {"step": "the other result is correct", "status": "pending", "check": OTHER}
DONE = ("Plan", {"update": [{"id": 1, "status": "completed"}]})
BOTH = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]})


def refusals(events):
    return [e for e in events if e["type"] == "rule" and e["rule"] == "step-evidence"]


def plans(events):
    return [e for e in events if e["type"] == "plan"]


def test_unproven_completion_is_refused_once_then_keeps_the_self_report_path(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [ONE], "notes": "keep this decision"}),
        ("Plan", {**DONE[1], "notes": "not recorded on refusal"}), DONE, FINISH])
    assert len(plans(events)) == 2  # a refusal emits no plan and changes neither statuses nor notes
    assert plans(events)[0]["steps"][0]["status"] == "pending"
    assert plans(events)[-1]["notes"] == "keep this decision"
    assert plans(events)[-1]["steps"][0]["by"] == "self"
    assert results[1].startswith("Error: Plan update rejected: (a) unproven steps 1.")
    assert f"1. `{CHECK}`" in results[1] and "a command with Bash or RunTests" in results[1]
    assert "send this update again" in results[1] and "will be accepted" in results[1]
    assert "marked on your word only" in results[2]
    assert [e["detail"] for e in refusals(events)] == [results[1].splitlines()[0]]
    assert refusals(events)[0]["action"] == "refused"


def test_a_check_passed_before_completion_is_recorded_as_check(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [ONE]}), ("Bash", {"command": CHECK}), DONE, FINISH])
    assert not refusals(events) and plans(events)[-1]["steps"][0]["by"] == "check"
    assert not results[2].startswith("Error")


def test_two_steps_are_verified_on_resubmission_after_their_checks_pass(llm, registry, project):
    result, events, results, agent = run(llm, registry, project, [
        ("Plan", {"steps": [ONE, TWO]}), write("result.py"), BOTH,
        ("Bash", {"command": CHECK}), ("Bash", {"command": OTHER}), BOTH, FINISH])
    assert len(refusals(events)) == 1 and "1, 2" in refusals(events)[0]["detail"]
    assert f"1. `{CHECK}`" in results[2] and f"2. `{OTHER}`" in results[2]
    before_resubmission = plans(events)[-2]["steps"]
    assert [(s["status"], s["by"]) for s in before_resubmission] == [("completed", "check"), ("pending", "")]
    assert [s["by"] for s in plans(events)[-1]["steps"]] == ["check", "check"]
    assert agent.checks.proven(CHECK, project) and agent.checks.proven(OTHER, project)
    assert result.verdict == "verified" and "all 2 steps completed" in results[5]


def test_only_new_step_numbers_are_listed_when_old_and_new_are_submitted_together(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [ONE, TWO]}), DONE, BOTH, BOTH, FINISH])
    assert len(refusals(events)) == 2
    assert f"2. `{OTHER}`" in results[2] and f"1. `{CHECK}`" not in results[2]
    assert "(a) unproven steps 2." in results[2]
    assert [s["by"] for s in plans(events)[-1]["steps"]] == ["self", "self"]


@pytest.mark.parametrize("plan_checks", [True, False])
def test_each_new_failing_command_is_refused_once_even_for_a_step_without_check(
        llm, registry, project, monkeypatch, plan_checks):
    if not plan_checks:
        monkeypatch.setenv("FAMILIAR_RULES", "step-evidence")
    (project / "check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    (project / "other_check.py").write_text("raise SystemExit(2)\n", encoding="utf-8")
    first, second = f"{PYTHON} check.py", f"{PYTHON} other_check.py"
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [{"step": "ready", "status": "pending"}]}),
        ("Bash", {"command": first}), DONE, ("Bash", {"command": second}), DONE,
        ("Plan", {**DONE[1], "notes": "These unrelated checks predate this step."}),
        ("finish", {"success": False, "summary": "other checks fail"})])
    assert len(refusals(events)) == 2
    assert f"(b) failing commands `{first}`" in results[2]
    assert "notes explaining why" in results[2]
    assert second in results[4] and first not in results[4] and "(a)" not in results[4]
    assert plans(events)[-1]["steps"][0]["by"] == "self"
    assert "unrelated checks" in plans(events)[-1]["notes"]


def test_a_stale_passing_check_does_not_prove_completion(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [ONE]}), ("Bash", {"command": CHECK}), write("result.py"), DONE,
        ("Bash", {"command": CHECK}), DONE, FINISH])
    assert len(refusals(events)) == 1 and "(a) unproven steps 1." in results[3]
    assert plans(events)[-1]["steps"][0]["by"] == "check" and result.verdict == "verified"


def test_both_reasons_share_one_event_and_only_new_objects_are_listed(llm, registry, project):
    (project / "check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    failed = f"{PYTHON} check.py"
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [ONE, TWO]}), ("Bash", {"command": failed}), DONE, BOTH, BOTH,
        ("finish", {"success": False, "summary": "other checks fail"})])
    assert len(refusals(events)) == 2
    assert "(a) unproven steps 1; (b) failing commands" in results[2].splitlines()[0]
    assert failed in refusals(events)[0]["detail"]
    assert "(a) unproven steps 2." in results[3] and failed not in results[3]


@pytest.mark.parametrize("existing", [False, True])
def test_whole_list_completion_including_new_steps_is_refused(llm, registry, project, existing):
    script = [("Plan", {"steps": [ONE]})] if existing else []
    completed = ("Plan", {"steps": [{**ONE, "status": "completed"}, {**TWO, "status": "completed"}]})
    _, events, results, _ = run(llm, registry, project, [*script, completed, completed, FINISH])
    assert len(refusals(events)) == 1 and "(a) unproven steps 1, 2." in results[len(script)]
    assert len(plans(events)) == 1 + existing
    assert [s["by"] for s in plans(events)[-1]["steps"]] == ["self", "self"]


def test_reopening_or_repeating_completed_steps_is_not_held_even_with_a_failure(llm, registry, project):
    (project / "check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [{"step": "ready", "status": "completed"}]}),
        ("Bash", {"command": f"{PYTHON} check.py"}),
        ("Plan", {"steps": [{"step": "ready", "status": "completed", "check": CHECK}]}),
        ("Plan", {"update": [{"id": 1, "status": "pending"}]}),
        ("finish", {"success": False, "summary": "reopened"})])
    assert not refusals(events) and all(not results[n].startswith("Error") for n in (0, 2, 3))
    assert plans(events)[-1]["steps"][0]["status"] == "pending"


@pytest.mark.parametrize("setting", ["light", "without-step-evidence", "off", "without-plan-checks"])
def test_light_and_disabled_features_preserve_the_existing_behavior(llm, registry, project, monkeypatch, setting):
    if setting == "light":
        registry.models["test"].guidance = "light"
    elif setting == "without-step-evidence":
        monkeypatch.setenv("FAMILIAR_RULES", "plan-checks")
    elif setting == "without-plan-checks":
        monkeypatch.setenv("FAMILIAR_RULES", "step-evidence")
    else:
        monkeypatch.setenv("FAMILIAR_RULES", "off")
    _, events, results, _ = run(llm, registry, project, [("Plan", {"steps": [ONE]}), DONE, FINISH])
    assert not refusals(events) and not results[1].startswith("Error")
    assert plans(events)[-1]["steps"][0]["by"] == "self"
    assert ("marked on your word only" in results[1]) == (setting in ("light", "without-step-evidence"))


@pytest.mark.parametrize("args,error", [
    ({}, "give steps"),
    ({"steps": 7}, "steps must be a list"),
    ({"steps": [{}]}, "the plan has no steps"),
    ({"update": [{"id": 9, "status": "completed"}]}, "the plan has no step 9"),
    ({"update": [None]}, "each update is an object"),
    ({"update": [{"id": 1}]}, "changes nothing"),
    ({"update": [{"id": 1, "status": "completed"}, {"id": 9}]}, "the plan has no step 9"),
])
def test_invalid_arguments_reach_the_tools_own_error_without_changing_the_plan(llm, registry, project, args, error):
    _, events, results, _ = run(llm, registry, project, [
        ("Plan", {"steps": [ONE]}), ("Plan", args),
        ("finish", {"success": False, "summary": "invalid update"})])
    assert results[1].startswith("Error:") and error in results[1]
    assert not refusals(events) and len(plans(events)) == 1
    assert plans(events)[0]["steps"][0]["status"] == "pending"


def test_update_without_a_plan_reaches_the_tool_error(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [DONE, FINISH])
    assert "there is no plan to update yet" in results[0] and not refusals(events)


@pytest.mark.parametrize("mode,read_only,subagent,held", [
    ("code", False, False, True), ("code", False, True, True),
    ("code", True, True, False), ("research", False, False, False), ("write", False, False, False),
])
def test_rule_scope_uses_real_run_state_and_check_log(project, mode, read_only, subagent, held):
    state = RunState(mode, "standard", read_only, subagent, 1, parse_plan([ONE]), CheckLog(),
                     workspace=Workspace(project))
    events = []
    rules = Rules([StepEvidence()], lambda kind, **data: events.append({"type": kind, **data}))
    assert bool(rules.before_tool(ToolCall("p", "Plan", "{}"), DONE[1], state)) == held
    assert state.plan.steps[0].status == "pending"
    assert len(events) == int(held)


def test_shared_merge_is_pure_for_whole_list_and_incremental_updates():
    previous = parse_plan([ONE, TWO], "original")
    original = previous.to_event()
    for args in ({**BOTH[1], "notes": "new notes"},
                 {"steps": [{**ONE, "status": "completed"}, TWO], "update": [{"id": 2, "status": "completed"}]}):
        merged = merge_plan(previous, **args)
        assert merged.completed() == 2 and previous.to_event() == original
