"""H18d: visible repetition is explained, then stopped with resumable notes if it recurs soon."""

import json

import pytest

from conftest import rules_except

from familiar.agent import ChatSession
from familiar.agent.checks import CheckLog
from familiar.agent.rules import Rules, RunState, Stall, default_rules
from familiar.audit import collect, summarize
from familiar.models.types import ToolCall
from familiar.store import Store
from familiar.tools.plan import parse_plan
from familiar.tools.workspace import Workspace
from familiar.worktree import git
from tests.test_plan_rules import PYTHON, run

CHECK = f"{PYTHON} check.py"
RUN = ("Bash", {"command": CHECK})
# A check the program can run itself (inside the folder) and that never passes: one outside it needs approval,
# which the program never asks for, and such a step is not counted as stuck (CheckLog.blocked).
NEVER = "test -f never.flag"
GIVE_UP = ("finish", {"success": False, "summary": "blocked"})
DONE = ("finish", {"success": True, "summary": "done"})
NOTES = "## Next\nTry a different check.py implementation.\n\n## Do not retry\nRepeating the same call made no progress."


@pytest.fixture(autouse=True)
def stops_at_once(monkeypatch):
    """Without the fresh session a stall gets first (tests/test_stall_progress.py)."""
    monkeypatch.setenv("FAMILIAR_RULES", "all,-stall-restart")


@pytest.fixture(autouse=True)
def checker(project):
    (project / "check.py").write_text(
        'import sys\nfrom pathlib import Path\nsys.exit(int(Path("state.txt").read_text(encoding="utf-8")))\n',
        encoding="utf-8")
    (project / "read.txt").write_text("".join(f"line {i}\n" for i in range(100)), encoding="utf-8")


def write(value):
    return "Write", {"file_path": "state.txt", "content": f"{value}\n"}


def read(index):
    return "Read", {"file_path": "read.txt", "offset": index + 1, "limit": 1}


def stalls(events):
    return [(e["action"], e["detail"]) for e in events if e["type"] == "rule" and e["rule"] == "stall"]


def stop(llm, registry, project, calls, **kwargs):
    for call in calls:
        llm.add_tool_calls([call])
    llm.add_text(NOTES)
    return run(llm, registry, project, [], **kwargs)


def test_three_failures_with_writes_name_the_check(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [write(1), RUN, write(1), RUN, write(1), RUN, GIVE_UP])
    assert result.reason == "finished"
    assert len(stalls(events)) == 1 and stalls(events)[0][0] == "reminded"
    assert f"check `{CHECK}` failed 3 consecutive runs" in stalls(events)[0][1]
    assert "with file changes between each run" in results[5]
    assert results[5].index("[step 6/") < results[5].index("[stall:")
    assert "Change your approach, or call finish(success=false)" in results[5]


def test_failures_without_intervening_writes_do_not_count(llm, registry, project):
    _, events, _, _ = run(llm, registry, project, [write(1), RUN, read(0), RUN, read(1), RUN, GIVE_UP])
    assert not stalls(events)


def test_a_pass_breaks_the_failure_streak(llm, registry, project):
    _, events, _, _ = run(llm, registry, project, [write(1), RUN, write(0), RUN, write(1), RUN, GIVE_UP])
    assert not stalls(events)


def test_identical_calls_across_turns_are_compared_as_sorted_json(llm, registry, project):
    call = read(0)
    reordered = call[0], dict(reversed(list(call[1].items())))
    result, events, results, _ = run(llm, registry, project, [call, reordered, call, GIVE_UP])
    assert result.reason == "finished" and len(stalls(events)) == 1
    assert "tool call `Read " in results[2] and "repeated 3 consecutive times" in results[2]


@pytest.mark.parametrize("calls", [[read(0), read(0), read(1), read(0)], [read(0), read(1), read(2)]])
def test_an_intervening_call_or_different_arguments_breaks_repetition(llm, registry, project, calls):
    _, events, _, _ = run(llm, registry, project, [*calls, GIVE_UP])
    assert not stalls(events)


def test_first_write_starts_the_fifteen_step_clock(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [write(1), *(read(i) for i in range(15)), GIVE_UP])
    assert result.reason == "finished" and len(stalls(events)) == 1
    assert "15 steps without a successful Write / Edit or a newly passing check" in results[15]


def test_twenty_reading_steps_before_writing_are_not_stalled(llm, registry, project):
    _, events, _, _ = run(llm, registry, project, [*(read(i) for i in range(20)), write(1), GIVE_UP])
    assert not stalls(events)


def test_a_new_passing_check_resets_the_quiet_clock(llm, registry, project):
    _, events, _, _ = run(llm, registry, project, [write(0), *(read(i) for i in range(14)), RUN,
                                               *(read(i) for i in range(13)), GIVE_UP])
    assert not stalls(events)


def test_a_command_that_failed_and_now_passes_counts_as_progress(llm, registry, project):
    """A smoke script that passes after a repair by commands alone is progress: no stall reminder."""
    smoke = ("Bash", {"command": f"{PYTHON} - <<'EOF'\nfrom pathlib import Path\n"
                                "print(Path('tmp/ready.flag').read_text(encoding='utf-8'))\nEOF"})
    repair = "Bash", {"command": "mkdir -p tmp && printf ready > tmp/ready.flag"}
    _, events, results, agent = run(llm, registry, project, [
        write(0), smoke, *(("Bash", {"command": "ls", "timeout": 20 + i % 2}) for i in range(11)),
        repair, smoke, ("Bash", {"command": "ls"}), GIVE_UP,
    ])
    assert "[exit code 1]" in results[1]
    assert "ready\n[exit code 0]" in results[14]
    assert not agent.checks.latest()
    assert not stalls(events)


def test_a_command_that_always_passes_is_not_progress(llm, registry, project):
    """Running a command that never failed again and again is no progress."""
    # Vary the timeout so the same command does not trip the identical-tool-call signal first.
    calls = [("Bash", {"command": "ls", "timeout": 20 + i % 2}) for i in range(15)]
    _, events, results, _ = run(llm, registry, project, [write(0), *calls, GIVE_UP])
    assert all("[exit code 0]" in output for output in results[1:16])
    assert stalls(events) == [("reminded", "15 steps without a successful Write / Edit or a newly passing check"
                                          " since writing began")]


def test_successful_edits_reset_the_quiet_clock(llm, registry, project):
    edit = "Edit", {"file_path": "state.txt", "old_string": "1", "new_string": "0"}
    _, events, _, _ = run(llm, registry, project, [write(1), ("Read", {"file_path": "state.txt"}),
                                               *(read(i) for i in range(12)), edit,
                                               *(read(i) for i in range(13)), GIVE_UP])
    assert not stalls(events)


def test_a_plan_step_has_twenty_five_steps_to_be_verified(llm, registry, project):
    plan = "Plan", {"steps": [{"step": "make the check pass", "check": NEVER}]}
    _, events, results, _ = run(llm, registry, project, [plan, *(write(i) for i in range(25)), GIVE_UP])
    assert len(stalls(events)) == 1
    assert "plan step 1 (make the check pass) used 25 steps without program verification" in results[25]


def test_completing_the_plan_after_a_reminder_is_not_a_stall(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("step-evidence"))  # completed on the model's word, at once
    plan = "Plan", {"steps": [{"step": "one", "check": NEVER}]}
    complete = "Plan", {"update": [{"id": 1, "status": "completed"}]}
    # reminded at step 26; the plan is completed on the model's word at step 36, ten steps later
    # the second DONE: the first is refused once, the check the program ran still failing
    result, events, _, _ = run(llm, registry, project, [plan, *(write(i) for i in range(34)), complete, DONE, DONE])
    assert [action for action, _ in stalls(events)] == ["reminded"]
    assert result.success and result.reason == "finished"


def test_a_self_completed_plan_still_counts_its_last_step(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("step-evidence"))
    plan = "Plan", {"steps": [{"step": "one", "check": CHECK}]}
    complete = "Plan", {"update": [{"id": 1, "status": "completed"}]}
    _, events, results, _ = run(llm, registry, project, [plan, complete, *(write(i) for i in range(25)), GIVE_UP])
    assert len(stalls(events)) == 1
    assert "plan step 1 (one) used 25 steps without program verification" in results[26]


def test_a_step_without_a_check_is_not_counted_against_the_program(llm, registry, project):
    """Measured on the H27 run: a fix pass's step 7 had no check; the model worked on the next steps, tests went
    from 39 to 66 passing, and the task was stopped as stalled on step 7 -- which nothing could ever verify."""
    plan = "Plan", {"steps": [{"step": "the guest view"}, {"step": "the tests", "check": CHECK}]}
    _, events, _, _ = run(llm, registry, project, [plan, *(write(i) for i in range(40)), GIVE_UP])
    assert not stalls(events)  # writing all along: the quiet signal stays silent too


def test_changing_the_current_plan_step_restarts_its_clock(llm, registry, project):
    plan = "Plan", {"steps": [{"step": "one"}, {"step": "two"}]}
    change = "Plan", {"update": [{"id": 2, "status": "in_progress"}]}
    _, events, _, _ = run(llm, registry, project, [plan, *(write(i) for i in range(20)), change,
                                               *(write(i) for i in range(20)), GIVE_UP])
    assert not stalls(events)


def test_repeated_stall_stops_with_notes_and_can_continue(llm, registry, project, tmp_path):
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    git.git("config", "user.email", "test@example.com", cwd=project)
    git.git("add", ".", cwd=project)
    git.git("commit", "-qm", "initial", cwd=project)
    store = Store(tmp_path / "state.db")
    events = []
    chat = ChatSession(registry, project, store=store, model_commit_messages=False, approver=lambda *_: True,
                       subtasks=False, isolate=False, on_event=events.append)
    for _ in range(4):
        llm.add_tool_calls([read(0)])
    llm.add_text(NOTES)
    result = chat.run("fix the check")
    assert not result.success and result.reason == "stalled" and result.steps == 4
    assert "Read" in result.summary and "repeated 3 consecutive times" in result.summary and NOTES in result.summary
    assert [action for action, _ in stalls(events)] == ["reminded", "forced"]
    assert "kept stalling after a specific reminder" in llm.requests[-1]["messages"][-1]["content"]
    record = store.tasks(chat.chat_id)[-1]
    assert record.reason == "stalled" and record.state["notes"] == NOTES
    assert not any(e["type"] == "rule" and e["rule"] == "step-extension" for e in events)
    for call in (("Read", {"file_path": "state.txt"}), write(0), RUN, DONE):
        llm.add_tool_calls([call])
    resumed = ChatSession(registry, project, store=store, model_commit_messages=False, approver=lambda *_: True,
                          subtasks=False, isolate=False, chat_id=chat.chat_id)
    again = resumed.run("", continues=record.id)
    assert again.success and again.reason == "finished"
    opening = llm.requests[-4]["messages"][1]["content"]
    assert "## Next\nTry a different check.py implementation." in opening
    assert ("## Do not retry (kept by the program from every session)\n"
            "Repeating the same call made no progress.") in opening
    assert record.state["do_not_retry"] == ["Repeating the same call made no progress."]
    store.close()


@pytest.mark.parametrize("gap,forced", [(7, True), (8, False)])
def test_second_stall_at_ten_steps_stops_but_at_eleven_only_reminds(llm, registry, project, gap, forced):
    calls = [read(0)] * 3 + [read(i + 1) for i in range(gap)] + [read(0)] * 3
    if forced:
        result, events, _, _ = stop(llm, registry, project, calls)
        assert result.reason == "stalled"
    else:
        result, events, _, _ = run(llm, registry, project, [*calls, GIVE_UP])
        assert result.reason == "finished"
    assert [action for action, _ in stalls(events)] == ["reminded", "forced" if forced else "reminded"]


def test_light_guidance_only_reminds(llm, registry, project):
    registry.models["test"].guidance = "light"
    result, events, _, _ = run(llm, registry, project, [read(0)] * 6 + [GIVE_UP])
    assert result.reason == "finished" and len(stalls(events)) == 4
    assert all(action == "reminded" for action, _ in stalls(events))


@pytest.mark.parametrize("mode,read_only,subagent", [
    ("code", False, False), ("code", False, True), ("code", True, True),
    ("research", False, False), ("research", True, True),
])
def test_scope_for_repeated_calls_and_checks(project, mode, read_only, subagent):
    state = RunState(mode, "standard", read_only, subagent, 1, None, CheckLog(), workspace=Workspace(project))
    rule = Stall()
    assert rule.applies(state)
    for i in range(3):
        (project / "state.txt").write_text("1\n", encoding="utf-8")
        state.checks.wrote("state.txt")
        state.checks.observe("RunTests", {"command": CHECK}, "[tests FAILED · exit code 1]", False)
        rule.after_tool(ToolCall(str(i), "RunTests", "{}"), {}, "", False, state)
        state.step = i + 1
        text = rule.turn_end(state)
    assert f"check `{CHECK}` failed 3 consecutive runs" in text
    state.tool_calls = [ToolCall(str(i), "Read", '{"file_path": "read.txt"}') for i in range(3)]
    assert "tool call `Read" in rule.turn_end(state)


@pytest.mark.parametrize("mode,read_only", [("code", True), ("research", False), ("research", True)])
def test_read_only_and_research_do_not_use_the_quiet_write_signal(project, mode, read_only):
    state = RunState(mode, "standard", read_only, False, 1, None, CheckLog(), workspace=Workspace(project))
    rule = Stall()
    state.checks.wrote("state.txt")
    assert rule.turn_end(state) == ""
    state.step = 30
    assert rule.turn_end(state) == ""


def test_read_only_has_no_plan_step_limit(project):
    plan = parse_plan([{"step": "read the code"}])
    state = RunState("code", "standard", True, True, 1, plan, CheckLog())
    rule = Stall()
    assert rule.turn_end(state) == ""
    state.step = 30
    assert rule.turn_end(state) == ""


@pytest.mark.parametrize("by,stalled", [("self", True), ("check", False)])
def test_the_last_step_needs_program_verification_to_end_its_clock(by, stalled):
    state = RunState("research", "standard", False, False, 1, parse_plan([{"step": "one", "check": "pytest -q"}]),
                     CheckLog())
    rule = Stall()
    assert rule.turn_end(state) == ""
    state.plan.steps[0].status, state.plan.steps[0].by = "completed", by
    state.step = 2
    assert rule.turn_end(state) == ""  # the step that completes the plan restarts its clock
    state.step = 27
    assert ("used 25 steps without program verification" in rule.turn_end(state)) == stalled


def test_calls_inside_one_turn_and_invalid_json_are_counted(project):
    state = RunState("research", "standard", False, False, 1, None, CheckLog())
    state.tool_calls = [ToolCall(str(i), "Read", "{broken") for i in range(3)]
    rule = Stall()
    assert "repeated 3 consecutive times" in rule.turn_end(state)
    assert len(rule._calls) == 3
    state.tool_calls = [ToolCall("last", "Read", json.dumps({"file_path": "different.txt"}))]
    assert rule.turn_end(state) == ""


def test_reminder_events_keep_the_whole_evidence_even_with_periods_and_json_braces(project):
    state = RunState("code", "standard", False, False, 1, None, CheckLog())
    arguments = {"command": "pytest . --maxfail=1"}
    state.tool_calls = [ToolCall(str(i), "Bash", json.dumps(arguments)) for i in range(3)]
    events = []
    rules = Rules([Stall()], lambda kind, **data: events.append({"type": kind, **data}))
    text = rules.turn_end(state)
    assert events[0]["detail"] == f'tool call `Bash {json.dumps(arguments, sort_keys=True)}` repeated 3 consecutive times'
    assert events[0]["detail"] in text


def test_elapsed_steps_across_review_fix_runs_are_task_level(project):
    state = RunState("code", "standard", False, False, 20, None, CheckLog())
    rule = Stall()
    state.checks.wrote("state.txt")
    assert rule.turn_end(state) == ""
    state.steps_before, state.step = 30, 5
    assert "15 steps without" in rule.turn_end(state)


@pytest.mark.parametrize("setting", ["off", ",".join(r.name for r in default_rules() if r.name != "stall")])
def test_switching_off_stall_preserves_all_prior_output(llm, registry, project, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    result, events, results, _ = run(llm, registry, project, [read(0)] * 6 + [GIVE_UP])
    assert result.reason == "finished" and result.steps == 7 and not stalls(events)
    assert all("stall" not in output for output in results)
    assert len(set(results[:6])) == 6  # only the step number changes
    assert all(output.split("\n\n[step ")[0] == results[0].split("\n\n[step ")[0] for output in results[:6])


def test_audit_counts_judgements_stops_and_later_verified_tasks(llm, registry, project, tmp_path):
    store = Store(tmp_path / "audit.db")
    for calls, stopped in (([read(0)] * 3 + [write(0), RUN, DONE], False), ([read(0)] * 4, True)):
        for call in calls:
            llm.add_tool_calls([call])
        if stopped:
            llm.add_text(NOTES)
        chat = ChatSession(registry, project, store=store, model_commit_messages=False,
                           approver=lambda *_: True, subtasks=False, isolate=False)
        chat.run("fix the check")
    tasks = collect(store)
    assert [task.stalls for task in tasks] == [1, 2]
    summary = summarize(tasks)
    assert (summary["stalls"], summary["stalled_tasks"], summary["stall_verified_tasks"]) == (3, 1, 1)
    store.close()


@pytest.mark.parametrize("quiet, stopped", [(9, False), (10, True)])
def test_after_a_reminder_quiet_steps_count_from_it(llm, registry, project, quiet, stopped):
    """Measured: counted from before the reminder, a quiet task was stopped one step after being told."""
    calls = [write(1), *(read(i) for i in range(15 + quiet)), GIVE_UP]
    result, events, _, _ = stop(llm, registry, project, calls)
    assert [action for action, _ in stalls(events)] == (["reminded", "forced"] if stopped else ["reminded"])
    assert result.reason == ("stalled" if stopped else "finished")
    if stopped:
        assert stalls(events)[1][1] == "10 steps without a successful Write / Edit or a newly passing check since the reminder"


def test_an_unverified_step_does_not_stop_a_task_that_keeps_moving(llm, registry, project):
    """Measured on a voxel-island run: after the reminder the build and the model's own smoke script passed, yet the
    step's check (a sentence, not a command) still failed and the task was stopped. After the reminder the step's
    count stops the task only if nothing moves either; a task still writing is reminded again 25 steps later."""
    plan = "Plan", {"steps": [{"step": "make the check pass", "check": NEVER}]}
    result, events, _, _ = run(llm, registry, project, [plan, *(write(i) for i in range(45)), GIVE_UP])
    assert [action for action, _ in stalls(events)] == ["reminded"]
    assert result.reason != "stalled"
