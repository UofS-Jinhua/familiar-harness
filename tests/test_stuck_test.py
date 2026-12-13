"""A task stuck on a test it wrote itself: asked to go on without it, and handed on with a change of course
(docs/harness-plan-appendix.md H49).

Measured on two palace runs on a local model (2026-12-09): one spent 150 steps and three sessions on a smoke test of
its own voxel mesher and wrote no building (browser 0/5); the other lost two of three sessions the same way (3/5).
Real agents against the scripted model, real files and commands.
"""

import pytest
from test_plan_rules import FINISH, rules, run
from test_program_checks import PYTHON, venv  # noqa: F401

from familiar.agent import ChatSession
from familiar.agent.rules import own_script
from familiar.store import Store
from familiar.tools.workspace import Workspace

GIVE_UP = ("finish", {"success": False, "summary": "stopped"})
NOTES = ("## Next\nThe engine is nearly green: finish `smoke.py` first, then the roofs.\n\n## Do not retry\n"
         "Rewriting the whole mesher: it was correct, only the winding of the faces was off.")
PLAN = ("Plan", {"steps": [{"step": "the engine", "status": "in_progress"}, {"step": "the roofs."},
                           {"step": "the gate"}, {"step": "the page"}]})
# Passes only once engine.py says so: the script the task writes to test its own engine.
SMOKE = ("import pathlib, sys\n"
         "ok = 'green' in pathlib.Path('engine.py').read_text()\n"
         "print('PASS' if ok else 'FAIL faces')\nsys.exit(0 if ok else 1)\n")
WRITE_SMOKE = ("Write", {"file_path": "smoke.py", "content": SMOKE})
CHECK = f"{PYTHON} smoke.py"
RUN = ("Bash", {"command": CHECK})


def engine(value: str) -> tuple[str, dict]:
    return ("Write", {"file_path": "engine.py", "content": f"# {value}\n"})


def tries(count: int, run_it=RUN) -> list[tuple[str, dict]]:
    return [call for n in range(count) for call in (engine(f"red {n}"), run_it)]


def held(events) -> int:
    return rules(events).count(("stuck-test", "refused"))


@pytest.fixture(autouse=True)
def default_rules(monkeypatch):
    monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)


def test_after_three_failures_of_its_own_test_the_next_change_is_held_once(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, *tries(3), engine("red again"), engine("red again"), GIVE_UP])
    told = results[8]
    assert told.startswith(f"Error: not written yet. `{CHECK}` has failed 3 times in a row with changes in between.")
    assert "`smoke.py` is a script you wrote in this task" in told and "3 other steps of the plan are waiting" in told
    assert "go on with step 2 (the roofs): Plan with update=" in told
    assert '{"id": 1, "status": "pending"}, {"id": 2, "status": "in_progress"}' in told
    assert not results[9].startswith("Error") and held(events) == 1  # sent again: written
    assert result.failed_checks == [CHECK]  # deferred, not forgiven: the failure is still on record


def test_a_new_file_goes_through_the_work_may_be_moving_on(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, *tries(3), ("Write", {"file_path": "roofs.py", "content": ""}), engine("red again"), GIVE_UP])
    assert not results[8].startswith("Error") and (project / "roofs.py").is_file()
    assert results[9].startswith("Error: not written yet.")  # back at the same spot: asked then


def test_it_is_asked_twice_at_most(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "all,-stall")
    script = [PLAN, WRITE_SMOKE]
    for n in range(10):
        script += [engine(f"red {n}"), engine(f"red {n}"), RUN]  # each change twice: a held one gets written
    _, events, _, _ = run(llm, registry, project, [*script, GIVE_UP])
    assert held(events) == 2


def test_a_pass_starts_over(llm, registry, project):
    _, events, _, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, *tries(2), engine("green"), RUN, *tries(2), engine("red again"), GIVE_UP])
    assert held(events) == 0


def test_runs_of_the_same_files_are_one_failure(llm, registry, project):
    _, events, _, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, engine("red"), RUN, RUN, RUN, engine("red again"), GIVE_UP])
    assert held(events) == 0


def test_a_failure_a_pipe_hid_counts_once_the_program_ran_it(llm, registry, project):
    """Measured: the smoke test ran through `| tail` 16 times, and each time the model read tail's exit code 0."""
    piped = ("Bash", {"command": f"{CHECK} | tail -3"})
    _, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, *tries(3, piped), engine("red again"), GIVE_UP])
    assert "it failed, exit code 1" in results[3] and held(events) == 1


def test_the_programs_own_runs_are_not_the_models_tries(llm, registry, project, monkeypatch):
    """The step driver runs the step's check at its due points: no try of the model's."""
    monkeypatch.setenv("FAMILIAR_RULES", "all,step-driver")
    plan = ("Plan", {"steps": [{"step": "the engine", "status": "in_progress", "check": CHECK}, {"step": "b"},
                               {"step": "c"}, {"step": "d"}]})
    _, events, _, _ = run(llm, registry, project, [plan, WRITE_SMOKE, *[engine(f"red {n}") for n in range(16)], GIVE_UP])
    assert sum(e["type"] == "step_check" and e["passed"] is False for e in events) >= 3
    assert held(events) == 0


def test_a_script_that_was_there_before_is_the_projects_own(llm, registry, project):
    (project / "smoke.py").write_text(SMOKE, encoding="utf-8")
    _, events, _, _ = run(llm, registry, project, [PLAN, *tries(3), engine("red again"), GIVE_UP])
    assert held(events) == 0


def test_with_little_else_to_do_the_test_is_the_work(llm, registry, project):
    """A bug fix with its reproduction: nothing waits, so nothing is asked."""
    plan = ("Plan", {"steps": [{"step": "fix the bug", "status": "in_progress"}, {"step": "run the suite"}]})
    _, events, _, _ = run(llm, registry, project, [plan, WRITE_SMOKE, *tries(3), engine("red again"), GIVE_UP])
    assert held(events) == 0
    _, events, _, _ = run(llm, registry, project, [WRITE_SMOKE, *tries(3), engine("red again"), GIVE_UP])  # no plan
    assert held(events) == 0


def test_it_can_be_switched_off(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "all,-stuck-test")
    _, events, _, _ = run(llm, registry, project, [PLAN, WRITE_SMOKE, *tries(3), engine("red again"), GIVE_UP])
    assert held(events) == 0


def test_which_script_a_command_runs(project):
    (project / "package.json").write_text('{"scripts": {"smoke": "node tools/smoke.mjs", "build": "vite build"}}')
    (project / "tools").mkdir()
    (project / "tools" / "smoke.mjs").write_text("")
    ws, made = Workspace(project), {"tools\\smoke.mjs"}
    for command in ("node tools/smoke.mjs", "npm run smoke", "npm run smoke --silent", "cd tools && node smoke.mjs"):
        assert own_script(command, ws, made) == "tools/smoke.mjs", command
    for command in ("npm run build", "npm test", "pytest", "node other.mjs"):
        assert own_script(command, ws, made) == "", command
    assert own_script("node tools/smoke.mjs", ws, set()) == ""


def test_npm_run_smoke_is_a_check():
    from familiar.agent.checks import check_of

    assert check_of("npm run smoke 2>&1 | tail -20") == "npm run smoke"


def test_step_evidence_does_not_send_the_model_back_to_it(llm, registry, project):
    """Measured: a model did go on to the next step, as asked, and was told to fix the failing script first."""
    move = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "in_progress"}]})
    result, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, *tries(3), engine("red again"), move, GIVE_UP])
    assert results[8].startswith("Error: not written yet.") and not results[9].startswith("Error")
    assert ("step-evidence", "refused") not in rules(events)
    assert [e for e in events if e["type"] == "plan"][-1]["steps"][0]["by"] == "self"  # its word, no more
    assert result.failed_checks == [CHECK]


def test_another_failing_check_is_still_asked_about(llm, registry, project):
    other = ("Bash", {"command": f"{PYTHON} other.py"})
    (project / "other.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    move = ("Plan", {"update": [{"id": 1, "status": "completed"}]})
    _, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_SMOKE, *tries(3), engine("red again"), other, move, GIVE_UP])
    assert ("step-evidence", "refused") in rules(events)
    assert "other.py" in results[10] and "smoke.py" not in results[10]


# ----- the notes of a session that ends stuck ---------------------------------------------------------------

COURSE = ("## Next\nUse the library's instanced mesh for step 1, replacing engine.py; then write roofs.py.\n\n"
          "## Do not retry\n- `smoke.py` and any other test of the same faces\n\n## Decisions\n- one file per building")


def at_the_limit(llm, registry, project, script, notes=COURSE, store=None, chat_id=None, continues="", events=None):
    """Run *script* to the step limit, where *notes* are asked for: the session and the request for them."""
    for call in script:
        llm.add_tool_calls([call])
    llm.add_text(notes)
    chat = ChatSession(registry, project, store=store or Store(), chat_id=chat_id, model_commit_messages=False,
                       approver=lambda *_: True, subtasks=False, isolate=False, step_extension="off",
                       max_steps=len(script), on_event=events.append if events is not None else None)
    assert chat.run("build the palace", continues=continues).reason == "max_steps"
    return chat, llm.requests[-1]["messages"][-1]["content"]


def test_a_session_that_ends_stuck_writes_notes_for_a_change_of_course(llm, registry, project):
    events = []
    _, asked = at_the_limit(llm, registry, project, [PLAN, WRITE_SMOKE, *tries(3)], events=events)
    assert "Write handoff notes for a change of course. `smoke.py`, a script you wrote in this task, has kept failing" in asked
    assert "has not got past step 1 (the engine) while 3 other steps wait" in asked
    assert "Step 2 (the roofs): the first file to write" in asked
    assert "Leave out what is wrong with `smoke.py`" in asked
    assert "The step limit was reached" in asked and "PLAN: 1=doing 2=todo" in asked  # as any other notes
    assert ("stuck-test", "forced") in rules(events)


@pytest.mark.parametrize("script", [
    [PLAN, WRITE_SMOKE, *tries(2)],  # two failures: debugging
    [PLAN, WRITE_SMOKE, *tries(3), engine("green"), engine("green"), RUN],  # it passes by now
    [("Plan", {"steps": [{"step": "fix the bug"}, {"step": "run the suite"}]}), WRITE_SMOKE, *tries(3)],  # nothing waits
    [WRITE_SMOKE, *tries(3)],  # no plan
])
def test_other_sessions_write_the_usual_notes(llm, registry, project, script):
    _, asked = at_the_limit(llm, registry, project, script)
    assert "change of course" not in asked and "The next concrete step" in asked


def test_switched_off_the_notes_are_the_usual_ones(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "all,-stuck-test")
    _, asked = at_the_limit(llm, registry, project, [PLAN, WRITE_SMOKE, *tries(3)])
    assert "change of course" not in asked


def test_the_new_course_drops_what_earlier_sessions_kept(llm, registry, project, tmp_path):
    """Measured: the list of what not to retry, carried into every session, named the simple approach that works."""
    store = Store(tmp_path / "state.db")
    old = NOTES.replace("Rewriting the whole mesher", "InstancedMesh; rewriting the whole mesher")
    chat, _ = at_the_limit(llm, registry, project, [PLAN, WRITE_SMOKE], notes=old, store=store)
    first = store.tasks(chat.chat_id)[-1]
    assert any("InstancedMesh" in entry for entry in first.state["do_not_retry"])
    at_the_limit(llm, registry, project, tries(3), store=store, chat_id=chat.chat_id, continues=first.id)
    second = store.tasks(chat.chat_id)[-1]
    assert second.state["do_not_retry"] == ["- `smoke.py` and any other test of the same faces"]
    assert "Program corrections" not in second.state["notes"]  # what they leave out, they leave out on purpose
    # The next session opens with the new course only: neither run's old notes, nor the history's copy of them.
    start = len(llm.requests)
    at_the_limit(llm, registry, project, [("Glob", {"pattern": "*"})], store=store, chat_id=chat.chat_id,
                 continues=second.id)
    opening = llm.requests[start]["messages"][1]["content"]
    assert "Use the library's instanced mesh for step 1" in opening
    assert "nearly green" not in opening and "rewriting the whole mesher" not in opening
    store.close()


def test_a_task_that_stalls_on_it_goes_on_with_that_course(llm, registry, project):
    """The fourth failure ends the session (``stall``); the fresh one opens with notes that leave the script out."""
    again = engine("red again")
    for call in [PLAN, WRITE_SMOKE, *tries(3), again, again, RUN]:  # the third holds the next change once
        llm.add_tool_calls([call])
    llm.add_text(COURSE)
    llm.add_tool_calls([GIVE_UP])
    result, events, _, _ = run(llm, registry, project, [])
    assert result.sessions == 2 and held(events) == 1 and ("stuck-test", "forced") in rules(events)
    asked = llm.requests[-2]["messages"][-1]["content"]
    assert "Write handoff notes for a change of course. `smoke.py`" in asked and "going round in circles" in asked
    assert "Use the library's instanced mesh for step 1" in llm.requests[-1]["messages"][1]["content"]
